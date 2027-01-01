# -*- mode: python ; coding: utf-8 -*-
import re
from PyInstaller.utils.hooks import collect_all

# 版本号唯一来源是 config.APP_VERSION；用正则读避免 import config 的建目录副作用
APP_VERSION = re.search(
    r"APP_VERSION\s*=\s*['\"]([^'\"]+)['\"]",
    open('config.py', encoding='utf-8').read()
).group(1)

datas = [
    ('third_party_config.json', '.'),
    ('gui/icon.png', 'gui'),
    ('lib/tags_database.enc', 'lib'),
    ('player', 'player'),
]
binaries = []
# 显式声明动态/延迟导入的内部与第三方模块，避免 PyInstaller 静态分析遗漏
hiddenimports = [
    'flask',
    'werkzeug.serving',
    'lib.adapter_factory',
    'lib.base_adapter',
    'lib.javdb_adapter',
    'lib.javbus_adapter',
    'lib.jav321_adapter',
    'lib.scrape_errors',
    'lib.rate_limiter',
    'lib.updater',
    'lib.nfo_generator',
    'gui.update_dialog',
    'gui.settings_dialog',
    'gui.macos_accessibility',
    'gui.player_service',
]
tmp_ret = collect_all('curl_cffi')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]


a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        'PySide6.QtWebEngineCore', 'PySide6.QtWebEngineWidgets', 'PySide6.Qt3DCore',
        'PySide6.QtQuick', 'PySide6.QtQml', 'PySide6.QtMultimedia', 'PySide6.QtCharts',
        'tkinter',
    ],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='JAV SCRAPER',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['icon.icns'],
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='JAV SCRAPER',
)
app = BUNDLE(
    coll,
    name='JAV SCRAPER.app',
    icon='icon.icns',
    bundle_identifier='com.sangokvip.javscraper',
    info_plist={
        'CFBundleDisplayName': 'JAV SCRAPER',
        'CFBundleName': 'JAV SCRAPER',
        'CFBundleShortVersionString': APP_VERSION,
        'CFBundleVersion': APP_VERSION,
        'NSRequiresAquaSystemAppearance': 'No',
        'NSDocumentsFolderUsageDescription': '需要访问文档文件夹以整理视频',
        'NSDownloadsFolderUsageDescription': '需要访问下载文件夹以整理视频',
        'NSDesktopFolderUsageDescription': '需要访问桌面文件夹以整理视频',
        'NSNetworkVolumesUsageDescription': '需要访问网络共享卷（NAS 等）以整理您的影片和写入元数据',
        'NSRemovableVolumesUsageDescription': '需要访问移动硬盘/U盘以整理您的影片和写入元数据',
    }
)
