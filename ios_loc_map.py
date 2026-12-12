# -*- coding: utf-8 -*-
"""iPhone 改定位 · 地图模式（ios_loc.py 的 `map` 子命令）。

在地图上搜准确地址，确认后就改定位；点了“恢复真实定位”才恢复。

用法（见 ios_loc.py）：
  ios_loc.py map          打开地图窗口
  ios-loc-map.bat         双击直接打开地图（Windows）

地图：OSM 街道图 + Esri 卫星图切换（默认卫星图），本地瓦片缓存，
断网时灰色占位 + 提示。搜地址走 Nominatim（OpenStreetMap 免费地理
编码，无 key，遵守 1 次/秒，8 秒超时，搜不到明确提示）。

定位流程和命令行 `set` 一样（检查手机、开发者模式、自动挂载镜像、
调 pymobiledevice3 设定位、保持到用户停止），只不过跑在后台线程里，
界面不卡；恢复走原有的 cmd_clear。
"""

import base64
import json
import math
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from io import BytesIO
from pathlib import Path
from tkinter import messagebox
from urllib.error import URLError
from urllib.parse import quote_plus
from urllib.request import Request, urlopen

from ios_loc import (
    APP_VERSION,
    INSTALL_CMD,
    PMD3,
    cmd_clear,
    device_connected,
    developer_mode_on,
    run_capture,
    tool_installed,
)

try:
    # Esri 卫星图是 JPEG，tkinter 自带的 PhotoImage 解不了 JPEG（只认
    # PNG/GIF），必须用 Pillow 转一次。
    from PIL import Image, ImageTk
    _PIL_AVAILABLE = True
except ImportError:
    Image = ImageTk = None
    _PIL_AVAILABLE = False

# -- 地理编码（Nominatim，免费、无 key）------------------------------------
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
NOMINATIM_USER_AGENT = "ios-loc-map/1.0"
NOMINATIM_TIMEOUT_S = 8
NOMINATIM_MIN_INTERVAL_S = 1.1
NOMINATIM_LIMIT = 5

# -- 地图瓦片 ----------------------------------------------------------------
TILE_PROVIDERS = {
    # Esri World Imagery：免费、无需 key，缩放可到 19 级，真实俯拍。
    # 注意 ArcGIS 的模板顺序是 tile/{z}/{y}/{x}（y 在 x 前面）。
    "satellite": {
        "label": "卫星图",
        "url": "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
    },
    "street": {
        "label": "街道图",
        "url": "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
    },
}
DEFAULT_BASEMAP = "satellite"
TILE_SIZE = 256
MIN_ZOOM, MAX_ZOOM, DEFAULT_ZOOM = 13, 19, 15
TILE_TIMEOUT_S = 8
TILE_USER_AGENT = "ios-loc-map/1.0"
TILE_CACHE_MAX_BYTES = 200 * 1024 * 1024
TILE_CACHE_TARGET_BYTES = 150 * 1024 * 1024

# 默认地图中心：北京（用户第一次打开时看到的位置，可搜地址或拖动换地方）。
DEFAULT_CENTER = (39.9042, 116.4074)


def tile_cache_dir():
    """瓦片本地缓存目录（和快乐跑步一样放用户数据目录，长期有效）。"""
    base = os.environ.get("LOCALAPPDATA")
    root = Path(base) if base else Path.home() / ".local" / "share"
    return root / "ios-loc-map" / "tiles"


def prune_tile_cache(cache_dir=None, max_bytes=TILE_CACHE_MAX_BYTES,
                     target_bytes=TILE_CACHE_TARGET_BYTES):
    """瓦片缓存超过上限时删最旧的文件，直到回到目标大小。"""
    root = Path(cache_dir) if cache_dir else tile_cache_dir()
    try:
        files = [(path, path.stat()) for path in root.rglob("*") if path.is_file()]
    except OSError:
        return 0
    total = sum(stat.st_size for _, stat in files)
    if total <= max_bytes:
        return 0
    files.sort(key=lambda item: item[1].st_mtime)
    removed = 0
    for path, stat in files:
        if total <= target_bytes:
            break
        try:
            path.unlink()
            total -= stat.st_size
            removed += 1
        except OSError:
            continue
    return removed


def validate_lat_lon(lat, lon):
    """校验经纬度：合法返回 (lat, lon)，否则返回 None。"""
    try:
        lat = float(lat)
        lon = float(lon)
    except (TypeError, ValueError):
        return None
    if -90 <= lat <= 90 and -180 <= lon <= 180:
        return (lat, lon)
    return None


