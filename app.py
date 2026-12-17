#!/usr/bin/env python3
"""定位助手：一个软件改 iPhone 定位。

- 卫星地图（Esri World Imagery + 地名标注），全球任意位置
- 输入地址或邮编搜索（OpenStreetMap Nominatim），也可直接在地图上点选
- 点「修改定位」后位置固定保持；不点「恢复真实定位」就不变
- 连接全自动：检测苹果驱动，缺失时自动从苹果官网下载安装；
  自动配对、自动挂载开发者镜像、自动建隧道
"""
import asyncio
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

APP_NAME = "定位助手"
VERSION = "2.3.4"
ITUNES_URL = "https://www.apple.com/itunes/download/win64"


# ---------------- 苹果驱动检测与自动安装 ----------------

_driver_cache = (0.0, False)


def driver_ready():
    """苹果移动设备驱动是否就绪：usbmux 端口 27015 能连上即就绪。结果缓存 5 秒，
    免得界面每 2 秒轮询时反复等 socket 超时。"""
    global _driver_cache
    now = time.monotonic()
    if now - _driver_cache[0] < 5:
        return _driver_cache[1]
    try:
        with socket.create_connection(("127.0.0.1", 27015), timeout=1):
            ok = True
    except OSError:
        ok = False
    _driver_cache = (now, ok)
    return ok


