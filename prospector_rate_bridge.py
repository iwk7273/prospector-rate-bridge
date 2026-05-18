#!/usr/bin/env python3
"""Prospector Rate Bridge - host daemon + setup wizard.

Polls the claude.ai usage endpoint (sessionKey cookie auth) and, when
opted-in via the wizard, the Codex CLI OAuth-backed
``chatgpt.com/backend-api/wham/usage`` endpoint. Both results are
forwarded to a Prospector Meteorite scanner over USB CDC, using the
line protocol implemented in host_rate_rx.c:

    rate claude <pct5h> <pctW> <sec5h> <secW>\\n
    rate codex  <pct5h> <pctW> <sec5h> <secW>\\n

The scanner allocates separate display rows per source, so both can
update independently.

Modes:
    python prospector_rate_bridge.py             # daemon + tray (default)
    python prospector_rate_bridge.py --setup     # open setup wizard
    python prospector_rate_bridge.py --once      # one tick (both sources)
    python prospector_rate_bridge.py --codex-once  # fetch Codex only, no serial
    python prospector_rate_bridge.py --no-tray   # daemon only (auto-start path)
    python prospector_rate_bridge.py --debug     # verbose logging
    python prospector_rate_bridge.py --port COM39

If no config exists on first run, the setup wizard opens automatically.

Codex source is opt-in via the wizard (``codexEnabled`` in config.json)
and requires that the user has run ``codex login`` to populate
``~/.codex/auth.json``.
"""
from __future__ import annotations

import argparse
import logging
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Callable, List, Optional

import requests
import serial

from rb_core import (
    CONFIG_PATH,
    DEFAULT_BAUD,
    DEFAULT_POLL_S,
    LOG_DIR,
    LOG_PATH,
    Sample,
    fetch_usage,
    find_scanner_port,
    format_age_ja,
    load_config,
    parse_usage,
    save_config,
)


def _format_status_single(label: str, sample: Sample) -> str:
    """Legacy single-source layout (`5h N% | 週次 N%`), optionally prefixed
    with the source label when the user has only Codex enabled."""
    base = f"5h {sample.pct5h}% | 週次 {sample.pct_weekly}%"
    if label:
        return f"{label} {base}"
    return base


def _compose_multi_status(
    claude_enabled: bool,
    claude_sample: "Optional[Sample]",
    claude_err: "Optional[str]",
    codex_enabled: bool,
    codex_sample: "Optional[Sample]",
    codex_err: "Optional[str]",
    serial_err: "Optional[str]",
) -> str:
    """Tray-friendly summary. Three layouts:

    - Claude only:  ``5h N% | 週次 N%`` (legacy)
    - Codex only:   ``Codex 5h N% | 週次 N%``
    - Both:         ``Claude N%/N% | Codex N%/N%``
    """
    # Single-source layouts
    if claude_enabled and not codex_enabled:
        if claude_sample is not None:
            text = _format_status_single("", claude_sample)
        elif claude_err:
            text = _format_error_short(claude_err)
        else:
            text = "起動中..."
        if serial_err:
            text += " (シリアル⚠)"
        return text
    if codex_enabled and not claude_enabled:
        if codex_sample is not None:
            text = _format_status_single("Codex", codex_sample)
        elif codex_err:
            text = f"Codex ⚠ {_format_error_short(codex_err)}"
        else:
            text = "起動中..."
        if serial_err:
            text += " (シリアル⚠)"
        return text
    # Both enabled (or, defensively, neither — handled separately upstream)
    parts = []
    if claude_enabled:
        if claude_sample is not None:
            parts.append(f"Claude {claude_sample.pct5h}%/{claude_sample.pct_weekly}%")
        elif claude_err:
            parts.append("Claude ⚠")
    if codex_enabled:
        if codex_sample is not None:
            parts.append(f"Codex {codex_sample.pct5h}%/{codex_sample.pct_weekly}%")
        elif codex_err:
            parts.append("Codex ⚠")
    text = " | ".join(parts) if parts else "no data"
    if serial_err:
        text += " (シリアル⚠)"
    return text


