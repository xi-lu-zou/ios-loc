# 定位助手 · 打包说明

目标：双击就能用，不用装 Python、不用 pip、不用输命令。打包成一个安装包
`定位助手-Setup.exe`，装完桌面上有“定位助手”图标，双击直接打开地图模式。

## 打包出来的东西

- `定位助手.exe`：单 exe（onedir），含主程序 `ios_loc.py` + 地图模块
  `ios_loc_map.py` + pymobiledevice3 + Pillow。控制台留着：命令行模式
  （提问/set/list/clear/setup/check）本来就要控制台；地图模式下控制台
  当日志窗口用，能看到“正在检查手机…”之类的进度。
- 安装包 `定位助手-Setup.exe`：Inno Setup 打的，装到 `C:\Program Files\定位助手`，
  桌面图标默认直接打开地图模式；开始菜单里另有“命令行”入口。

## 苹果驱动带不走

苹果驱动（Apple 设备/iTunes）是系统级驱动，打包带不走——但电脑上已经装好了
（快乐跑步就是靠它连手机的），不用重复装。只要电脑上已经装好 Apple 设备
（微软商店）或 iTunes，定位助手就能认到手机。**不要让用户重复装 Python**，
exe 里 Python 已经打进去了。

## 打包怎么跑：GitHub Actions（推荐，和快乐跑步同款）

Linux 上打不出 Windows 安装包，走 GitHub Actions（windows-latest 跑全套）。
把本目录的全部文件放进一个 GitHub 仓库，在仓库里放
`.github/workflows/build.yml`（内容如下），推到 main 就自动打包并发 Release。

```yaml
name: 打包定位助手

on:
  push:
    branches: [main]
  workflow_dispatch:

permissions:
  contents: write

jobs:
  build:
    runs-on: windows-latest
    defaults:
      run:
        shell: pwsh
    steps:
      - uses: actions/checkout@v4

      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"

      - name: 安装依赖
        run: |
          python -m pip install --upgrade pip
          pip install -r requirements.txt pyinstaller

      - name: 安装 Inno Setup
        run: choco install innosetup -y

      - name: 打包 exe（PyInstaller）
        run: pyinstaller ios_loc.spec

      - name: 打安装包（Inno Setup）
        run: |
          $iscc = "C:\Program Files (x86)\Inno Setup 6\ISCC.exe"
          & $iscc installer.iss
          Get-ChildItem dist\installer

      - name: 发布 Release
        env:
          GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}
          GH_REPO: ${{ github.repository }}
        run: |
          $ver = (Select-String -Path ios_loc.py -Pattern 'APP_VERSION = "([^"]+)"').Matches.Groups[1].Value
          $tag = "v$ver"
          $installer = "dist\installer\定位助手-Setup.exe"
          if (-not (Test-Path $installer)) { throw "找不到安装包：$installer" }
          if (gh release view $tag --json tagName 2>$null) {
            gh release upload $tag $installer --clobber
          } else {
            gh release create $tag $installer --title "定位助手 $ver" --notes "iPhone 改定位：地图上搜地址、点选位置，确认后改定位；点了“恢复真实定位”才恢复。"
          }
```

注意：
- 打包脚本里不要出现任何密码、密钥、节点链接（本程序本来就没有）。
- 版本号在 `ios_loc.py` 的 `APP_VERSION` 里，改了它、推上去就会发新版。
- 和快乐跑步一样，中文 exe 名在 `gh release upload` 时可能被截掉前缀；
  若 Release 里的资产名不对，用 `gh api` 改回来（快乐跑步的
  `build-kuaile.yml` 里有现成做法），或下载后手动改名也能用。

## 本地 Windows 上手动打

1. 装 Python 3.12（官网 python.org，勾上 Add to PATH）。
2. 装 Inno Setup 6（jrsoftware.org）。
3. 在本目录打开 PowerShell：
   ```powershell
   pip install -r requirements.txt pyinstaller
   pyinstaller ios_loc.spec
   & "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" installer.iss
   ```
4. 安装包在 `dist\installer\定位助手-Setup.exe`。

## 打包的关键实现（别删）

- `ios_loc.spec`：`collect_all(pymobiledevice3)` + 显式 hiddenimports。
  pymobiledevice3 的 Typer CLI 在 `pymobiledevice3/__main__.py`，没有
  `pymobiledevice3.cli.cli` 模块；子命令是运行时动态 import 的，PyInstaller
  静态分析扫不到，不写 hiddenimports 打出来的 exe 一跑定位就报错。
- `ios_loc.py` 的 `--pymd` 自调用：冻结后 exe 自己就是解释器，
  `exe -m pymobiledevice3` 行不通；`PMD3` 在 frozen 时自动切成
  `[exe, --pymd]`，exe 以 pymobiledevice3 的 `__main__` 重跑自己。
  源码模式下还是 `[python, -m, pymobiledevice3]`，行为不变。
- `console=True`：单 exe 又要命令行又要地图，控制台必须留着。