def parse_search_response(data):
    """解析 Nominatim 返回的 JSON：返回 [{"label", "lat", "lon"}]。

    缺字段、坐标非法的数据跳过；整段 JSON 坏掉时抛异常（调用方报提示）。
    """
    items = json.loads(data.decode("utf-8"))
    results = []
    for item in items:
        try:
            lat = float(item["lat"])
            lon = float(item["lon"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            continue
        results.append({
            "label": str(item.get("display_name", "")),
            "lat": lat,
            "lon": lon,
        })
    return results


def search_nominatim(query, limit=NOMINATIM_LIMIT, opener=None):
    """同步搜一次地址。返回 (results, error)：error 为 None 表示成功
    （results 可能为空，即没搜到）；出错时 results 为 []、error 是提示文字。

    opener 可注入（单测用假的 opener，不真发请求）。
    """
    text = (query or "").strip()
    if not text:
        return [], "请输入要搜的地址。"
    url = (f"{NOMINATIM_URL}?format=json&addressdetails=1"
           f"&limit={int(limit)}&q={quote_plus(text)}")
    request = Request(url, headers={"User-Agent": NOMINATIM_USER_AGENT,
                                    "Accept": "application/json"})
    open_url = opener or urlopen
    try:
        with open_url(request, timeout=NOMINATIM_TIMEOUT_S) as response:
            data = response.read()
    except Exception as error:  # noqa: BLE001 - 网络异常种类多，统一报提示
        return [], f"搜索失败：{error}。请检查网络后重试，或直接在地图上点。"
    try:
        results = parse_search_response(data)
    except Exception:  # noqa: BLE001 - 返回内容坏掉也只报提示，不崩溃
        return [], "搜索返回的内容解析失败，请换个写法再试，或直接在地图上点。"
    return results, None


def project(lat, lng, zoom):
    """经纬度 → 指定缩放级别的世界像素坐标（Web Mercator，OSM 标准算法）。"""
    n = 2.0 ** zoom
    x = (lng + 180.0) / 360.0 * n * TILE_SIZE
    lat_r = math.radians(lat)
    y = (1.0 - math.log(math.tan(lat_r) + 1.0 / math.cos(lat_r)) / math.pi) / 2.0 * n * TILE_SIZE
    return x, y


def unproject(x, y, zoom):
    """世界像素坐标 → 经纬度。"""
    n = 2.0 ** zoom
    lng = x / (n * TILE_SIZE) * 360.0 - 180.0
    lat_r = math.atan(math.sinh(math.pi * (1.0 - 2.0 * y / (n * TILE_SIZE))))
    return math.degrees(lat_r), lng


def _decode_tile_image(data):
    """瓦片 bytes → tk.PhotoImage。

    有 Pillow 就用它解（JPEG/PNG 都行）；没装 Pillow 时 PNG 瓦片（街道图）
    仍走原生 PhotoImage，JPEG 瓦片（卫星图）显示灰底占位、不崩溃。
    """
    if _PIL_AVAILABLE:
        try:
            with Image.open(BytesIO(data)) as image:
                return ImageTk.PhotoImage(image.convert("RGB"))
        except Exception:
            return None
    try:
        return tk.PhotoImage(data=base64.b64encode(data).decode("ascii"))
    except tk.TclError:
        return None


class TileProvider:
    """瓦片：先读本地缓存，没有再联网拉，拉不到就返回 None（不崩溃）。

    底图类型（satellite / street）决定 URL 模板和缓存子目录，两种底图的
    瓦片分开存，不会互相覆盖。
    """

    def __init__(self, basemap=DEFAULT_BASEMAP, cache_dir=None):
        if basemap not in TILE_PROVIDERS:
            raise ValueError(f"未知底图类型：{basemap}")
        self.basemap = basemap
        self.url_template = TILE_PROVIDERS[basemap]["url"]
        self.cache_dir = Path(cache_dir) if cache_dir else tile_cache_dir()
        self._fetching = set()
        self._failed = set()
        self._lock = threading.Lock()

    def _path(self, z, x, y):
        return self.cache_dir / self.basemap / str(z) / str(x) / f"{y}.png"

    def get_cached(self, z, x, y):
        """读缓存，命中返回 bytes，否则返回 None。"""
        try:
            return self._path(z, x, y).read_bytes()
        except OSError:
            return None

    def fetch_async(self, z, x, y, on_done):
        """后台线程拉一张瓦片；完成后在调用方给的 on_done 里回调（由调用方切回 UI 线程）。"""
        key = (z, x, y)
        with self._lock:
            if key in self._fetching or key in self._failed:
                return
            self._fetching.add(key)

        def _work():
            data = None
            try:
                request = Request(self.url_template.format(z=z, x=x, y=y),
                                  headers={"User-Agent": TILE_USER_AGENT})
                with urlopen(request, timeout=TILE_TIMEOUT_S) as response:
                    data = response.read()
                if data:
                    path = self._path(z, x, y)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(data)
            except (URLError, OSError, ValueError):
                with self._lock:
                    self._failed.add(key)
            finally:
                with self._lock:
                    self._fetching.discard(key)
            on_done(z, x, y, data)

        threading.Thread(target=_work, daemon=True).start()


class LocationController:
    """定位设置/恢复的后台控制器（线程里跑）。

    状态：idle | starting | active | stopping。
    定位生效期间 `simulate-location set` 子进程一直在跑（和命令行版一样，
    进程在、定位就在）；点了“恢复”才停掉进程、调 cmd_clear 恢复真实定位。

    跨线程注意：tkinter 的 after 从后台线程调会失败，所以控制器只把
    (state, message) 推进队列，主界面用 after 轮询 drain_events() 再更新
    界面——不要从线程里直接碰任何 tkinter 对象。
    """

    def __init__(self, on_state):
        self.on_state = on_state  # (state, message)，只在主线程里调
        self._events = queue.Queue()
        self.state = "idle"
        self.proc = None
        self.lat = None
        self.lon = None
        self._lock = threading.Lock()
        self._stop_requested = False

    def _emit(self, state, message):
        self._events.put((state, message))

    def drain_events(self):
        """主线程轮询：把队列里的状态变化交给 on_state（界面更新）。"""
        while True:
            try:
                state, message = self._events.get_nowait()
            except queue.Empty:
                return
            self.on_state(state, message)

    def start(self, lat, lon):
        """开始设定位（后台线程）。已在启动/生效中时返回 False。"""
        with self._lock:
            if self.state in ("starting", "active"):
                return False
            self.state = "starting"
            self._stop_requested = False
        threading.Thread(target=self._start_worker, args=(lat, lon), daemon=True).start()
        return True

    def _start_worker(self, lat, lon):
        self._emit("starting", "正在检查手机…")
        if not device_connected():
            with self._lock:
                self.state = "idle"
            self._emit("failed", "没有认到手机：请检查数据线、信任此电脑；"
                                 "Windows 还需要先装“Apple 设备”（微软商店）或 iTunes。")
            return
        if not developer_mode_on():
            with self._lock:
                self.state = "idle"
            self._emit("failed", "手机的“开发者模式”还没打开：先运行 ios_loc.py setup。")
            return
        # 手机重启后镜像需要重新挂载；已挂载时这一步很快结束。
        run_capture(["mounter", "auto-mount"], timeout=600)
        with self._lock:
            if self._stop_requested:
                self.state = "idle"
                return
        self._emit("starting", f"正在把定位设为（{lat:.5f}, {lon:.5f}）…")
        try:
            proc = subprocess.Popen(
                PMD3 + ["developer", "dvt", "simulate-location", "set",
                        "--", str(lat), str(lon)])
        except Exception as error:  # noqa: BLE001 - 启动失败要报出来
            with self._lock:
                self.state = "idle"
            self._emit("failed", f"启动定位命令失败：{error}")
            return
        with self._lock:
            if self._stop_requested:
                # 刚启动用户就点了恢复：立刻停掉，不留悬空进程。
                self.proc = proc
            else:
                self.proc = proc
                self.lat, self.lon = lat, lon
                self.state = "active"
        if self._stop_requested:
            self._stop_worker(restore=True)
            return
        self._emit("active", f"定位生效中（{lat:.5f}, {lon:.5f}），窗口开着就一直有效。")

    def request_stop(self, restore=True):
        """停掉定位（后台线程）：停 set 进程；restore=True 时随后恢复真实定位。"""
        with self._lock:
            if self.state == "idle":
                # 空闲时也允许点恢复：清掉上次崩溃残留的模拟定位。
                self.state = "stopping"
                self._stop_requested = True
            elif self.state == "stopping":
                return
            else:
                self.state = "stopping"
                self._stop_requested = True
        threading.Thread(target=self._stop_worker, args=(restore,), daemon=True).start()

    def _stop_worker(self, restore=True):
        proc = None
        with self._lock:
            proc = self.proc
            self.proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=15)
                except Exception:  # noqa: BLE001 - 杀不掉也继续走恢复流程
                    pass
            except Exception:  # noqa: BLE001 - 停进程失败也继续走恢复流程
                pass
        # 启动线程可能刚把进程建出来：再看一次，别漏掉。
        with self._lock:
            proc = self.proc
            self.proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=15)
            except Exception:  # noqa: BLE001 - 同上
                pass
        message = "已停止，定位已不在推送。"
        if restore:
            code = cmd_clear()
            if code == 0:
                message = "已恢复真实定位。"
            else:
                message = "恢复真实定位失败：请检查手机连接，再点一次“恢复真实定位”。"
        with self._lock:
            self.state = "idle"
            self.lat = None
            self.lon = None
        self._emit("idle", message)

    def note_proc_exited(self, code):
        """定位进程自己退出了（主界面轮询发现）：不是用户点的恢复，报失败。"""
        with self._lock:
            if self.state != "active":
                return
            self.state = "idle"
            self.proc = None
            self.lat = None
            self.lon = None
        self._emit("failed", f"定位进程意外退出了（退出码 {code}），定位已失效，请重试。")