def _format_error_short(text: str, max_len: int = 60) -> str:
    t = (text or "unknown error").strip().splitlines()[0]
    if len(t) > max_len:
        t = t[: max_len - 1] + "…"
    return t


def _setup_logging(debug: bool) -> logging.Logger:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    fmt = "%(asctime)s %(levelname)s %(message)s"
    handlers: list = [logging.StreamHandler()]
    try:
        handlers.append(
            RotatingFileHandler(LOG_PATH, maxBytes=512_000, backupCount=3, encoding="utf-8")
        )
    except OSError:
        pass
    logging.basicConfig(
        level=logging.DEBUG if debug else logging.INFO,
        format=fmt,
        handlers=handlers,
        force=True,
    )
    return logging.getLogger("rate-bridge")


@dataclass
class DaemonStatus:
    text: str
    ok: bool
    last_success_ts: Optional[float] = None
    last_error: Optional[str] = None
    interval_s: int = DEFAULT_POLL_S


def _fetch_claude(cfg: dict, log: logging.Logger) -> Sample:
    """Network-only Claude fetch. Raises KeyError on bad config, RuntimeError
    on auth rejection, requests.RequestException on network failure."""
    session_key = cfg["sessionKey"]
    org_id = cfg["organizationId"]
    data = fetch_usage(session_key, org_id)
    sample = parse_usage(data)
    log.info(
        "claude usage: 5h=%d%% (reset in %ds) weekly=%d%% (reset in %ds)",
        sample.pct5h, sample.sec5h, sample.pct_weekly, sample.sec_weekly,
    )
    return sample


def _fetch_codex(log: logging.Logger) -> Sample:
    """Network-only Codex fetch. ``rb_codex.fetch_codex_usage`` handles
    proactive token refresh (>=8d) and 401-retry. Raises FileNotFoundError
    when auth.json is absent, RuntimeError when refresh itself fails,
    requests.RequestException on network failure."""
    import rb_codex
    auth = rb_codex.load_codex_auth()
    age = rb_codex.token_age_days(auth)
    if age is not None and age >= rb_codex.TOKEN_REFRESH_DAYS:
        log.info("codex token age %d days; will auto-refresh on this fetch.", age)
    data = rb_codex.fetch_codex_usage(auth)
    sample = rb_codex.parse_codex_usage(data)
    log.info(
        "codex usage: 5h=%d%% (reset in %ds) weekly=%d%% (reset in %ds)",
        sample.pct5h, sample.sec5h, sample.pct_weekly, sample.sec_weekly,
    )
    return sample


def _send_lines(args, cfg: dict, lines: list, log: logging.Logger) -> None:
    """Open the scanner CDC once and write each pre-formatted line. No-op
    when ``lines`` is empty."""
    if not lines:
        return
    port = args.port or find_scanner_port(cfg.get("port"))
    baud = int(cfg.get("baud") or DEFAULT_BAUD)
    log.debug("open %s @ %d", port, baud)
    with serial.Serial(port, baud, timeout=2, write_timeout=2) as ser:
        for line in lines:
            log.info("tx %r", line.strip())
            ser.write(line.encode("ascii"))
            ser.flush()


