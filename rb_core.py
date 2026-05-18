"""Shared core for prospector-rate-bridge.

Holds the Sample dataclass, the claude.ai API client, the serial helpers,
and the platform-appropriate config / log paths. Imported by the daemon,
the wizard, and the tray.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import requests
import serial
from serial.tools import list_ports

try:
    from platformdirs import user_config_dir as _pd_user_config_dir
    from platformdirs import user_log_dir as _pd_user_log_dir

    def user_config_dir(name):
        # Windows: use Roaming (%APPDATA%) so the existing v1 config keeps
        # working; macOS / Linux: platformdirs default is already correct.
        return _pd_user_config_dir(name, appauthor=False, roaming=True)

    def user_log_dir(name):
        return _pd_user_log_dir(name, appauthor=False)
except ImportError:  # first-run before pip install -r requirements.txt
    def user_config_dir(name):  # type: ignore[override]
        if sys.platform == "win32":
            base = os.environ.get("APPDATA") or str(Path.home() / "AppData/Roaming")
        elif sys.platform == "darwin":
            base = str(Path.home() / "Library/Application Support")
        else:
            base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
        return str(Path(base) / name)

    def user_log_dir(name):  # type: ignore[override]
        if sys.platform == "win32":
            base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData/Local")
            return str(Path(base) / name / "Logs")
        if sys.platform == "darwin":
            return str(Path.home() / "Library/Logs" / name)
        base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local/state")
        return str(Path(base) / name)


APP_NAME = "prospector-rate-bridge"

# Must stay in sync with prospector_meteorite.conf.
VID = 0x2886
PID = 0x802F

DEFAULT_POLL_S = 300
DEFAULT_BAUD = 115200

# Tray "更新間隔" submenu presets. Value 0 means Manual (no auto-poll;
# refresh only on user request or config-save). Keep this list short — it
# becomes a radio submenu in the tray.
INTERVAL_PRESETS = [
    ("手動", 0),
    ("1 分", 60),
    ("2 分", 120),
    ("5 分", 300),
    ("15 分", 900),
    ("30 分", 1800),
]


def format_age_ja(seconds: float) -> str:
    """Compact Japanese relative-time label for tray tooltips."""
    s = max(0, int(seconds))
    if s < 60:
        return f"{s}秒前"
    if s < 3600:
        return f"{s // 60}分前"
    if s < 86400:
        return f"{s // 3600}時間前"
    return f"{s // 86400}日前"

CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

CONFIG_DIR = Path(user_config_dir(APP_NAME))
CONFIG_PATH = CONFIG_DIR / "config.json"
LOG_DIR = Path(user_log_dir(APP_NAME))
LOG_PATH = LOG_DIR / "rate-bridge.log"


@dataclass
class Sample:
    pct5h: int
    pct_weekly: int
    sec5h: int
    sec_weekly: int

    def to_line(self, source: str = "claude") -> str:
        # source must match scanner-side host_rate_rx.c parser: "claude" | "codex".
        return (
            f"rate {source} {self.pct5h} {self.pct_weekly} "
            f"{self.sec5h} {self.sec_weekly}\n"
        )


def load_config(path: Optional[Path] = None) -> dict:
    p = path or CONFIG_PATH
    if not p.exists():
        raise FileNotFoundError(p)
    return json.loads(p.read_text(encoding="utf-8"))


def save_config(cfg: dict, path: Optional[Path] = None) -> Path:
    p = path or CONFIG_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    return p


def list_serial_ports():
    """Return [(device, description, vid_pid_match), ...] for the UI dropdown."""
    out = []
    for p in list_ports.comports():
        match = p.vid == VID and p.pid == PID
        desc = f"{p.device} - {p.description or 'Unknown'}"
        if match:
            desc += "  (自動検出)"
        out.append((p.device, desc, match))
    return out


def find_scanner_port(preferred: Optional[str] = None) -> str:
    candidates = [
        p.device for p in list_ports.comports() if p.vid == VID and p.pid == PID
    ]
    if preferred:
        if preferred in candidates:
            return preferred
        return preferred
    if not candidates:
        raise RuntimeError(
            f"No CDC device with VID={VID:04x} PID={PID:04x} found. "
            f"Plug the scanner in or set config.port."
        )
    if len(candidates) > 1:
        logging.getLogger("rate-bridge").warning(
            "multiple matching CDC ports %s; using %s. "
            "Override via config.port or --port.",
            candidates, candidates[0],
        )
    return candidates[0]


def _claude_request(url: str, session_key: str, timeout: int) -> dict:
    headers = {
        "User-Agent": CHROME_UA,
        "Origin": "https://claude.ai",
        "Referer": "https://claude.ai/",
    }
    cookies = {"sessionKey": session_key}
    r = requests.get(url, headers=headers, cookies=cookies, timeout=timeout)
    if r.status_code in (401, 403):
        raise RuntimeError(
            "claude.ai rejected sessionKey - log in to claude.ai again and "
            "copy a fresh cookie."
        )
    r.raise_for_status()
    return r.json()


def fetch_organizations(session_key: str, timeout: int = 15) -> list:
    """Return [{'uuid', 'name'}, ...] for the orgs this sessionKey can see."""
    data = _claude_request("https://claude.ai/api/organizations", session_key, timeout)
    out = []
    for o in data or []:
        uuid = o.get("uuid")
        if not uuid:
            continue
        out.append({"uuid": uuid, "name": o.get("name") or "(unnamed)"})
    return out


def fetch_usage(session_key: str, organization_id: str, timeout: int = 15) -> dict:
    url = f"https://claude.ai/api/organizations/{organization_id}/usage"
    return _claude_request(url, session_key, timeout)


def seconds_until(reset_iso: Optional[str]) -> int:
    if not reset_iso:
        return 0
    try:
        dt = datetime.fromisoformat(reset_iso.replace("Z", "+00:00"))
    except ValueError:
        return 0
    delta = (dt - datetime.now(timezone.utc)).total_seconds()
    return max(0, int(delta))


def clamp_pct(value) -> int:
    if value is None:
        return 0
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 0
    if v < 0:
        return 0
    if v > 100:
        return 100
    return int(round(v))


def parse_usage(data: dict) -> Sample:
    fh = data.get("five_hour") or {}
    sd = data.get("seven_day") or {}
    return Sample(
        pct5h=clamp_pct(fh.get("utilization")),
        pct_weekly=clamp_pct(sd.get("utilization")),
        sec5h=seconds_until(fh.get("resets_at")),
        sec_weekly=seconds_until(sd.get("resets_at")),
    )


def send_line(port: str, baud: int, line: str, log: logging.Logger) -> None:
    log.debug("open %s @ %d", port, baud)
    with serial.Serial(port, baud, timeout=2, write_timeout=2) as ser:
        log.info("tx %r", line.strip())
        ser.write(line.encode("ascii"))
        ser.flush()


def handshake(port: str, baud: int = DEFAULT_BAUD, timeout: float = 5.0) -> str:
    """Send 'hello' to the scanner and wait for its reply line.

    The scanner emits a steady stream of ZMK debug logs over the same CDC
    endpoint, so we first drain whatever's queued, then send the probe and
    wait for our own reply to surface in the output.
    """
    with serial.Serial(port, baud, timeout=0.2, write_timeout=2) as ser:
        drain_deadline = time.time() + 2.0
        while time.time() < drain_deadline:
            if not ser.read(4096):
                break
        ser.write(b"hello\n")
        ser.flush()
        buf = bytearray()
        deadline = time.time() + timeout
        while time.time() < deadline:
            chunk = ser.read(256)
            if chunk:
                buf.extend(chunk)
                if b"hello meteorite-rate" in buf:
                    for line in buf.decode("ascii", errors="replace").splitlines():
                        if line.startswith("hello meteorite-rate"):
                            return line.strip()
        raise RuntimeError(
            f"No 'hello meteorite-rate v1' reply within {timeout:.0f}s. "
            "Verify the scanner is running the host_rate_rx-enabled firmware "
            "and that nothing else has the COM port open."
        )
