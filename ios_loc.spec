# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置（iPhone 改定位 · 地图模式，单 exe）。

打一个 exe（onedir）：定位助手.exe，含主程序 ios_loc.py + 地图模块
ios_loc_map.py + pymobiledevice3 + Pillow。双击就能用，不用装 Python、
不用 pip（见 BUILD.md）。

关键点（快乐跑步踩过的坑）：
- pymobiledevice3 的 Typer CLI 在 pymobiledevice3/__main__.py，没有
  pymobiledevice3.cli.cli 模块；必须 --collect-all pymobiledevice3
  （这里用 collect_all），再加 hiddenimports 兜底。
- 冻结后 exe 自己就是解释器：`exe -m pymobiledevice3` 行不通。
  ios_loc.py 里有 --pymd 自调用（exe --pymd … 以 pymobiledevice3 的
  __main__ 重跑自己），PMD3 在 frozen 时自动切过去。
- 控制台要留着（console=True）：命令行模式（提问/set/list/clear/
  setup/check）本来就要控制台；地图模式下控制台留着当日志看。

用法（Windows PowerShell，见 BUILD.md）：pyinstaller ios_loc.spec
"""
import runpy
from pathlib import Path

from PyInstaller.utils.hooks import (
    collect_all,
    collect_data_files,
    collect_dynamic_libs,
    copy_metadata,
)
from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo,
    StringFileInfo,
    StringStruct,
    StringTable,
    VarFileInfo,
    VarStruct,
    VSVersionInfo,
)

root = Path(SPECPATH)
app_version = runpy.run_path(str(root / "ios_loc.py"))["APP_VERSION"]
version_numbers = tuple(int(part) for part in app_version.split(".")) + (0,)


def version_info(filename):
    return VSVersionInfo(
        ffi=FixedFileInfo(filevers=version_numbers, prodvers=version_numbers, mask=0x3F,
                          flags=0, OS=0x40004, fileType=1, subtype=0, date=(0, 0)),
        kids=[StringFileInfo([StringTable("040904B0", [
            StringStruct("FileDescription", "定位助手"),
            StringStruct("FileVersion", app_version),
            StringStruct("ProductName", "定位助手"),
            StringStruct("ProductVersion", app_version),
            StringStruct("OriginalFilename", filename),
        ])]), VarFileInfo([VarStruct("Translation", [0x409, 1200])])],
    )


datas = []
binaries = []
hiddenimports = []
for package in ("pymobiledevice3", "developer_disk_image", "pytun_pmd3", "Pillow"):
    package_datas, package_binaries, package_hidden = collect_all(package)
    datas.extend(package_datas)
    binaries.extend(package_binaries)
    hiddenimports.extend(package_hidden)

# pymobiledevice3 的子命令是运行时动态 import 的，PyInstaller 静态分析
# 扫不到，必须显式列出来（已在 venv 里逐个验证过都能 import）。
hiddenimports.extend((
    "pymobiledevice3.cli.lockdown",
    "pymobiledevice3.cli.remote",
    "pymobiledevice3.cli.cli_common",
    "pymobiledevice3.exceptions",
    "pymobiledevice3.lockdown",
    "pymobiledevice3.remote.remote_service_discovery",
    "pymobiledevice3.remote.common",
    "pymobiledevice3.remote.tunnel_service",
    "pymobiledevice3.remote.userspace_tunnel",
    "pymobiledevice3.services.amfi",
    "pymobiledevice3.services.mobile_image_mounter",
    "pymobiledevice3.services.dvt.instruments.location_simulation",
    "pymobiledevice3.services.dvt.instruments.dvt_provider",
    "pytun_pmd3",
    "pytun_pmd3.wintun",
))

# 只留设备栈的包元数据（importlib.metadata 要用），不把整个 venv 打进来。
datas.extend(copy_metadata("pymobiledevice3"))
datas.extend(copy_metadata("developer-disk-image"))
datas.extend(copy_metadata("pytun-pmd3"))
datas.extend(copy_metadata("Pillow"))

analysis = Analysis(
    [str(root / "ios_loc.py")],
    pathex=[str(root)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(analysis.pure)

exe = EXE(
    pyz,
    analysis.scripts,
    [],
    exclude_binaries=True,
    name="定位助手",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    # 控制台必须留着：命令行模式要它；地图模式下它当日志窗口用。
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    version=version_info("定位助手.exe"),
)

coll = COLLECT(
    exe,
    analysis.binaries,
    analysis.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="DingWeiZhuShou",
)