class DaemonController:
    """Event-driven daemon: tray (or anyone) can request immediate refresh,
    change interval at runtime, and observe status snapshots."""

    def __init__(self, args, log: logging.Logger) -> None:
        self.args = args
        self.log = log
        self.config_path = Path(args.config) if args.config else CONFIG_PATH
        self.stop_event = threading.Event()
        self.refresh_event = threading.Event()
        self._lock = threading.Lock()
        # CLI --interval wins over config-persisted value.
        self._interval_explicit = args.interval is not None
        self._interval_s = int(args.interval) if args.interval is not None else DEFAULT_POLL_S
        self._loaded_persisted_interval = False
        self._last_success_ts: Optional[float] = None
        self._last_error: Optional[str] = None
        self._status_text = "起動中..."
        self._listeners: List[Callable[[DaemonStatus], None]] = []

    @property
    def interval_s(self) -> int:
        with self._lock:
            return self._interval_s

    def set_interval(self, seconds: int, *, persist: bool = True) -> None:
        seconds = max(0, int(seconds))
        with self._lock:
            self._interval_s = seconds
            self._interval_explicit = True  # user override wins from now on
        if persist:
            self._persist_interval(seconds)
        self.log.info("interval changed to %s", "manual" if seconds == 0 else f"{seconds}s")
        self.refresh_event.set()

    def _persist_interval(self, seconds: int) -> None:
        try:
            cfg = load_config(self.config_path)
        except FileNotFoundError:
            cfg = {}
        except Exception:
            self.log.exception("could not load config to persist interval")
            return
        cfg["pollIntervalS"] = seconds
        try:
            save_config(cfg, self.config_path)
        except Exception:
            self.log.exception("could not save interval to config")

    def request_refresh(self) -> None:
        self.refresh_event.set()

    def stop(self) -> None:
        self.stop_event.set()
        self.refresh_event.set()

    def add_listener(self, fn: Callable[[DaemonStatus], None]) -> None:
        self._listeners.append(fn)
        try:
            fn(self.snapshot())
        except Exception:
            pass

    def snapshot(self) -> DaemonStatus:
        with self._lock:
            return DaemonStatus(
                text=self._status_text,
                ok=(self._last_error is None and self._last_success_ts is not None),
                last_success_ts=self._last_success_ts,
                last_error=self._last_error,
                interval_s=self._interval_s,
            )

    def _notify(self) -> None:
        snap = self.snapshot()
        for fn in list(self._listeners):
            try:
                fn(snap)
            except Exception:
                self.log.exception("status listener raised")

    def _set_ok(self, text: str) -> None:
        with self._lock:
            self._status_text = text
            self._last_success_ts = time.time()
            self._last_error = None
        self._notify()

    def _set_error(self, text: str, error_detail: str) -> None:
        with self._lock:
            self._status_text = text
            self._last_error = error_detail
        self._notify()

    def _adopt_persisted_interval(self, cfg: dict) -> None:
        """Apply pollIntervalS from config on first tick, unless CLI override."""
        if self._loaded_persisted_interval or self._interval_explicit:
            return
        persisted = cfg.get("pollIntervalS")
        if persisted is None:
            self._loaded_persisted_interval = True
            return
        try:
            secs = max(0, int(persisted))
        except (TypeError, ValueError):
            self._loaded_persisted_interval = True
            return
        with self._lock:
            if self._interval_s != secs:
                self._interval_s = secs
                self.log.info("adopted pollIntervalS=%ds from config", secs)
        self._loaded_persisted_interval = True

    def _tick(self) -> None:
        try:
            cfg = load_config(self.config_path)
        except FileNotFoundError:
            self.log.error("config missing at %s - run --setup to create it.", self.config_path)
            self._set_error("設定ファイルがありません", "config missing")
            return
        except Exception as e:
            self.log.error("config load failed: %s", e)
            self._set_error("設定ファイル読み込みエラー", f"config error: {e}")
            return

        self._adopt_persisted_interval(cfg)

        claude_enabled = bool(cfg.get("sessionKey")) and bool(cfg.get("organizationId"))
        codex_enabled = bool(cfg.get("codexEnabled"))

        if not claude_enabled and not codex_enabled:
            self.log.error(
                "no source configured (sessionKey + codexEnabled both empty) - "
                "run --setup",
            )
            self._set_error(
                "ソース未設定 — --setup を実行", "no source configured",
            )
            return

        # --- Fetch phase (network) --------------------------------------------
        claude_sample, claude_err = None, None
        if claude_enabled:
            try:
                claude_sample = _fetch_claude(cfg, self.log)
            except KeyError as e:
                claude_err = f"設定キー不足: {e}"
                self.log.error("claude config missing %s - re-run --setup", e)
            except RuntimeError as e:
                claude_err = _format_error_short(str(e))
                self.log.error("claude: %s", e)
            except requests.RequestException as e:
                claude_err = "ネットワークエラー"
                self.log.error("claude.ai request failed: %s", e)
            except Exception:
                claude_err = "想定外エラー"
                self.log.exception("claude unexpected failure")

        codex_sample, codex_err = None, None
        if codex_enabled:
            try:
                codex_sample = _fetch_codex(self.log)
            except FileNotFoundError:
                codex_err = "auth.json 未検出 — `codex login` を実行"
                self.log.error("codex auth.json missing")
            except RuntimeError as e:
                codex_err = _format_error_short(str(e))
                self.log.error("codex: %s", e)
            except requests.RequestException as e:
                codex_err = "ネットワークエラー"
                self.log.error("codex request failed: %s", e)
            except Exception:
                codex_err = "想定外エラー"
                self.log.exception("codex unexpected failure")

        # --- Send phase (serial; single open for both lines) ------------------
        lines = []
        if claude_sample is not None:
            lines.append(claude_sample.to_line("claude"))
        if codex_sample is not None:
            lines.append(codex_sample.to_line("codex"))

        serial_err = None
        if lines:
            try:
                _send_lines(self.args, cfg, lines, self.log)
            except serial.SerialException as e:
                serial_err = "シリアル送信エラー"
                self.log.error("serial write failed: %s", e)
            except RuntimeError as e:
                serial_err = _format_error_short(str(e))
                self.log.error("serial: %s", e)
            except Exception:
                serial_err = "想定外シリアルエラー"
                self.log.exception("serial unexpected failure")

        # --- Status ----------------------------------------------------------
        text = _compose_multi_status(
            claude_enabled, claude_sample, claude_err,
            codex_enabled, codex_sample, codex_err,
            serial_err,
        )
        all_ok = (
            serial_err is None
            and (not claude_enabled or (claude_sample is not None and claude_err is None))
            and (not codex_enabled or (codex_sample is not None and codex_err is None))
        )
        if all_ok:
            self._set_ok(text)
        else:
            err_parts = []
            if claude_err:
                err_parts.append(f"Claude: {claude_err}")
            if codex_err:
                err_parts.append(f"Codex: {codex_err}")
            if serial_err:
                err_parts.append(serial_err)
            self._set_error(text, " / ".join(err_parts) or "unknown")

    def run(self) -> int:
        self.log.info(
            "daemon starting (config=%s, interval=%s)",
            self.config_path,
            "manual" if self._interval_s == 0 else f"{self._interval_s}s",
        )
        while not self.stop_event.is_set():
            self._tick()
            if self.stop_event.is_set():
                break
            interval = self.interval_s
            self.refresh_event.clear()
            if interval <= 0:
                # Manual: wait indefinitely for refresh_event or stop_event.
                self.refresh_event.wait()
            else:
                self.refresh_event.wait(timeout=interval)
        return 0


