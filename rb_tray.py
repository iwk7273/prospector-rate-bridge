"""pystray-based system tray icon.

The tray runs on the main thread (pystray requirement on Windows / macOS).
A background DaemonController drives the actual fetch+send loop and pushes
status snapshots here via add_listener(); the tray reflects them in the
icon color (ok vs dim) and tooltip, and exposes:

  - 「いますぐ更新」 — request_refresh()
  - 「更新間隔」     — set_interval(0|60|120|300|900|1800)
  - 「設定を開く...」 — relaunch the wizard in a subprocess
  - フォルダ open, 終了
"""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Optional

import pystray
from PIL import Image, ImageDraw, ImageFont

from rb_core import CONFIG_DIR, INTERVAL_PRESETS, LOG_DIR, format_age_ja


def _load_font(size: int):
    try:
        return ImageFont.truetype("arial.ttf", size)
    except OSError:
        try:
            return ImageFont.truetype("DejaVuSans-Bold.ttf", size)
        except OSError:
            return ImageFont.load_default()


def _draw_icon(bg_rgba, text_rgba) -> Image.Image:
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((4, 4, 60, 60), radius=14, fill=bg_rgba)
    d.text((20, 10), "C", font=_load_font(36), fill=text_rgba)
    return img


def _make_icon_ok() -> Image.Image:
    # Brown rounded square, white C.
    return _draw_icon((176, 122, 87, 255), (255, 255, 255, 255))


def _make_icon_err() -> Image.Image:
    # Dimmed gray rounded square + small red dot top-right to flag failure.
    img = _draw_icon((96, 96, 96, 255), (210, 210, 210, 255))
    d = ImageDraw.Draw(img)
    d.ellipse((44, 6, 60, 22), fill=(220, 60, 60, 255))
    return img


def _reveal(path: Path) -> None:
    p = str(path)
    if sys.platform == "win32":
        subprocess.Popen(["explorer", p])
    elif sys.platform == "darwin":
        subprocess.Popen(["open", p])
    else:
        subprocess.Popen(["xdg-open", p])


def _interval_label(seconds: int) -> str:
    if seconds <= 0:
        return "手動"
    if seconds % 60 == 0:
        return f"{seconds // 60} 分"
    return f"{seconds} 秒"


class TrayController:
    def __init__(
        self,
        controller,
        on_setup: Callable[[], None],
    ) -> None:
        self._daemon = controller
        self._on_setup = on_setup
        self._icon_ok = _make_icon_ok()
        self._icon_err = _make_icon_err()
        self._snapshot = controller.snapshot()
        self._icon = pystray.Icon(
            "prospector-rate-bridge",
            self._icon_ok,
            self._compose_title(self._snapshot),
            menu=self._build_menu(),
        )
        controller.add_listener(self._on_status)

    # ----- Menu construction --------------------------------------------------

    def _build_menu(self) -> pystray.Menu:
        return pystray.Menu(
            pystray.MenuItem(lambda _item: self._tooltip_line(), None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("いますぐ更新", self._refresh_now),
            pystray.MenuItem("更新間隔", self._build_interval_menu()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("設定を開く...", self._open_settings),
            pystray.MenuItem("設定フォルダを開く", lambda _i, _it: _reveal(CONFIG_DIR)),
            pystray.MenuItem("ログフォルダを開く", lambda _i, _it: _reveal(LOG_DIR)),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("終了", self._quit),
        )

    def _build_interval_menu(self) -> pystray.Menu:
        items = []
        for label, secs in INTERVAL_PRESETS:
            items.append(
                pystray.MenuItem(
                    label,
                    self._make_interval_setter(secs),
                    radio=True,
                    checked=self._make_interval_checker(secs),
                )
            )
        return pystray.Menu(*items)

    def _make_interval_setter(self, seconds: int) -> Callable:
        def _set(_icon=None, _item=None):
            try:
                self._daemon.set_interval(seconds)
            except Exception:
                pass
        return _set

    def _make_interval_checker(self, seconds: int) -> Callable:
        def _check(_item=None) -> bool:
            try:
                return self._daemon.interval_s == seconds
            except Exception:
                return False
        return _check

    # ----- Menu actions -------------------------------------------------------

    def _refresh_now(self, _icon=None, _item=None) -> None:
        try:
            self._daemon.request_refresh()
        except Exception:
            pass

    def _open_settings(self, _icon=None, _item=None) -> None:
        try:
            self._on_setup()
        except Exception:
            pass

    def _quit(self, _icon=None, _item=None) -> None:
        try:
            self._daemon.stop()
        finally:
            try:
                self._icon.stop()
            except Exception:
                pass

    # ----- Status / tooltip ---------------------------------------------------

    def _tooltip_line(self) -> str:
        snap = self._snapshot
        interval = _interval_label(snap.interval_s)
        if snap.ok:
            age = self._age_label(snap.last_success_ts)
            return f"Status: {snap.text}  ({age} / 更新間隔: {interval})"
        # Error / starting branch.
        if snap.last_success_ts is None:
            return f"Status: ⚠ {snap.text}  (未成功 / 更新間隔: {interval})"
        age = self._age_label(snap.last_success_ts)
        return f"Status: ⚠ {snap.text}  (最終成功 {age} / 更新間隔: {interval})"

    def _compose_title(self, snap) -> str:
        prefix = "Prospector Rate Bridge — "
        if snap.ok:
            return prefix + snap.text
        if snap.last_success_ts is None:
            return prefix + f"⚠ {snap.text}"
        age = self._age_label(snap.last_success_ts)
        return prefix + f"⚠ {snap.text} (最終成功 {age})"

    @staticmethod
    def _age_label(ts: Optional[float]) -> str:
        if ts is None:
            return "未成功"
        return format_age_ja(time.time() - ts)

    # ----- Listener / lifecycle ----------------------------------------------

    def _on_status(self, snap) -> None:
        self._snapshot = snap
        try:
            self._icon.icon = self._icon_ok if snap.ok else self._icon_err
            self._icon.title = self._compose_title(snap)
            self._icon.update_menu()
        except Exception:
            pass

    def set_status(self, text: str) -> None:
        """Legacy entry point preserved for older callers."""
        # Build a fake snapshot just for tooltip.
        try:
            self._icon.title = f"Prospector Rate Bridge — {text}"
            self._icon.update_menu()
        except Exception:
            pass

    def stop(self) -> None:
        try:
            self._icon.stop()
        except Exception:
            pass

    def run(self) -> None:
        # Blocks on the main thread until _quit is called.
        self._icon.run()
