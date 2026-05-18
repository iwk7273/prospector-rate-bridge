"""Codex usage source.

Reads OAuth credentials from ``~/.codex/auth.json`` (or ``$CODEX_HOME/auth.json``)
written by the Codex CLI's ``codex login`` flow, then GETs
``https://chatgpt.com/backend-api/wham/usage`` with a Bearer token. Returns a
``Sample`` shaped identically to the Claude path so downstream serial / display
code can be reused.

Token refresh is performed automatically:
  - Pre-emptively when ``last_refresh`` is older than ``TOKEN_REFRESH_DAYS``
    (8 days — matches Codex CLI's ``TOKEN_REFRESH_INTERVAL``).
  - Reactively on HTTP 401/403 from /wham/usage (retried once).

Endpoint, ``client_id``, body shape, and header conventions mirror the
official Codex CLI; details come from CodexBar's ``docs/codex-oauth.md``
(in turn sourced from ``codex-rs/core/src/auth.rs``). These are undocumented
chatgpt.com endpoints and may break without notice.
"""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
from typing import Optional

import requests

from rb_core import Sample, clamp_pct

WHAM_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
OAUTH_TOKEN_URL = "https://auth.openai.com/oauth/token"
# Stable OAuth client id used by the Codex CLI for refresh_token grants.
CODEX_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
# CLI-style UA — matches what the Codex CLI sends and what CodexBar uses.
CODEX_UA = "codex-cli"
# Proactive refresh threshold. Mirrors Codex CLI's TOKEN_REFRESH_INTERVAL.
TOKEN_REFRESH_DAYS = 8
# Back-compat alias for older call sites.
TOKEN_AGE_WARN_DAYS = TOKEN_REFRESH_DAYS


def codex_home() -> Path:
    env = os.environ.get("CODEX_HOME")
    if env:
        return Path(env)
    return Path.home() / ".codex"


def codex_auth_path() -> Path:
    return codex_home() / "auth.json"


def codex_available() -> bool:
    """True iff a usable access_token exists on disk. No network call."""
    p = codex_auth_path()
    if not p.exists():
        return False
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return False
    return bool((data.get("tokens") or {}).get("access_token"))


def load_codex_auth(path: Optional[Path] = None) -> dict:
    p = path or codex_auth_path()
    if not p.exists():
        raise FileNotFoundError(p)
    return json.loads(p.read_text(encoding="utf-8"))


def token_age_days(auth: dict) -> Optional[int]:
    ts = auth.get("last_refresh")
    if not ts:
        return None
    try:
        d = dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (dt.datetime.now(dt.timezone.utc) - d).days


def _atomic_write_json(path: Path, data: dict) -> None:
    """Write JSON via tmp-then-rename so a partial write can never leave a
    corrupted auth.json that locks the user out of Codex."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    tmp.replace(target)


def refresh_codex_tokens(
    auth: dict, path: Optional[Path] = None, timeout: int = 15
) -> dict:
    """Mint a fresh access_token / refresh_token via the refresh_token grant
    and persist atomically. Returns the updated auth dict. Raises RuntimeError
    if the refresh_token is missing or rejected by OpenAI."""
    tokens = auth.get("tokens") or {}
    refresh = tokens.get("refresh_token")
    if not refresh:
        raise RuntimeError(
            "Codex auth.json has no refresh_token; run `codex login`."
        )
    body = {
        "client_id": CODEX_CLIENT_ID,
        "grant_type": "refresh_token",
        "refresh_token": refresh,
        "scope": "openid profile email",
    }
    r = requests.post(
        OAUTH_TOKEN_URL,
        json=body,
        headers={"User-Agent": CODEX_UA, "Accept": "application/json"},
        timeout=timeout,
    )
    if r.status_code in (400, 401):
        raise RuntimeError(
            f"Codex refresh failed (HTTP {r.status_code}); refresh_token is "
            "stale. Run `codex login` to start a new session."
        )
    r.raise_for_status()
    data = r.json()

    new_auth = dict(auth)
    new_tokens = dict(tokens)
    if isinstance(data.get("access_token"), str):
        new_tokens["access_token"] = data["access_token"]
    if isinstance(data.get("refresh_token"), str):
        new_tokens["refresh_token"] = data["refresh_token"]
    if isinstance(data.get("id_token"), str):
        new_tokens["id_token"] = data["id_token"]
    new_auth["tokens"] = new_tokens
    new_auth["last_refresh"] = dt.datetime.now(dt.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"
    )

    _atomic_write_json(path or codex_auth_path(), new_auth)
    return new_auth


def _wham_headers(access_token: str, account_id: Optional[str]) -> dict:
    h = {
        "User-Agent": CODEX_UA,
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
    }
    if account_id:
        h["ChatGPT-Account-Id"] = account_id
    return h


def fetch_codex_usage(
    auth: Optional[dict] = None,
    timeout: int = 15,
    auto_refresh: bool = True,
    _retry: bool = False,
) -> dict:
    """Fetch /wham/usage, refreshing the token when:

    - it is already past the proactive threshold (>=8 days old), or
    - the server returns 401/403 on the first attempt (retry once).

    Returns the JSON body. Raises RuntimeError on auth failure that
    survives a refresh, ``requests.RequestException`` on network failure,
    FileNotFoundError if auth.json is missing.
    """
    if auth is None:
        auth = load_codex_auth()

    if auto_refresh and not _retry:
        age = token_age_days(auth)
        if age is not None and age >= TOKEN_REFRESH_DAYS:
            try:
                auth = refresh_codex_tokens(auth)
            except (RuntimeError, requests.RequestException):
                # Best-effort proactive refresh — fall through to the call so
                # the real /wham/usage error reaches the caller.
                pass

    tokens = auth.get("tokens") or {}
    access = tokens.get("access_token")
    account_id = tokens.get("account_id")
    if not access:
        raise RuntimeError(
            "Codex auth.json has no access_token. Run `codex login` to (re)issue."
        )

    r = requests.get(
        WHAM_USAGE_URL, headers=_wham_headers(access, account_id), timeout=timeout
    )

    if r.status_code in (401, 403) and auto_refresh and not _retry:
        try:
            auth = refresh_codex_tokens(auth)
        except (RuntimeError, requests.RequestException) as e:
            raise RuntimeError(
                f"Codex token rejected (HTTP {r.status_code}); refresh also "
                f"failed: {e}"
            ) from e
        return fetch_codex_usage(auth, timeout, auto_refresh, _retry=True)

    if r.status_code in (401, 403):
        raise RuntimeError(
            f"Codex access_token rejected (HTTP {r.status_code}). "
            "Run `codex login` to refresh local credentials."
        )
    r.raise_for_status()
    return r.json()


def parse_codex_usage(data: dict) -> Sample:
    rl = data.get("rate_limit") or {}
    primary = rl.get("primary_window") or {}
    secondary = rl.get("secondary_window") or {}
    return Sample(
        pct5h=clamp_pct(primary.get("used_percent")),
        pct_weekly=clamp_pct(secondary.get("used_percent")),
        sec5h=max(0, int(primary.get("reset_after_seconds") or 0)),
        sec_weekly=max(0, int(secondary.get("reset_after_seconds") or 0)),
    )


def codex_account_summary(data: dict) -> dict:
    return {
        "email": data.get("email"),
        "plan_type": data.get("plan_type"),
        "account_id": data.get("account_id"),
    }