class ConfigWatcher(threading.Thread):
    """Polls config_path mtime and wakes the daemon on change."""

    def __init__(self, controller: DaemonController, poll_s: float = 2.0) -> None:
        super().__init__(daemon=True, name="config-watcher")
        self._ctrl = controller
        self._poll_s = poll_s
        self._last_mtime: Optional[float] = None
        try:
            self._last_mtime = controller.config_path.stat().st_mtime
        except OSError:
            pass

    def run(self) -> None:
        while not self._ctrl.stop_event.is_set():
            try:
                m = self._ctrl.config_path.stat().st_mtime
                if self._last_mtime is None:
                    self._last_mtime = m
                elif m != self._last_mtime:
                    self._last_mtime = m
                    self._ctrl.log.info("config.json changed; requesting refresh")
                    self._ctrl.request_refresh()
            except OSError:
                pass
            if self._ctrl.stop_event.wait(self._poll_s):
                return


def _launch_wizard_subprocess() -> None:
    """Spawn the wizard in a separate process so it doesn't share Tk state
    with the tray's running event loop."""
    try:
        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "--setup"]
            cwd = str(Path(sys.executable).resolve().parent)
        else:
            cmd = [sys.executable, str(Path(__file__).resolve()), "--setup"]
            cwd = str(Path(__file__).resolve().parent)
        subprocess.Popen(cmd, cwd=cwd)
    except Exception:
        logging.getLogger("rate-bridge").exception("failed to launch wizard")