def install_driver(progress):
    """从苹果官网下载 iTunes 安装包并安装（只为装驱动）。"""
    progress("正在从苹果官网下载驱动安装包…")
    dest = os.path.join(os.environ.get("TEMP", "."), "iTunes64Setup.exe")
    req = urllib.request.Request(ITUNES_URL, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=60) as r, open(dest, "wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        done = 0
        last_pct = -1
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
            done += len(chunk)
            if total:
                pct = done * 100 // total
                if pct != last_pct:
                    last_pct = pct
                    progress(f"正在下载苹果驱动… {pct}%")
    progress("下载完成，正在安装驱动（可能弹出系统确认，点「是」）…")
    # 静默安装；失败则打开安装向导让用户点下一步
    rc = subprocess.run([dest, "/quiet", "/norestart"],
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).returncode
    if rc != 0:
        progress("静默安装没成功，已打开安装向导，请点下一步装完。")
        subprocess.Popen([dest])
    for _ in range(60):
        if driver_ready():
            progress("苹果驱动已就绪，插上 iPhone 就能用了。")
            return True
        time.sleep(2)
    progress("驱动还没就绪，装完后重新打开本软件试试。")
    return False


# ---------------- iPhone 连接与定位保持 ----------------

class Phone:
    """一条常驻连接：隧道 + DVT 定位服务。set 后每 10 秒重推保持固定，
    只有 clear()（用户点恢复）才清除。"""

    def __init__(self, status):
        self.status = status          # 回调：把状态文字推给界面
        self.loop = None
        self.thread = None
        self.loc_sim = None
        self.tunnel = None
        self.point = None             # (lat, lng) 当前固定点
        self.device_name = ""
        self.connected = False
        self._hold_task = None
        self._broken = False

    def start(self):
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self._supervise())

    async def _supervise(self):
        while True:
            try:
                await self._connect_and_serve()
            except Exception as e:
                self.connected = False
                self.loc_sim = None
                msg = str(e).lower()
                if "pair" in msg or "trust" in msg or "denied" in msg:
                    hint = "配对没成功：解锁手机，弹出「信任此电脑」时点信任"
                elif isinstance(e, asyncio.TimeoutError):
                    hint = "连接超时：换根数据线或换个 USB 口再试"
                elif "developer" in msg:
                    hint = "开发者模式没开：设置 → 隐私与安全性 → 开发者模式"
                else:
                    hint = str(e)
                self.status(f"连接断开：{hint}，正在重试…")
            await asyncio.sleep(3)

    async def _connect_and_serve(self):
        from pymobiledevice3 import usbmux
        from pymobiledevice3.lockdown import create_using_usbmux
        from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel
        from pymobiledevice3.services.mobile_image_mounter import auto_mount
        from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
        from pymobiledevice3.services.dvt.instruments.location_simulation import (
            LocationSimulation)

        if not driver_ready():
            self.status("没检测到苹果驱动，点上方按钮自动安装。")
            await asyncio.sleep(5)
            return
        devices = await asyncio.wait_for(usbmux.list_devices(), timeout=15)
        usb = [d for d in devices if getattr(d, "connection_type", "USB") == "USB"]
        if not usb:
            self.status("请用数据线连接 iPhone，解锁屏幕，弹出信任时点「信任」。")
            await asyncio.sleep(3)
            return
        serial = usb[0].serial
        self._broken = False
        self.status("已发现 iPhone，正在自动配对…（手机上弹出信任请点「信任」）")
        lockdown = await asyncio.wait_for(create_using_usbmux(serial=serial, autopair=True), timeout=60)
        try:
            info = lockdown.all_values or {}
            self.device_name = info.get("DeviceName") or "iPhone"
            ios = info.get("ProductVersion") or ""
            dev_mode = await lockdown.get_developer_mode_status()
            if not dev_mode:
                self.status("需要打开开发者模式：设置 → 隐私与安全性 → 开发者模式 → 打开并重启手机。")
                try:
                    from pymobiledevice3.services.amfi import AmfiService
                    await AmfiService(lockdown).reveal_developer_mode_option_in_ui()
                except Exception:
                    pass
                await asyncio.sleep(5)
                return
        finally:
            # 建隧道前必须关掉 lockdown 连接，否则隧道会一直卡住
            # （快乐跑步就是先关再建隧道，所以它能连、这边卡）
            try:
                await lockdown.close()
            except Exception:
                pass
        try:
            major_minor = tuple(int(x) for x in ios.split(".")[:2])
        except Exception:
            major_minor = (99, 0)
        if major_minor < (17, 4):
            self.status(f"这台 iPhone 是 iOS {ios}，改定位需要 iOS 17.4 或更新版本，请先升级系统。")
            await asyncio.sleep(10)
            return
        self.status(f"正在连接 {self.device_name}（iOS {ios}），建立隧道中…")
        self.tunnel = UserspaceRsdTunnel(serial=serial,
                                         remotepairing_fallback=False)
        try:
            rsd = await asyncio.wait_for(self.tunnel.aopen(), timeout=45)
        except Exception:
            try:
                await self.tunnel.aclose()
            except Exception:
                pass
            raise
        try:
            self.status("正在准备定位服务（首次会自动下载开发者镜像）…")
            try:
                await asyncio.wait_for(auto_mount(rsd), timeout=300)
            except Exception as e:
                # 镜像已挂载不是错误（快乐跑步挂过就会这样），直接继续
                if "already mounted" not in str(e).lower():
                    raise
            async with DvtProvider(rsd) as dvt:
                async with LocationSimulation(dvt) as loc_sim:
                    self.loc_sim = loc_sim
                    self.connected = True
                    if self.point:
                        await loc_sim.set(*self.point)
                        self._restart_hold()
                        self.status(f"已连接 {self.device_name}，定位保持在固定点。")
                    else:
                        self.status(f"已连接 {self.device_name}，在地图上选点后点「修改定位」。")
                    # 常驻看门狗：拔线或保持推送失败都要察觉，触发自动重连
                    # （固定点保留在 self.point，重连后自动重新定位过去）
                    misses = 0
                    while True:
                        await asyncio.sleep(5)
                        if self._broken:
                            raise ConnectionError("定位服务已断开")
                        try:
                            devs = await asyncio.wait_for(
                                usbmux.list_devices(), timeout=10)
                            present = any(
                                getattr(d, "serial", None) == serial
                                for d in devs)
                        except Exception:
                            present = False
                        misses = 0 if present else misses + 1
                        if misses >= 2:
                            raise ConnectionError("iPhone 已断开连接")
        finally:
            self.connected = False
            self.loc_sim = None
            try:
                await self.tunnel.aclose()
            except Exception:
                pass

    # ---- 界面调用（线程安全）----
    def set_point(self, lat, lng):
        self.point = (float(lat), float(lng))
        if self.loop and self.loc_sim:
            fut = asyncio.run_coroutine_threadsafe(
                self.loc_sim.set(*self.point), self.loop)
            try:
                fut.result(timeout=15)
            except Exception:
                self._restart_hold()
                return {"ok": False,
                        "error": "这次没推成功，已记下这个点，连接恢复后会自动定位过去。"}
            self._restart_hold()
            return {"ok": True}
        return {"ok": False, "error": "手机还没连接好，连上后会自动定位到这个点。"}

    def _restart_hold(self):
        async def hold():
            while self.point and self.loc_sim:
                await asyncio.sleep(10)
                if not self.point:
                    break
                try:
                    await self.loc_sim.set(*self.point)
                except Exception:
                    self.connected = False
                    self._broken = True
                    self.status("连接断开了，正在自动重连，固定点不会丢…")
                    break
        if self._hold_task:
            self._hold_task.cancel()
        self._hold_task = asyncio.run_coroutine_threadsafe(hold(), self.loop)

    def clear(self):
        self.point = None
        if self._hold_task:
            self._hold_task.cancel()
            self._hold_task = None
        if self.loop and self.loc_sim:
            fut = asyncio.run_coroutine_threadsafe(self.loc_sim.clear(), self.loop)
            try:
                fut.result(timeout=15)
            except Exception:
                return {"ok": False,
                        "error": "恢复指令没送到，已取消固定点，重连后不会再定位过去。"}
            return {"ok": True}
        return {"ok": False,
                "error": "手机还没连接好，已取消固定点，重连后不会再定位过去。"}


