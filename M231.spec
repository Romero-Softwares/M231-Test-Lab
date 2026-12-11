# -*- mode: python ; coding: utf-8 -*-

import os


release_name = os.environ.get("M231_RELEASE_NAME", "M231v7")

a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=[
        ('driver\\ftd2xx.dll', 'driver'),
        ('driver\\ftd2xx64.dll', 'driver'),
        ('driver\\virtual_d2xx.dll', 'driver'),
        ('driver\\virtual_d2xx64.dll', 'driver'),
    ],
    datas=[('assets\\m231pro-icon.ico', 'assets')],
    hiddenimports=[
        'winrt.windows.devices.geolocation',
        'winrt.windows.foundation',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=release_name,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon='assets\\m231pro-icon.ico',
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name=release_name,
)