def _run_once(args, log: logging.Logger) -> int:
    """Daemon-style single iteration: fetch all enabled sources, send all
    successful ones over one serial open, then exit. Exit code: 0 if all
    enabled sources succeeded, 1 on any fetch/serial failure, 2 on missing
    or unreadable config."""
    config_path = Path(args.config) if args.config else CONFIG_PATH
    try:
        cfg = load_config(config_path)
    except FileNotFoundError:
        log.error("config missing at %s - run --setup to create it.", config_path)
        return 2
    except Exception as e:
        log.error("config load failed: %s", e)
        return 2

    claude_enabled = bool(cfg.get("sessionKey")) and bool(cfg.get("organizationId"))
    codex_enabled = bool(cfg.get("codexEnabled"))
    if not claude_enabled and not codex_enabled:
        log.error("no source configured - run --setup")
        return 2

    rc = 0
    lines = []
    if claude_enabled:
        try:
            s = _fetch_claude(cfg, log)
            lines.append(s.to_line("claude"))
        except KeyError as e:
            log.error("claude config missing %s - re-run --setup", e)
            rc = 2
        except (RuntimeError, requests.RequestException) as e:
            log.error("claude fetch failed: %s", e)
            rc = 1

    if codex_enabled:
        try:
            s = _fetch_codex(log)
            lines.append(s.to_line("codex"))
        except FileNotFoundError:
            log.error("codex auth.json not found - run `codex login` first")
            rc = 1
        except (RuntimeError, requests.RequestException) as e:
            log.error("codex fetch failed: %s", e)
            rc = 1

    if lines:
        try:
            _send_lines(args, cfg, lines, log)
        except (serial.SerialException, RuntimeError) as e:
            log.error("serial send failed: %s", e)
            rc = 1
        except Exception:
            log.exception("serial unexpected failure")
            rc = 1
    return rc


def _run_codex_once(log: logging.Logger) -> int:
    """Phase 5b PoC: fetch Codex usage once, log it, do NOT touch the serial
    port. The on-wire protocol still emits 'rate claude ...' lines only, so a
    real Codex tx would mislabel the data; Phase 5c will extend the protocol
    and scanner side to accept 'rate codex ...'."""
    try:
        import rb_codex
    except ImportError as e:
        log.error("rb_codex unavailable: %s", e)
        return 1
    if not rb_codex.codex_available():
        log.error(
            "no Codex auth at %s - run `codex login` first.",
            rb_codex.codex_auth_path(),
        )
        return 2
    try:
        auth = rb_codex.load_codex_auth()
        age = rb_codex.token_age_days(auth)
        if age is not None:
            warn = " (>= refresh threshold)" if age >= rb_codex.TOKEN_AGE_WARN_DAYS else ""
            log.info(
                "codex token age: %d days%s (last_refresh=%s)",
                age, warn, auth.get("last_refresh"),
            )
        data = rb_codex.fetch_codex_usage(auth)
        summary = rb_codex.codex_account_summary(data)
        log.info(
            "codex account: %s (plan=%s, account_id=%s)",
            summary.get("email"), summary.get("plan_type"), summary.get("account_id"),
        )
        sample = rb_codex.parse_codex_usage(data)
        log.info(
            "codex usage: 5h=%d%% (reset in %ds) weekly=%d%% (reset in %ds)",
            sample.pct5h, sample.sec5h, sample.pct_weekly, sample.sec_weekly,
        )
        log.info(
            "would tx: 'rate codex %d %d %d %d' (NOT sent - Phase 5b PoC only)",
            sample.pct5h, sample.pct_weekly, sample.sec5h, sample.sec_weekly,
        )
        return 0
    except RuntimeError as e:
        log.error("%s", e)
        return 1
    except requests.RequestException as e:
        log.error("codex request failed: %s", e)
        return 1
    except Exception:
        log.exception("unexpected codex failure")
        return 1