class MapWindow:
    """地图搜地址、点选微调、确认改定位、恢复真实定位的主窗口。"""

    def __init__(self, root):
        self.root = root
        self.root.title(f"iPhone 改定位 · 地图模式 v{APP_VERSION}")
        self.root.geometry("1000x780")
        self.root.minsize(860, 640)
        self.root.configure(bg="#f2f4f7")
        self.zoom = DEFAULT_ZOOM
        self.cx, self.cy = project(DEFAULT_CENTER[0], DEFAULT_CENTER[1], self.zoom)
        self.basemap = DEFAULT_BASEMAP
        self.tiles = TileProvider(basemap=self.basemap)
        self._images = {}
        self._press = None
        self._tiles_dirty = False
        self._tile_failed_notice = False
        self.marker = None  # (lat, lng) 或 None
        self._search_results = []
        self._search_queue = queue.Queue()
        self._search_lock = threading.Lock()
        self._last_search_at = 0.0
        self.controller = LocationController(self._on_location_state)
        self._closing = False
        self._updating = False
        self._update_queue = queue.Queue()
        prune_tile_cache()

        # -- 搜索行 --------------------------------------------------------
        search_row = tk.Frame(root, bg="#f2f4f7")
        search_row.pack(fill="x", padx=16, pady=(12, 4))
        tk.Label(search_row, text="搜地址：", bg="#f2f4f7", fg="#1a202c",
                 font=("Microsoft YaHei", 10)).pack(side="left")
        self.search_var = tk.StringVar()
        self.search_entry = tk.Entry(search_row, textvariable=self.search_var,
                                     font=("Microsoft YaHei", 10), width=46)
        self.search_entry.pack(side="left", padx=(0, 8))
        self.search_entry.bind("<Return>", lambda _e: self._on_search())
        self.search_button = tk.Button(search_row, text="搜索",
                                       font=("Microsoft YaHei", 10, "bold"),
                                       bg="#2563eb", fg="#ffffff",
                                       command=self._on_search)
        self.search_button.pack(side="left", padx=8)
        self.basemap_button = tk.Button(search_row, text="切换到街道图",
                                        font=("Microsoft YaHei", 10),
                                        command=self._toggle_basemap)
        self.basemap_button.pack(side="left", padx=8)
        tk.Label(search_row, text="搜不到就直接在地图上点。",
                 bg="#f2f4f7", fg="#64748b",
                 font=("Microsoft YaHei", 9)).pack(side="left", padx=(8, 0))

        # -- 搜索结果 ------------------------------------------------------
        self.results_list = tk.Listbox(root, height=4, font=("Microsoft YaHei", 10),
                                       fg="#1a202c")
        self.results_list.pack(fill="x", padx=16, pady=(0, 4))
        self.results_list.bind("<<ListboxSelect>>", self._on_result_selected)

        # -- 手输经纬度 ----------------------------------------------------
        coord_row = tk.Frame(root, bg="#f2f4f7")
        coord_row.pack(fill="x", padx=16, pady=(0, 4))
        tk.Label(coord_row, text="纬度：", bg="#f2f4f7", fg="#1a202c",
                 font=("Microsoft YaHei", 10)).pack(side="left")
        self.lat_var = tk.StringVar()
        tk.Entry(coord_row, textvariable=self.lat_var,
                 font=("Microsoft YaHei", 10), width=12).pack(side="left", padx=(0, 8))
        tk.Label(coord_row, text="经度：", bg="#f2f4f7", fg="#1a202c",
                 font=("Microsoft YaHei", 10)).pack(side="left")
        self.lon_var = tk.StringVar()
        tk.Entry(coord_row, textvariable=self.lon_var,
                 font=("Microsoft YaHei", 10), width=12).pack(side="left", padx=(0, 8))
        tk.Button(coord_row, text="定到这里", font=("Microsoft YaHei", 10),
                  command=self._on_coord_typed).pack(side="left", padx=8)
        self.marker_info = tk.StringVar(value="还没选位置：在地图上点一下，或搜地址。")
        tk.Label(coord_row, textvariable=self.marker_info, bg="#f2f4f7",
                 fg="#64748b", font=("Microsoft YaHei", 10)).pack(side="left", padx=(8, 0))

        # -- 地图 ----------------------------------------------------------
        self.canvas = tk.Canvas(root, bg="#dbe3ea", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True, padx=16)
        self.canvas.bind("<ButtonPress-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.canvas.bind("<MouseWheel>", self._on_wheel)
        self.canvas.bind("<Button-4>", lambda e: self._zoom_at(e.x, e.y, 1))
        self.canvas.bind("<Button-5>", lambda e: self._zoom_at(e.x, e.y, -1))
        self.canvas.bind("<Configure>", lambda _e: self._redraw_all())

        # -- 操作按钮 ------------------------------------------------------
        buttons = tk.Frame(root, bg="#f2f4f7")
        buttons.pack(fill="x", padx=16, pady=12)
        self.confirm_button = tk.Button(buttons, text="确认修改定位",
                                        font=("Microsoft YaHei", 11, "bold"),
                                        bg="#16a34a", fg="#ffffff",
                                        command=self._on_confirm, state="disabled")
        self.confirm_button.pack(side="left", padx=(0, 8))
        self.restore_button = tk.Button(buttons, text="恢复真实定位",
                                        font=("Microsoft YaHei", 11, "bold"),
                                        bg="#d97706", fg="#ffffff",
                                        command=self._on_restore)
        self.restore_button.pack(side="left", padx=8)
        tk.Button(buttons, text="关闭", font=("Microsoft YaHei", 10),
                  command=self.on_close).pack(side="right")
        self.update_button = tk.Button(buttons, text="检查更新",
                                       font=("Microsoft YaHei", 10),
                                       command=self._on_check_update)
        self.update_button.pack(side="right", padx=(0, 8))
        tk.Label(buttons, text="定位只在你点了“恢复真实定位”后才恢复。",
                 bg="#f2f4f7", fg="#64748b",
                 font=("Microsoft YaHei", 9)).pack(side="right", padx=(0, 12))

        # -- 状态栏 --------------------------------------------------------
        self.status_var = tk.StringVar(value="就绪。")
        self.status_label = tk.Label(root, textvariable=self.status_var,
                                     bg="#f2f4f7", fg="#1a202c",
                                     font=("Microsoft YaHei", 10), anchor="w")
        self.status_label.pack(fill="x", padx=16, pady=(0, 12))

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self._redraw_all()
        self._schedule_refresh()
        self._poll_location()
        self._pump_ui_queue()
        self._refresh_status("就绪：搜地址或在地图上点一下选位置。")
        if not _PIL_AVAILABLE:
            messagebox.showwarning(
                "没装 Pillow",
                "没装 Pillow：卫星图（JPEG）看不了，街道图还能用。\n"
                "要看卫星图请先运行：py -m pip install pillow，然后重开本程序。",
                parent=root)

    # -- 状态栏 -------------------------------------------------------------
    def _set_status_color(self, kind):
        colors = {"normal": "#1a202c", "ok": "#15803d",
                  "failed": "#dc2626", "pending": "#b45309"}
        if self.status_label.winfo_exists():
            self.status_label.configure(fg=colors.get(kind, "#1a202c"))

    def _refresh_status(self, message, kind="normal"):
        """状态栏永远带上：当前状态 + 标记坐标 + 搜索结果数。"""
        parts = [message]
        if self.marker is not None:
            parts.append(f"标记：（{self.marker[0]:.5f}, {self.marker[1]:.5f}）")
        else:
            parts.append("标记：未选")
        parts.append(f"搜到 {len(self._search_results)} 条结果")
        self.status_var.set(" | ".join(parts))
        self._set_status_color(kind)

    def _pump_ui_queue(self):
        """每 100 毫秒把后台线程的队列排空（搜索结果、定位状态），在主线程里更新界面。

        tkinter 的 after 从后台线程调会失败，所以线程只往队列里放东西，
        界面更新全在这里做——这是跨线程唯一安全的做法。
        """
        if not self.root.winfo_exists():
            return
        self.controller.drain_events()
        while True:
            try:
                query, results, error = self._search_queue.get_nowait()
            except queue.Empty:
                break
            self._on_search_done(query, results, error)
        while True:
            try:
                event, payload = self._update_queue.get_nowait()
            except queue.Empty:
                break
            self._on_update_event(event, payload)
        self.root.after(100, self._pump_ui_queue)

    # -- 搜索 ---------------------------------------------------------------
    def _on_search(self):
        query = self.search_var.get().strip()
        if not query:
            self._refresh_status("请输入要搜的地址，比如：北京市朝阳区三里屯太古里", "failed")
            return
        self.search_button.configure(state="disabled")
        self._refresh_status(f"正在搜“{query}”…", "pending")
        threading.Thread(target=self._search_worker, args=(query,), daemon=True).start()

    def _search_worker(self, query):
        # 遵守 Nominatim 1 次/秒的用量要求。
        with self._search_lock:
            wait = NOMINATIM_MIN_INTERVAL_S - (time.monotonic() - self._last_search_at)
            if wait > 0:
                time.sleep(wait)
            self._last_search_at = time.monotonic()
            results, error = search_nominatim(query)
        # 只把结果推进队列，主线程的 _pump_ui_queue 会取出来显示。
        self._search_queue.put((query, results, error))

    def _on_search_done(self, query, results, error):
        if not self.root.winfo_exists():
            return
        self.search_button.configure(state="normal")
        if error:
            self._search_results = []
            self.results_list.delete(0, "end")
            self._refresh_status(error, "failed")
            return
        self._search_results = results
        self.results_list.delete(0, "end")
        for item in results:
            label = item["label"] or f"({item['lat']:.5f}, {item['lon']:.5f})"
            self.results_list.insert("end", label[:90])
        if not results:
            self._refresh_status(f"没搜到“{query}”，换个写法试试，或直接在地图上点。", "failed")
        else:
            self._refresh_status(f"搜到 {len(results)} 条结果，点一条定位到那里。", "ok")

    def _on_result_selected(self, _event):
        selected = self.results_list.curselection()
        if not selected:
            return
        item = self._search_results[selected[0]]
        self._center_on(item["lat"], item["lon"])
        self._set_marker(item["lat"], item["lon"])
        self._refresh_status(f"已定位到：{item['label'][:40]}", "ok")

    # -- 手输经纬度 ---------------------------------------------------------
    def _on_coord_typed(self):
        point = validate_lat_lon(self.lat_var.get(), self.lon_var.get())
        if point is None:
            self._refresh_status("经纬度不对：纬度 -90~90，经度 -180~180，"
                                 "例如 39.9042, 116.4074。", "failed")
            return
        self._center_on(point[0], point[1])
        self._set_marker(point[0], point[1])
        self._refresh_status("已按输入的经纬度定好标记。", "ok")

    # -- 标记 ---------------------------------------------------------------
    def _set_marker(self, lat, lng):
        self.marker = (float(lat), float(lng))
        self.lat_var.set(f"{lat:.6f}")
        self.lon_var.set(f"{lng:.6f}")
        self.marker_info.set(f"当前标记：（{lat:.5f}, {lng:.5f}）")
        if self.controller.state == "idle":
            self.confirm_button.configure(state="normal")
        self._redraw_overlay()

    def _center_on(self, lat, lng):
        self.cx, self.cy = project(lat, lng, self.zoom)
        self._redraw_all()

    # -- 定位：确认 / 恢复 ---------------------------------------------------
    def _on_confirm(self):
        if self.marker is None:
            self._refresh_status("请先在地图上点一下，或搜地址选一个位置。", "failed")
            return
        lat, lng = self.marker
        if not self.controller.start(lat, lng):
            self._refresh_status("定位正在启动或已生效，请稍等。", "pending")
            return
        self.confirm_button.configure(state="disabled")
        self._refresh_status("正在检查手机、准备修改定位…", "pending")

    def _on_restore(self):
        self.restore_button.configure(state="disabled")
        self._refresh_status("正在恢复真实定位…", "pending")
        self.controller.request_stop(restore=True)

    def _on_location_state(self, state, message):
        """定位控制器回来的状态（主线程里调）：更新按钮和状态栏。"""
        if not self.root.winfo_exists():
            return
        if state == "starting":
            self.confirm_button.configure(state="disabled")
            self._refresh_status(message, "pending")
        elif state == "active":
            self.confirm_button.configure(text="定位生效中", state="disabled")
            self.restore_button.configure(state="normal")
            self._refresh_status(message, "ok")
        elif state == "failed":
            self.confirm_button.configure(text="确认修改定位", state="normal")
            self.restore_button.configure(state="normal")
            self._refresh_status(message, "failed")
        elif state == "idle":
            self.confirm_button.configure(text="确认修改定位",
                                          state="normal" if self.marker else "disabled")
            self.restore_button.configure(state="normal")
            self._refresh_status(message, "ok")

    def _poll_location(self):
        """每秒看一次定位进程还在不在：自己退出了就报失败（别静默）。"""
        if not self.root.winfo_exists():
            return
        proc = self.controller.proc
        if self.controller.state == "active" and proc is not None:
            code = proc.poll()
            if code is not None:
                self.controller.note_proc_exited(code)
        self.root.after(1000, self._poll_location)

    # -- 检查更新 -----------------------------------------------------------
    def _reset_update_button(self):
        self._updating = False
        if self.update_button.winfo_exists():
            self.update_button.configure(text="检查更新", state="normal")

    def _on_check_update(self):
        if self._updating:
            return
        if self.controller.state in ("starting", "active"):
            self._refresh_status("定位正在生效，先点“恢复真实定位”再检查更新。", "failed")
            messagebox.showinfo(
                "检查更新", "定位正在生效，先点“恢复真实定位”再检查更新。",
                parent=self.root)
            return
        self._updating = True
        self.update_button.configure(text="正在检查", state="disabled")

        def check():
            from app_update import latest_update
            try:
                self._update_queue.put(("checked", latest_update(APP_VERSION)))
            except Exception as error:  # noqa: BLE001 - 错误要报到界面上
                self._update_queue.put(("error", str(error)))

        threading.Thread(target=check, daemon=True).start()

    def _on_update_event(self, event, payload):
        if event == "checked":
            self._offer_update(payload)
        elif event == "progress":
            if self.update_button.winfo_exists():
                self.update_button.configure(text=f"下载 {payload}%")
        elif event == "ready":
            self._finish_update(payload)
        elif event == "error":
            self._reset_update_button()
            self._refresh_status(f"检查更新失败：{payload}", "failed")
            messagebox.showerror("检查更新失败", payload, parent=self.root)

    def _offer_update(self, update):
        if update is None:
            self._reset_update_button()
            messagebox.showinfo(
                "检查更新", f"当前 v{APP_VERSION}，没有更新的正式版本。",
                parent=self.root)
            return
        if not messagebox.askyesno(
                "发现新版本",
                f"发现 v{update.version}（{update.size / 1024 / 1024:.1f} MB）。\n"
                "是否下载安装包？下载后将验证 SHA256。",
                parent=self.root):
            self._reset_update_button()
            return
        self.update_button.configure(text="下载 0%")

        def download():
            from app_update import download_update
            try:
                path = download_update(
                    update, current_version=APP_VERSION,
                    progress=lambda done, total: self._update_queue.put(
                        ("progress", int(done * 100 / total))))
                self._update_queue.put(("ready", path))
            except Exception as error:  # noqa: BLE001 - 错误要报到界面上
                self._update_queue.put(("error", str(error)))

        threading.Thread(target=download, daemon=True).start()

    def _finish_update(self, path):
        self._reset_update_button()
        self._refresh_status(f"安装包已下载并通过 SHA256 校验：{path}", "ok")
        if not getattr(sys, "frozen", False):
            messagebox.showinfo(
                "下载完成", f"当前从源码运行，安装包已保存到：\n{path}",
                parent=self.root)
            return
        if messagebox.askyesno(
                "准备安装", "安装包已验证。现在关闭程序并启动新版安装向导吗？",
                parent=self.root):
            app_dir = Path(sys.executable).parent
            try:
                subprocess.Popen([str(path), f"/DIR={app_dir}", "/NORESTART"])
            except OSError as error:
                messagebox.showerror("启动安装失败", str(error), parent=self.root)
                return
            self.root.destroy()

    # -- 关闭窗口 -----------------------------------------------------------
    def on_close(self):
        """定位还在生效时，问用户是否恢复真实定位再退出，别让手机一直停在模拟位置。"""
        state = self.controller.state
        if state in ("active", "starting"):
            answer = messagebox.askyesnocancel(
                "定位还在生效",
                "定位还在生效，是否恢复真实定位再退出？\n\n"
                "是：恢复真实定位后退出\n"
                "否：不恢复，直接退出（手机会一直停在模拟位置）\n"
                "取消：留在窗口",
                parent=self.root)
            if answer is None:
                return
            if answer:
                self._closing = True
                self.restore_button.configure(state="disabled")
                self.controller.request_stop(restore=True)
                self._wait_close()
                return
            self.root.destroy()
            return
        self.root.destroy()

    def _wait_close(self):
        """点了“是”之后等恢复完成再关窗口（最多等 10 秒，超时也关）。"""
        if not self.root.winfo_exists():
            return
        if self.controller.state == "idle":
            self.root.destroy()
            return
        self._wait_close_deadline = getattr(self, "_wait_close_deadline", None)
        if self._wait_close_deadline is None:
            self._wait_close_deadline = time.monotonic() + 10
        if time.monotonic() >= self._wait_close_deadline:
            self.root.destroy()
            return
        self.root.after(300, self._wait_close)

    # -- 地图绘制 -----------------------------------------------------------
    def _to_canvas(self, lat, lng):
        wx, wy = project(lat, lng, self.zoom)
        w, h = self.canvas.winfo_width(), self.canvas.winfo_height()
        return wx - self.cx + w / 2.0, wy - self.cy + h / 2.0

    def _from_canvas(self, x, y):
        w, h = self.canvas.winfo_width(), self.canvas.winfo_height()
        return unproject(x + self.cx - w / 2.0, y + self.cy - h / 2.0, self.zoom)

    def _visible_tiles(self):
        w, h = self.canvas.winfo_width(), self.canvas.winfo_height()
        if w <= 1 or h <= 1:
            return []
        max_tile = 2 ** self.zoom - 1
        x0 = max(0, int((self.cx - w / 2.0) // TILE_SIZE))
        x1 = min(max_tile, int((self.cx + w / 2.0) // TILE_SIZE))
        y0 = max(0, int((self.cy - h / 2.0) // TILE_SIZE))
        y1 = min(max_tile, int((self.cy + h / 2.0) // TILE_SIZE))
        return [(self.zoom, x, y)
                for x in range(x0, x1 + 1) for y in range(y0, y1 + 1)]

    def _tile_screen_xy(self, z, x, y):
        w, h = self.canvas.winfo_width(), self.canvas.winfo_height()
        return x * TILE_SIZE - self.cx + w / 2.0, y * TILE_SIZE - self.cy + h / 2.0

    def _redraw_tiles(self):
        if not self.root.winfo_exists():
            return
        self.canvas.delete("tile")
        w, h = self.canvas.winfo_width(), self.canvas.winfo_height()
        if w <= 1 or h <= 1:
            return
        for z, x, y in self._visible_tiles():
            sx, sy = self._tile_screen_xy(z, x, y)
            image = self._images.get((z, x, y))
            if image is None:
                data = self.tiles.get_cached(z, x, y)
                if data:
                    image = _decode_tile_image(data)
                    if image is not None:
                        self._images[(z, x, y)] = image
                elif (z, x, y) not in self.tiles._failed:
                    self.tiles.fetch_async(z, x, y, self._on_tile_fetched)
            if image is not None:
                self.canvas.create_image(sx, sy, image=image, anchor="nw", tags="tile")
            else:
                self.canvas.create_rectangle(sx, sy, sx + TILE_SIZE, sy + TILE_SIZE,
                                             fill="#e8edf2", outline="#d3dce5", tags="tile")
        self.canvas.tag_raise("ov")
        if len(self._images) > 400:
            visible = set(self._visible_tiles())
            for key in [k for k in self._images if k not in visible]:
                del self._images[key]
                if len(self._images) <= 300:
                    break
        if self.tiles._failed and not self._tile_failed_notice:
            self._tile_failed_notice = True
            self._refresh_status("地图瓦片加载失败，请检查网络；搜地址和点选位置照常用。",
                                 "failed")

    def _on_tile_fetched(self, z, x, y, data):
        # 后台线程回调：切回 UI 线程再画；窗口已关掉就不用画了。
        self._tiles_dirty = True
        try:
            if self.root.winfo_exists():
                self.root.after(0, self._redraw_tiles)
        except Exception:  # noqa: BLE001 - 后台线程调 after 偶发失败，定时重画兜底
            pass

    def _schedule_refresh(self):
        """每秒看一次有没有新瓦片到货，有才重画。"""
        if not self.root.winfo_exists():
            return
        if self._tiles_dirty:
            self._tiles_dirty = False
            self._redraw_tiles()
        self.root.after(1000, self._schedule_refresh)

    def _redraw_all(self):
        self._redraw_tiles()
        self._redraw_overlay()

    def _redraw_overlay(self):
        self.canvas.delete("ov")
        if self.marker is None:
            return
        x, y = self._to_canvas(*self.marker)
        self.canvas.create_oval(x - 9, y - 9, x + 9, y + 9,
                                fill="#dc2626", outline="#ffffff", width=2, tags="ov")
        self.canvas.create_text(x + 12, y - 12, text="定位点", anchor="sw",
                                font=("Microsoft YaHei", 9, "bold"),
                                fill="#dc2626", tags="ov")

    # -- 鼠标交互：点一下是选点，拖动是平移 ----------------------------------
    def _on_press(self, event):
        self._press = (event.x, event.y, False)

    def _on_drag(self, event):
        if self._press is None:
            return
        px, py, _moved = self._press
        if abs(event.x - px) > 5 or abs(event.y - py) > 5:
            self.cx -= event.x - px
            self.cy -= event.y - py
            self._press = (event.x, event.y, True)
            self._redraw_all()

    def _on_release(self, event):
        if self._press is None:
            return
        _px, _py, moved = self._press
        self._press = None
        if moved:
            return
        lat, lng = self._from_canvas(event.x, event.y)
        if not (-90 <= lat <= 90 and -180 <= lng <= 180):
            return
        self._set_marker(lat, lng)
        self._refresh_status("已在地图上选好位置，点“确认修改定位”就改定位。", "ok")

    def _zoom_at(self, x, y, direction):
        new_zoom = max(MIN_ZOOM, min(MAX_ZOOM, self.zoom + direction))
        if new_zoom == self.zoom:
            return
        lat, lng = self._from_canvas(x, y)
        self.zoom = new_zoom
        wx, wy = project(lat, lng, self.zoom)
        w, h = self.canvas.winfo_width(), self.canvas.winfo_height()
        self.cx, self.cy = wx - x + w / 2.0, wy - y + h / 2.0
        self._images = {}
        self._redraw_all()

    def _on_wheel(self, event):
        direction = 1 if event.delta > 0 else -1
        self._zoom_at(event.x, event.y, direction)

    def _toggle_basemap(self):
        """卫星图 ↔ 街道图切换：换 URL 模板和缓存子目录，内存里的瓦片图清掉重拉。"""
        other = "street" if self.basemap == "satellite" else "satellite"
        self.basemap = other
        self.tiles = TileProvider(basemap=self.basemap)
        self._images = {}
        self._tile_failed_notice = False
        other_label = TILE_PROVIDERS["street" if self.basemap == "satellite"
                                    else "satellite"]["label"]
        self.basemap_button.configure(text=f"切换到{other_label}")
        self._redraw_all()


def run_map_gui():
    """地图模式入口：建窗口、跑主循环。返回退出码。

    先自检 pymobiledevice3：缺失时弹框给清楚的安装提示，不静默崩溃。
    （打包后的 exe 里依赖是内含的，不会走到这一步。）
    """
    root = tk.Tk()
    if not tool_installed():
        messagebox.showerror(
            "缺少依赖",
            "还没装 pymobiledevice3，改定位用不了。\n请先运行：\n  " + INSTALL_CMD +
            "\n装好后再打开地图。",
            parent=root)
        root.destroy()
        return 1
    MapWindow(root)
    root.mainloop()
    return 0
