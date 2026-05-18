"""Auto-start registration: Windows Task Scheduler + macOS launchd.

Used by the wizard's "Run at login" checkbox. Linux is intentionally
unimplemented for now - the daemon still runs fine there, users just
have to wire systemd-user or .desktop themselves.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

APP_NAME = "Prospector Rate Bridge"
TASK_NAME = "ProspectorRateBridge"
LAUNCHD_LABEL = "com.prospector.rate-bridge"


def _is_frozen() -> bool:
    """True when running from a PyInstaller bundle (.exe / .app)."""
    return getattr(sys, "frozen", False)


def _python_exe(prefer_windowed: bool = True) -> str:
    if _is_frozen():
        # The bundle's own executable is the entry point.
        return sys.executable
    if sys.platform == "win32" and prefer_windowed:
        pw = Path(sys.executable).with_name("pythonw.exe")
        if pw.exists():
            return str(pw)
    return sys.executable


def _script_path() -> str | None:
    """Path to prospector_rate_bridge.py, or None when running frozen."""
    if _is_frozen():
        return None
    return str(Path(__file__).resolve().parent / "prospector_rate_bridge.py")


def supported() -> bool:
    return sys.platform in ("win32", "darwin")


def is_registered() -> bool:
    if sys.platform == "win32":
        r = subprocess.run(
            ["schtasks", "/Query", "/TN", TASK_NAME],
            capture_output=True, text=True,
        )
        return r.returncode == 0
    if sys.platform == "darwin":
        return _launchd_plist_path().exists()
    return False


def register() -> None:
    if sys.platform == "win32":
        _register_windows()
    elif sys.platform == "darwin":
        _register_macos()
    else:
        raise NotImplementedError(f"Auto-start not supported on {sys.platform}.")


def unregister() -> None:
    if sys.platform == "win32":
        _unregister_windows()
    elif sys.platform == "darwin":
        _unregister_macos()
    else:
        raise NotImplementedError(f"Auto-start not supported on {sys.platform}.")


# ---- Windows ----

WINDOWS_TASK_XML = """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>{description}</Description>
    <Author>{author}</Author>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>{user_id}</UserId>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{user_id}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <RestartOnFailure>
      <Interval>PT1M</Interval>
      <Count>3</Count>
    </RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{command}</Command>
      <Arguments>{arguments}</Arguments>
      <WorkingDirectory>{cwd}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def _current_user_id() -> str:
    """Return DOMAIN\\username (or just username) for the current user.

    schtasks /XML requires <UserId> on the Principal — without it the task
    falls back to a SYSTEM-like default and non-admin /Create gets denied.
    """
    domain = os.environ.get("USERDOMAIN")
    user = os.environ.get("USERNAME") or "User"
    if domain:
        return f"{domain}\\{user}"
    return user


def _register_windows() -> None:
    py = _python_exe(prefer_windowed=True)
    script = _script_path()
    if script is None:
        # Frozen .exe: invoke the bundle directly, no script arg, cwd next to it.
        arguments = ""
        cwd = str(Path(py).parent)
    else:
        arguments = f'"{script}"'
        cwd = str(Path(script).parent)
    user_id = _current_user_id()
    xml_text = WINDOWS_TASK_XML.format(
        description=xml_escape(f"{APP_NAME} - Claude usage forwarder for Prospector scanner"),
        author=xml_escape(user_id),
        user_id=xml_escape(user_id),
        command=xml_escape(py),
        arguments=xml_escape(arguments),
        cwd=xml_escape(cwd),
    )
    # schtasks /XML requires UTF-16-LE with BOM.
    fd, xml_path = tempfile.mkstemp(suffix=".xml")
    os.close(fd)
    Path(xml_path).write_bytes(b"\xff\xfe" + xml_text.encode("utf-16-le"))
    xml_err: str | None = None
    try:
        r = subprocess.run(
            ["schtasks", "/Create", "/TN", TASK_NAME, "/XML", xml_path, "/F"],
            capture_output=True, text=True,
        )
        if r.returncode == 0:
            return
        xml_err = (r.stderr or r.stdout).strip()
    finally:
        try:
            os.unlink(xml_path)
        except OSError:
            pass

    # Fallback: simple /SC ONLOGON form with /RL LIMITED. Drops the extras
    # (RestartOnFailure, WorkingDirectory) but works without admin on
    # locked-down machines where /XML still trips Access denied.
    tr = f'"{py}"' if script is None else f'"{py}" "{script}"'
    r2 = subprocess.run(
        [
            "schtasks", "/Create", "/SC", "ONLOGON", "/TN", TASK_NAME,
            "/TR", tr, "/RL", "LIMITED", "/F",
        ],
        capture_output=True, text=True,
    )
    if r2.returncode != 0:
        fallback_err = (r2.stderr or r2.stdout).strip()
        raise RuntimeError(
            f"schtasks create failed: {xml_err} "
            f"(fallback /SC ONLOGON also failed: {fallback_err})"
        )


def _unregister_windows() -> None:
    r = subprocess.run(
        ["schtasks", "/Delete", "/TN", TASK_NAME, "/F"],
        capture_output=True, text=True,
    )
    combined = (r.stderr + r.stdout).lower()
    if r.returncode != 0 and "cannot find" not in combined and "does not exist" not in combined:
        raise RuntimeError(f"schtasks delete failed: {(r.stderr or r.stdout).strip()}")


# ---- macOS ----

def _launchd_plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"


MACOS_PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{label}</string>
    <key>ProgramArguments</key>
    <array>
{program_arguments}
    </array>
    <key>WorkingDirectory</key>
    <string>{cwd}</string>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>StandardOutPath</key>
    <string>{log}</string>
    <key>StandardErrorPath</key>
    <string>{log}</string>
</dict>
</plist>
"""


def _register_macos() -> None:
    py = _python_exe(prefer_windowed=False)
    script = _script_path()
    if script is None:
        # Frozen .app: invoke the bundle's executable directly.
        args = [py, "--no-tray"]
        cwd = str(Path(py).parent)
    else:
        args = [py, script, "--no-tray"]
        cwd = str(Path(script).parent)
    program_arguments = "\n".join(
        f"        <string>{xml_escape(a)}</string>" for a in args
    )
    log_dir = Path.home() / "Library" / "Logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log = str(log_dir / "prospector-rate-bridge.log")
    plist = MACOS_PLIST.format(
        label=LAUNCHD_LABEL,
        program_arguments=program_arguments,
        cwd=cwd,
        log=log,
    )
    path = _launchd_plist_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(plist, encoding="utf-8")
    subprocess.run(["launchctl", "unload", str(path)], capture_output=True)
    r = subprocess.run(
        ["launchctl", "load", "-w", str(path)],
        capture_output=True, text=True,
    )
    if r.returncode != 0:
        raise RuntimeError(f"launchctl load failed: {(r.stderr or r.stdout).strip()}")


def _unregister_macos() -> None:
    path = _launchd_plist_path()
    if path.exists():
        subprocess.run(["launchctl", "unload", str(path)], capture_output=True)
        try:
            path.unlink()
        except OSError as e:
            raise RuntimeError(f"failed to remove {path}: {e}") from e