def main() -> int:
    ap = argparse.ArgumentParser(description="Prospector rate-limit bridge")
    ap.add_argument("--config", default=None, help="config file path (default: platformdirs)")
    ap.add_argument("--once", action="store_true", help="single fetch then exit")
    ap.add_argument(
        "--codex-once", dest="codex_once", action="store_true",
        help="(Phase 5b PoC) fetch Codex usage once via ~/.codex/auth.json, "
             "log the result, do NOT send to serial; then exit",
    )
    ap.add_argument("--port", help="override CDC port, e.g. COM39")
    ap.add_argument(
        "--interval", type=int, default=None,
        help=f"polling interval in seconds, 0 = manual (default: from config or {DEFAULT_POLL_S})",
    )
    ap.add_argument("--debug", action="store_true")
    ap.add_argument("--setup", action="store_true", help="open setup wizard and exit")
    ap.add_argument("--no-tray", action="store_true", help="daemon only, no system tray icon")
    ap.add_argument(
        "--headless", dest="no_tray", action="store_true", help="alias for --no-tray"
    )
    args = ap.parse_args()

    log = _setup_logging(args.debug)

    if args.setup:
        try:
            from rb_wizard import run_wizard
        except ImportError as e:
            log.error("wizard unavailable: %s", e)
            log.error("install deps first:  python -m pip install -r requirements.txt")
            return 1
        run_wizard()
        return 0

    if args.codex_once:
        return _run_codex_once(log)

    config_path = Path(args.config) if args.config else CONFIG_PATH
    if not config_path.exists() and not args.once:
        log.info("no config at %s - opening setup wizard", config_path)
        try:
            from rb_wizard import run_wizard
        except ImportError as e:
            log.error("wizard unavailable: %s", e)
            log.error("install deps first:  python -m pip install -r requirements.txt")
            return 1
        run_wizard()
        if not config_path.exists():
            log.info("wizard cancelled; exiting.")
            return 0

    if args.once:
        return _run_once(args, log)

    controller = DaemonController(args, log)

    use_tray = not args.no_tray
    TrayController = None
    if use_tray:
        try:
            from rb_tray import TrayController  # type: ignore[no-redef]
        except ImportError as e:
            log.warning("tray unavailable (%s) - running headless", e)
            use_tray = False

    watcher = ConfigWatcher(controller)
    watcher.start()

    if not use_tray:
        try:
            return controller.run()
        finally:
            controller.stop()
            watcher.join(timeout=2.0)

    tray_ref: list = [None]

    def daemon_thread() -> None:
        try:
            controller.run()
        except Exception:
            log.exception("daemon thread died")
        finally:
            tray = tray_ref[0]
            if tray is not None:
                tray.stop()

    t = threading.Thread(target=daemon_thread, daemon=True, name="rate-bridge-daemon")
    t.start()

    tray = TrayController(
        controller=controller,
        on_setup=_launch_wizard_subprocess,
    )
    tray_ref[0] = tray
    try:
        tray.run()  # blocks on main thread until quit
    finally:
        controller.stop()
        t.join(timeout=2.0)
        watcher.join(timeout=2.0)
    return 0


if __name__ == "__main__":
    sys.exit(main())
