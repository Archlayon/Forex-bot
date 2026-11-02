# -*- mode: python ; coding: utf-8 -*-

from PyInstaller.utils.hooks import collect_all


mt5_datas, mt5_binaries, mt5_hiddenimports = collect_all("MetaTrader5")
tray_datas, tray_binaries, tray_hiddenimports = collect_all("pystray")
pillow_datas, pillow_binaries, pillow_hiddenimports = collect_all("PIL")

a = Analysis(
    ["native_desk.py"],
    pathex=[r"market-trackers\python"],
    binaries=mt5_binaries + tray_binaries + pillow_binaries,
    datas=mt5_datas + tray_datas + pillow_datas,
    hiddenimports=mt5_hiddenimports
    + tray_hiddenimports
    + pillow_hiddenimports
    + ["market_trackers_data"],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["streamlit", "webview"],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="InstitutionalQuantDesk",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
