# PyInstaller spec for prospector-rate-bridge.
#
# Build:
#     pip install -r requirements.txt -r requirements-build.txt
#     pyinstaller --clean -y prospector-rate-bridge.spec
#
# Output:
#     dist/prospector-rate-bridge.exe        (Windows, one-file windowed)
#     dist/Prospector Rate Bridge.app/       (macOS app bundle)
#
# The same exe handles every mode: default (daemon + tray), --setup,
# --once, --no-tray, --debug, --port COMxx. rb_autostart and the tray's
# "Open settings..." action re-invoke sys.executable (the bundle itself).

import sys

block_cipher = None

a = Analysis(
    ["prospector_rate_bridge.py"],
    pathex=[],
    binaries=[],
    datas=[],
    hiddenimports=[
        # pystray loads the platform backend lazily; pin both so PyInstaller
        # picks them up regardless of build host.
        "pystray._win32",
        "pystray._darwin",
        # PIL <-> Tk bridge used by tk PhotoImage on some Pillow versions.
        "PIL._tkinter_finder",
        # serial.tools.list_ports dispatches to the per-OS backend at import.
        "serial.tools.list_ports_windows",
        "serial.tools.list_ports_osx",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name="prospector-rate-bridge",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,  # no console window: daemon + tray + Tk wizard only
    disable_windowed_traceback=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

# BUNDLE is a no-op on non-macOS, so it's safe to keep in the shared spec.
app = BUNDLE(
    exe,
    name="Prospector Rate Bridge.app",
    icon=None,
    bundle_identifier="com.prospector.rate-bridge",
    info_plist={
        "CFBundleName": "Prospector Rate Bridge",
        "CFBundleDisplayName": "Prospector Rate Bridge",
        "CFBundleShortVersionString": "1.0.0",
        "CFBundleVersion": "1.0.0",
        # LSUIElement = menu-bar-only app (no Dock icon, no main window).
        "LSUIElement": True,
        "NSHighResolutionCapable": True,
    },
)