# ---------------- 界面 ----------------

HTML = r"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="UTF-8">
<title>定位助手</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<style>
*{box-sizing:border-box}html,body{height:100%}
body{margin:0;display:flex;flex-direction:column;overflow:hidden;
font-family:"Microsoft YaHei",sans-serif;background:#0b120e;color:#e8f5ec}
#top{padding:12px 16px;display:flex;gap:10px;align-items:center;background:#101a14;border-bottom:1px solid #1e3327}
#top h1{font-size:20px;margin:0;flex:1}#top h1 span{color:#00ff41}
button{padding:11px 18px;border:0;border-radius:10px;font-weight:700;font-size:15px;cursor:pointer;background:#22382a;color:#e8f5ec}
button.primary{background:#00ff41;color:#04140a}button.danger{background:#ff5252;color:#fff}
button:disabled{opacity:.45;cursor:not-allowed}
#steps{display:flex;gap:8px;padding:12px 16px;background:#0e1711}
.step{flex:1;text-align:center;padding:9px;border-radius:10px;background:#101a14;color:#8aa896;font-size:14px}
.step.on{background:#00ff41;color:#04140a;font-weight:700}
.step.done{background:#22382a;color:#e8f5ec}
#panel{flex:1;display:flex;flex-direction:column;min-height:0}
.center{flex:1;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:16px;padding:24px;text-align:center}
.center .big{font-size:22px;font-weight:700}
.center p{color:#a9c4b2;line-height:1.7;margin:0;max-width:560px}
#q{width:min(560px,92vw);padding:14px 16px;border-radius:12px;border:1px solid #1e3327;
background:#101a14;color:#e8f5ec;font-size:17px;text-align:center}
#results{width:min(560px,92vw);background:#101a14;border:1px solid #1e3327;border-radius:12px;overflow:hidden;display:none;text-align:left}
#results div{padding:11px 14px;cursor:pointer;border-bottom:1px solid #16241b;font-size:14px}
#results div:hover{background:#16241b}
#mapWrap{flex:1;display:none;flex-direction:column;min-height:0}
#map{flex:1;min-height:0;background:#0b120e}
#bar{padding:12px 16px;display:flex;gap:10px;align-items:center;flex-wrap:wrap;background:#101a14;border-top:1px solid #1e3327}
#point{color:#a9c4b2;font-size:14px;flex:1;min-width:220px}
#status{padding:9px 16px;color:#a9c4b2;background:#0e1711;font-size:14px;border-top:1px solid #16241b}
#driverBtn{display:none;background:#ffd166;color:#241a00}
.spin{width:34px;height:34px;border:4px solid #22382a;border-top-color:#00ff41;border-radius:50%;animation:r 1s linear infinite}
@keyframes r{to{transform:rotate(360deg)}}
body.light{background:#f2f6f3;color:#12241a}
body.light #top,body.light #bar{background:#ffffff;border-color:#d5e2d9}
body.light #steps,body.light #status{background:#e7efe9;color:#3c5a47}
body.light .step{background:#ffffff;color:#5b7a67}
body.light .step.done{background:#d9ecdf;color:#12241a}
body.light .center p{color:#3c5a47}
body.light #q,body.light #results{background:#ffffff;border-color:#d5e2d9;color:#12241a}
body.light #results div{border-color:#e2ece4}
body.light #results div:hover{background:#eef5f0}
body.light #point{color:#3c5a47}
body.light button{background:#e2ece4;color:#12241a}
body.light button.primary{background:#00c853;color:#fff}
#toast{position:fixed;left:50%;top:70px;transform:translateX(-50%);z-index:2000;
background:#101a14;color:#e8f5ec;border:1px solid #00ff41;border-radius:12px;
padding:14px 22px;font-size:16px;display:none;box-shadow:0 8px 30px rgba(0,0,0,.45)}
</style></head><body>
<div id="toast"></div>
<div id="top"><h1>定位<span>助手</span></h1>
<button id="driverBtn">自动安装苹果驱动</button>
<button id="themeBtn">白天模式</button><button id="updateBtn">检查更新</button></div>
<div id="steps">
<div class="step on" id="s1">1 连接手机</div>
<div class="step" id="s2">2 输入地址 / 邮编</div>
<div class="step" id="s3">3 地图选点定位</div></div>
<div id="panel">
 <div class="center" id="connectPane">
  <div class="big">使用指南</div>
  <p style="text-align:left">
  1. 用数据线把 iPhone 连到电脑，解锁屏幕，弹出「信任此电脑」时点信任。<br>
  2. 手机需打开开发者模式：设置 → 隐私与安全性 → 开发者模式（没开过的话连接时会提示）。<br>
  3. 点下面「连接手机」，等提示已连接。<br>
  4. 输入地址或邮编搜索，地图打开后点选具体位置。<br>
  5. 点「修改定位」后位置固定；不点「恢复真实定位」，位置不会变。<br>
  6. 定位期间保持数据线连接，不要关软件。</p>
  <button id="connectBtn" class="primary" style="font-size:18px;padding:14px 34px">连接手机</button>
  <div id="connectTitle" style="color:#a9c4b2"></div>
 </div>
 <div class="center" id="searchPane" style="display:none">
  <div class="big">输入地址或邮编</div>
  <p>全球都能搜。搜到后地图会直接打开到那个位置，再点选具体位置。</p>
  <input id="q" placeholder="例如：SW1A 1AA / 东京塔 / 10001">
  <button id="searchBtn" class="primary">搜索</button>
  <div id="results"></div>
  <button id="skipBtn">不搜了，直接打开地图自己找</button>
 </div>
 <div id="mapWrap">
  <div id="map"></div>
  <div id="bar">
   <div id="point">在地图上点一个位置。</div>
   <button id="backBtn">重新搜索</button>
   <button id="setBtn" class="primary" disabled>修改定位</button>
   <button id="clearBtn" class="danger">恢复真实定位</button>
  </div>
 </div>
</div>
<div id="status">正在启动…</div>
<script>
let map=null,marker=null,sel=null,connected=false,hasConnected=false,currentPane='connect',lastStatus='';
function setStatus(t){document.getElementById('status').textContent=t;}
let toastTimer=null;
function toast(t){const el=document.getElementById('toast');el.textContent=t;
 el.style.display='block';clearTimeout(toastTimer);
 toastTimer=setTimeout(()=>el.style.display='none',4000);}
function applyTheme(light){
 document.body.classList.toggle('light',light);
 document.getElementById('themeBtn').textContent=light?'黑夜模式':'白天模式';
 try{localStorage.setItem('theme',light?'light':'dark');}catch(e){}}
document.getElementById('themeBtn').onclick=()=>
 applyTheme(!document.body.classList.contains('light'));
try{if(localStorage.getItem('theme')==='light')applyTheme(true);}catch(e){}
function showDriverBtn(show){document.getElementById('driverBtn').style.display=show?'':'none';}
function setStep(n){[1,2,3].forEach(i=>{
 const el=document.getElementById('s'+i);
 el.className='step'+(i===n?' on':(i<n?' done':''));});}
function showPane(name){
 currentPane=name;
 document.getElementById('connectPane').style.display=name==='connect'?'flex':'none';
 document.getElementById('searchPane').style.display=name==='search'?'flex':'none';
 document.getElementById('mapWrap').style.display=name==='map'?'flex':'none';
 setStep(name==='connect'?1:(name==='search'?2:3));
}
function ensureMap(){
 if(map)return true;
 if(typeof L==='undefined'){
  document.getElementById('point').textContent='地图组件没加载出来，检查网络后点「重新搜索」再试一次。';
  return false;}
 map=L.map('map',{zoomControl:true}).setView([30.5,114.3],5);
 L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}',
  {maxZoom:19,keepBuffer:1,updateWhenIdle:true,attribution:'Esri World Imagery'}).addTo(map);
 L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/Reference/World_Boundaries_and_Places/MapServer/tile/{z}/{y}/{x}',
  {maxZoom:19,keepBuffer:1,updateWhenIdle:true}).addTo(map);
 map.on('click',e=>pick(e.latlng.lat,e.latlng.lng));
 return true;
}
function openMap(lat,lng,label,zoom){
 showPane('map');if(!ensureMap())return;
 setTimeout(()=>{map.invalidateSize();
  if(lat!==undefined){map.setView([lat,lng],zoom||17);pick(lat,lng,label);}
 },60);
}
function pick(lat,lng,label){
 sel={lat,lng};
 if(marker)marker.setLatLng([lat,lng]);else marker=L.marker([lat,lng]).addTo(map);
 document.getElementById('point').textContent=(label?label+'　':'')+lat.toFixed(6)+', '+lng.toFixed(6);
 document.getElementById('setBtn').disabled=false;
}
async function search(){
 const q=document.getElementById('q').value.trim();if(!q)return;
 const box=document.getElementById('results');box.style.display='block';
 box.innerHTML='<div>搜索中…</div>';
 try{
  const ctl=new AbortController();setTimeout(()=>ctl.abort(),15000);
  const r=await fetch('https://nominatim.openstreetmap.org/search?format=jsonv2&limit=8&accept-language=zh&q='+encodeURIComponent(q),{signal:ctl.signal});
  const data=await r.json();
  if(!data.length){box.innerHTML='<div>没找到，换个写法试试（地址写全一点，或只填邮编）。</div>';return;}
  box.innerHTML='';
  data.forEach(d=>{
   const div=document.createElement('div');div.textContent=d.display_name;
   div.onclick=()=>openMap(+d.lat,+d.lon,d.display_name.split(',')[0],17);
   box.appendChild(div);});
 }catch(e){box.innerHTML='<div>搜索失败，检查网络后重试。</div>';}
}
document.getElementById('connectBtn').onclick=async()=>{
 document.getElementById('connectBtn').disabled=true;
 document.getElementById('connectBtn').textContent='正在连接…';
 await window.pywebview.api.start_connect();
};
document.getElementById('searchBtn').onclick=search;
document.getElementById('q').addEventListener('keydown',e=>{if(e.key==='Enter')search();});
document.getElementById('skipBtn').onclick=()=>openMap();
document.getElementById('backBtn').onclick=()=>showPane('search');
document.getElementById('setBtn').onclick=async()=>{
 if(!sel)return;
 const r=await window.pywebview.api.set_point(sel.lat,sel.lng);
 setStatus(r.ok?'定位已修改并固定。不点「恢复真实定位」，位置不会变。':r.error);
};
document.getElementById('clearBtn').onclick=async()=>{
 const r=await window.pywebview.api.clear_point();
 setStatus(r.ok?'已恢复真实定位。':r.error);
};
document.getElementById('updateBtn').onclick=async()=>{
 document.getElementById('updateBtn').disabled=true;
 toast('正在检查更新…');
 const r=await window.pywebview.api.check_update();
 setStatus(r.msg);toast(r.msg);
 document.getElementById('updateBtn').disabled=false;
};
document.getElementById('driverBtn').onclick=async()=>{
 document.getElementById('driverBtn').disabled=true;
 await window.pywebview.api.install_driver();
};
async function poll(){
 try{
  const r=await window.pywebview.api.ready();
  if(r.status!==lastStatus){lastStatus=r.status;setStatus(r.status);
   document.getElementById('connectTitle').textContent=r.status;
   if(/已经是最新版|正在自动安装|检查更新失败|下载不完整/.test(r.status))toast(r.status);}
  showDriverBtn(r.need_driver);
  if(r.need_driver)document.getElementById('driverBtn').disabled=false;
  if(r.connected&&!connected){connected=true;
   if(!hasConnected){hasConnected=true;showPane('search');
    document.getElementById('q').focus();}}
  if(!r.connected){connected=false;
   if(currentPane==='connect'){
    const b=document.getElementById('connectBtn');
    b.disabled=false;b.textContent=hasConnected?'重新连接':'连接手机';}}
 }catch(e){}
}
window.addEventListener('pywebviewready',poll);
setInterval(poll,2000);
</script></body></html>"""


class Api:
    def __init__(self):
        self.window = None
        self.last_status = "先看使用指南，准备好后点「连接手机」。"
        self._started = False
        self._updating = False
        self._installing = False
        self.phone = Phone(self._status)

    def start_connect(self):
        if not self._started or not (self.phone.thread
                                     and self.phone.thread.is_alive()):
            self._started = True
            self._status("正在检查连接…")
            self.phone.start()
        return {"ok": True}

    def ready(self):
        return {"status": self.last_status,
                "need_driver": not driver_ready(),
                "connected": self.phone.connected}

    def _status(self, text):
        # 只记状态，由界面轮询来取。绝不在后台线程直接操作窗口，
        # 那正是之前界面卡死的根源。
        self.last_status = text

    def set_point(self, lat, lng):
        try:
            return self.phone.set_point(lat, lng)
        except Exception as e:
            return {"ok": False, "error": f"修改失败：{e}"}

    def clear_point(self):
        try:
            return self.phone.clear()
        except Exception as e:
            return {"ok": False, "error": f"恢复失败：{e}"}

    def check_update(self):
        if self._updating:
            return {"ok": True, "msg": "正在检查更新…"}
        if self.phone.point:
            return {"ok": False, "msg": "定位固定中，先点「恢复真实定位」再检查更新。"}
        self._updating = True
        threading.Thread(target=self._check_update_work, daemon=True).start()
        return {"ok": True, "msg": "正在检查更新…"}

    def _check_update_work(self):
        self._status("正在检查更新…")
        try:
            class NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, *a, **k):
                    return None
            opener = urllib.request.build_opener(NoRedirect)
            req = urllib.request.Request(
                "https://github.com/xi-lu-zou/ios-loc/releases/latest",
                headers={"User-Agent": "loc-assistant"})
            try:
                opener.open(req, timeout=20)
                latest = ""
            except urllib.error.HTTPError as e:
                loc = e.headers.get("Location", "")
                latest = loc.rstrip("/").split("/")[-1].lstrip("v")
            def vt(v):
                return tuple(int(x) for x in v.split(".") if x.isdigit())
            if not latest or vt(latest) <= vt(VERSION):
                self._status(f"已经是最新版（{VERSION}）。")
                return
            self._status(f"发现新版 {latest}，正在下载…")
            dest = os.path.join(os.environ.get("TEMP", "."),
                                f"loc-assistant-{latest}-Setup.exe")
            req = urllib.request.Request(
                "https://github.com/xi-lu-zou/ios-loc/releases/latest/download/-Setup.exe",
                headers={"User-Agent": "loc-assistant"})
            with urllib.request.urlopen(req, timeout=60) as r, open(dest, "wb") as f:
                total = int(r.headers.get("Content-Length") or 0)
                done = 0
                last_pct = -1
                while True:
                    chunk = r.read(1 << 20)
                    if not chunk:
                        break
                    f.write(chunk)
                    done += len(chunk)
                    if total:
                        pct = done * 100 // total
                        if pct != last_pct:
                            last_pct = pct
                            self._status(f"正在下载新版 {latest}… {pct}%")
            # 完整性：大小对得上且是 Windows 程序（MZ 头）才打开安装向导
            with open(dest, "rb") as f:
                head = f.read(2)
            if (total and done != total) or head != b"MZ":
                try:
                    os.remove(dest)
                except OSError:
                    pass
                self._status("新版下载不完整，已删掉残缺文件，再点一次检查更新重试。")
                return
            # 全自动安装：静默装，不弹向导不用点下一步。先把状态给界面
            # 留几秒显示，再退出本程序让安装包能替换文件；装完安装包
            # 会自动重新打开新版（installer.iss 的 postinstall 不跳过静默）。
            self._status(f"新版 {latest} 已下载，正在自动安装，软件会自动关闭并重新打开…")
            subprocess.Popen([dest, "/VERYSILENT", "/SUPPRESSMSGBOXES",
                              "/NORESTART", "/CLOSEAPPLICATIONS"])
            time.sleep(3)
            os._exit(0)
        except Exception as e:
            self._status(f"检查更新失败：{e}")
        finally:
            self._updating = False

    def install_driver(self):
        if self._installing:
            return {"ok": True}
        self._installing = True

        def work():
            try:
                install_driver(self._status)
            except Exception as e:
                self._status(f"驱动安装失败：{e}")
            finally:
                self._installing = False

        threading.Thread(target=work, daemon=True).start()
        return {"ok": True}


def main():
    import webview
    api = Api()
    window = webview.create_window(f"{APP_NAME} {VERSION}", html=HTML,
                                   js_api=api, width=1180, height=820,
                                   min_size=(900, 640))
    api.window = window

    def boot():
        time.sleep(1)
        if not driver_ready():
            api._status("没检测到苹果驱动，先点上方「自动安装苹果驱动」，装好后再连接手机。")

    threading.Thread(target=boot, daemon=True).start()
    webview.start()


if __name__ == "__main__":
    main()
