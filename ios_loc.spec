# -*- mode: python ; coding: utf-8 -*-
import re

# 三处版本号必须一致，否则打包直接失败。2.3.0 就栽在这里：发布号是
# 2.3.0，app.py 里却还是 2.2.1，检查更新永远以为有新版、反复重装。
def _ver(path, pattern):
    m = re.search(pattern, open(path, encoding="utf-8").read(), re.M)
    return m.group(1) if m else None

_versions = {
    "app.py": _ver("app.py", r'^VERSION = "([^"]+)"'),
    "ios_loc.py": _ver("ios_loc.py", r'^APP_VERSION = "([^"]+)"'),
    "installer.iss": _ver("installer.iss", r"^AppVersion=(.+)$"),
}
if len(set(_versions.values())) != 1 or None in _versions.values():
    raise SystemExit(f"版本号不一致，停止打包：{_versions}")

from PyInstaller.utils.hooks import collect_all, copy_metadata

datas, binaries, hiddenimports = [], [], []
for pkg in ("pymobiledevice3", "webview", "pytun_pmd3", "pyimg4"):
    d, b, h = collect_all(pkg)
    datas += d; binaries += b; hiddenimports += h

for pkg in ('pymobiledevice3','pyimg4','pytun_pmd3'):
    datas += copy_metadata(pkg)

a = Analysis(["app.py"], pathex=[], binaries=binaries, datas=datas,
             hiddenimports=hiddenimports + ["clr"], hookspath=[],
             runtime_hooks=[], excludes=[], noarchive=False)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="loc-assistant",
          debug=False, strip=False, upx=False, console=False)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False,
               name="loc-assistant")
