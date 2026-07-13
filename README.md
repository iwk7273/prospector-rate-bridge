# Prospector Rate Bridge

Host-side daemon that streams Claude usage stats to a Prospector
Meteorite scanner over USB CDC. Polls the same
`https://claude.ai/api/organizations/<orgId>/usage` endpoint that
[claude-usage-widget](https://github.com/SlavomirDurej/claude-usage-widget)
uses (authenticated via the `sessionKey` cookie) and forwards the
result as a one-line message.

Protocol on the wire (matches `host_rate_rx.c` in the
`prospector_meteorite` shield):

```
rate claude <pct5h> <pctW> <sec5h> <secW>\n
```

The daemon ships with a Tk **setup wizard** and a **system tray
icon**, so day-one setup is mostly clicks. A second **Codex source** is
opt-in via the wizard: the daemon reads `~/.codex/auth.json` (written
by `codex login`) and hits the same
`chatgpt.com/backend-api/wham/usage` endpoint
[CodexBar](https://github.com/steipete/CodexBar) uses, then forwards
the result as a second wire line:

```
rate codex <pct5h> <pctW> <sec5h> <secW>\n
```

The scanner allocates separate display rows per source. **Either
source is optional**, so the wizard accepts Claude-only, Codex-only,
or both. The Codex OAuth access token is **refreshed automatically**
via the same `refresh_token` grant the Codex CLI uses, so the only
time you need to re-run `codex login` is when the refresh token
itself expires (months, not days).

Supported hosts: Windows 10 / 11, macOS 12+. Linux runs the daemon
fine, but auto-start registration there is left as an exercise.

## Quick start

Two paths: standalone `.exe` (no Python install needed) or run from
source.

### Standalone `.exe` (Windows)

```powershell
# 1. plug the Prospector scanner in over USB
# 2. double-click prospector-rate-bridge.exe (or run it from a terminal)
.\prospector-rate-bridge.exe
```

First launch opens the setup wizard automatically. The tray icon lives
in the system tray after Finish. See [Building the .exe / .app](#building-the-exe--app)
to produce the binary yourself, or grab one from a release.

### From source

```powershell
# 1. install Python deps (one-time)
python -m pip install -r requirements.txt

# 2. plug the Prospector scanner in over USB

# 3. run it — first launch opens the setup wizard automatically
python prospector_rate_bridge.py
```

The wizard UI is Japanese. It walks you through five screens:

1. **ようこそ** (Welcome) — what the wizard is going to do.
2. **claude.ai 認証情報** (Credentials) — paste your `sessionKey`
   cookie, click *Organization を取得*, pick the org from the dropdown
   (no more manual UUID hunt). **Leave blank if you only want Codex.**
3. **Codex 連携 (オプション)** — auto-detects `~/.codex/auth.json`.
   Shows the detected `account_id` / `last_refresh`. Hit **API テスト**
   to verify the token still works against `chatgpt.com`. Tick the
   "Codex の使用状況も scanner に送信する" checkbox to opt in. If you
   have not run `codex login` yet, the section greys out and you can
   skip past it. The daemon will keep the token fresh on its own.
4. **scanner 接続** (Device) — pick the COM port (Prospector ports
   are marked *(自動検出)*), click *接続テスト*; you should see
   `OK: hello meteorite-rate v1`.
5. **自動起動と保存** (Finish) — optionally tick the "log-on autostart"
   box (registers a Task Scheduler entry on Windows or a launchd
   `LaunchAgent` on macOS), then click *完了*.

After Finish, the wizard window closes and (when running the daemon
in tray mode) a small tray icon shows the latest sample, e.g.
`Prospector Rate Bridge — 5h 23% | weekly 41%`.

## Getting the `sessionKey` cookie

Open <https://claude.ai> in your browser while logged in, then open
DevTools (F12) and go to:

```
Application -> Cookies -> https://claude.ai -> sessionKey row -> Value
```

Copy the value (it's a long `sk-ant-sid01-...` string) and paste it
into the wizard's `sessionKey` field. The wizard then calls
`https://claude.ai/api/organizations` itself and lets you pick the
org from a dropdown — you no longer need to grab the UUID manually.

> The `sessionKey` is a long-lived auth credential. Keep
> `config.json` to your user account (the platform defaults under
> `%APPDATA%` / `~/Library/Application Support/` are fine). If you
> suspect leakage, log out of claude.ai once to rotate the cookie.

## CLI cheat sheet

The flags are identical whether you invoke `python prospector_rate_bridge.py`
or the bundled `prospector-rate-bridge.exe` / `.app`. Examples below use
the Python form; substitute the binary if you're on the standalone build.

```powershell
# default — daemon + system tray (Windows / macOS)
python prospector_rate_bridge.py

# just open the wizard (e.g. to change orgs or rotate sessionKey)
python prospector_rate_bridge.py --setup

# single one-shot fetch + tx, then exit (useful for wiring check)
python prospector_rate_bridge.py --once

# daemon only, no tray (default for Task Scheduler / launchd)
python prospector_rate_bridge.py --no-tray

# verbose
python prospector_rate_bridge.py --debug

# force a specific COM port
python prospector_rate_bridge.py --port COM39

# single one-shot fetch of Codex only (logs result, never touches serial)
python prospector_rate_bridge.py --codex-once
```

If multiple Prospector devices enumerate (e.g. keyboard + scanner
both expose VID/PID `2886:802F`), pick the scanner via the wizard
dropdown or `--port COMxx` — the daemon logs a warning if more than
one matches.

## Tray menu

When running in the default mode (no `--no-tray`), the tray icon
exposes (all labels are Japanese):

- **Status: …** — read-only line showing the latest sample or last
  error (e.g. Claude-only `Status: 5h 23% | 週次 41% (15秒前 / 更新間隔: 5 分)`;
  with Codex enabled `Status: Claude 23%/7% | Codex 0%/0% (15秒前 / 更新間隔: 5 分)`;
  on failure `Status: ⚠ Claude 23%/7% | Codex ⚠ (最終成功 12分前 / 更新間隔: 5 分)`).
- **いますぐ更新** — fires an immediate fetch + serial-send, regardless
  of the polling interval.
- **更新間隔 ▸ 手動 / 1分 / 2分 / 5分 / 15分 / 30分** — radio submenu.
  Picking a value persists it as `pollIntervalS` in `config.json` so it
  survives restarts. **手動** disables auto-polling entirely; refresh
  only on **いますぐ更新** or on a config-file change.
- **設定を開く...** — relaunches the wizard in a separate process so
  you can update credentials / port without restarting the daemon.
- **設定フォルダを開く / ログフォルダを開く** — pops Explorer/Finder at
  the platformdirs-resolved location.
- **終了** — stops the daemon cleanly.

The tray icon switches between a normal (brown) variant and a dimmed
(gray with a red dot) variant whenever the last refresh failed, so you
can see at a glance whether the daemon is healthy.

A background mtime watcher detects when `config.json` is saved (e.g. by
the wizard) and triggers an immediate refresh, so credential changes
apply in seconds — no daemon restart needed.

## Files & paths

| Path | What |
|---|---|
| `config.json` | Wizard-managed config (sessionKey, orgId, port, baud, `codexEnabled`) plus the tray-managed `pollIntervalS` (seconds; `0` = manual mode). Under `%APPDATA%\prospector-rate-bridge\` on Windows, `~/Library/Application Support/prospector-rate-bridge/` on macOS. |
| `rate-bridge.log` | Rotating daemon log (3 × 500 KB). Under `%LOCALAPPDATA%\prospector-rate-bridge\Logs\` on Windows, `~/Library/Logs/prospector-rate-bridge/` on macOS. |
| Task Scheduler / launchd | Wizard registers `ProspectorRateBridge` (Win) or `com.prospector.rate-bridge` LaunchAgent (mac) when the auto-start box is ticked. |

## Module layout

```
prospector-rate-bridge/
├── prospector_rate_bridge.py   entry point: CLI, daemon loop, tray dispatch
├── rb_core.py                  shared: Claude API, serial helpers, paths, Sample
├── rb_codex.py                 Codex source: auth.json + chatgpt.com/wham/usage
├── rb_wizard.py                Tk 5-step setup wizard
├── rb_tray.py                  pystray status icon (Windows / macOS)
├── rb_autostart.py             Task Scheduler / launchd registration
├── prospector-rate-bridge.spec PyInstaller spec (one-file, windowed)
├── build.ps1                   Windows .exe build helper
├── requirements.txt
├── requirements-build.txt      adds pyinstaller for packaging
├── config.example.json
└── README.md
```

The scanner side lives in
`firmware/Prospector/prospector-zmk-module/boards/shields/prospector_meteorite/src/host_rate_rx.{c,h}`.

## Building the .exe / .app

Both builds use PyInstaller and the shared `prospector-rate-bridge.spec`
in this directory. The resulting binary is one-file and windowed (no
console window), and handles every CLI mode internally — wizard,
daemon, tray, `--once`, `--port`, etc.

### Windows (one-file `.exe`)

```powershell
./build.ps1
```

Output: `dist/prospector-rate-bridge.exe` (~25-40 MB). Copy that single
file anywhere on the target machine and run it. The wizard, autostart
registration, and tray's "Open settings…" all re-invoke the same exe.

### macOS (`.app` bundle)

```bash
python -m pip install -r requirements-build.txt
pyinstaller --clean -y prospector-rate-bridge.spec
```

Output: `dist/Prospector Rate Bridge.app/`. Move it to `/Applications/`
and launch it. The `Info.plist` sets `LSUIElement=true`, so the app is
menu-bar-only (no Dock icon, no main window — the wizard pops as a
modal window when triggered).

The first launch from outside the Mac App Store may be blocked by
Gatekeeper; right-click the .app and pick *Open* to bypass once.

## Manual auto-start (advanced)

The wizard's auto-start checkbox is the recommended path. If you'd
rather wire it up by hand:

- **Windows**: create a Task Scheduler entry that runs `pythonw.exe`
  with `prospector_rate_bridge.py --no-tray` (or with the tray) at
  log-on. Use *Start in* = the script directory.
- **macOS**: drop a `LaunchAgent` plist at
  `~/Library/LaunchAgents/com.prospector.rate-bridge.plist` and load
  it with `launchctl load -w <path>`. See `rb_autostart.py` for the
  exact template the wizard uses.
- **Linux**: not auto-registered; wire up a systemd-user unit or a
  `.desktop` autostart entry pointing at `prospector_rate_bridge.py`.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| Wizard says "claude.ai rejected sessionKey" | Cookie expired. Log out + back in on claude.ai and re-run `--setup`. |
| *Test connection* says "No 'hello meteorite-rate v1' reply" | Scanner is on older firmware (pre-Phase 3a) or another process holds the COM port. |
| Tray shows `Status: serial error` | Scanner unplugged or port renumbered. Re-plug and wait one poll cycle (default 5 minutes). |
| Scanner row shows `--%` again 30 s after a successful push | You're on pre-fix firmware; the stale window was bumped to 10 min in commit 5da3829. Reflash. |
| No tray icon but daemon log is happy | `pystray` / Pillow not installed, or running on Linux without an active D-Bus session. Use `--no-tray` and confirm. |
