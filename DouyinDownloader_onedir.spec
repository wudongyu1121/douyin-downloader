# -*- mode: python ; coding: utf-8 -*-

# curl_cffi 带一个编译好的 _wrapper.pyd（静态链接 libcurl-impersonate）。
# PyInstaller 对它的二进制依赖识别不全，必须显式 collect，否则打出来的 exe
# 一 import 就报 "cannot import name '_wrapper'"。
from PyInstaller.utils.hooks import collect_all

_cc_datas, _cc_binaries, _cc_hidden = collect_all("curl_cffi")


a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=_cc_binaries,
    datas=[('assets/app.ico', 'assets'), ('assets/icons', 'assets/icons')] + _cc_datas,
    hiddenimports=_cc_hidden,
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
    name='DouyinDownloader_onedir',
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
    icon=['assets/app.ico'],
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='DouyinDownloader_onedir',
)
