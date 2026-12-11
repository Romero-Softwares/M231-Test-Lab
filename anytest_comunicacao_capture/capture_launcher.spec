# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path

project = Path(SPECPATH)
proxy = project / "proxy" / "x86" / "FTD2XX.DLL"
driver_root = project.parent / "driver"

a = Analysis(
    [str(project / "capture_launcher.py")],
    pathex=[str(project)],
    binaries=[],
    datas=[
        (str(proxy), "proxy/x86"),
        (str(driver_root / "ftd2xx.dll"), "driver"),
        (str(driver_root / "ftd2xx64.dll"), "driver"),
    ],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, a.binaries, a.datas, [], name="CapturadorAnyTest",
    debug=False, bootloader_ignore_signals=False, strip=False, upx=False,
    console=True, disable_windowed_traceback=False, argv_emulation=False,
    target_arch=None, codesign_identity=None, entitlements_file=None,
)
