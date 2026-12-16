# -*- coding: utf-8 -*-
"""多模拟器采集与触控后端。

支持三种后端（auto 模式自动按优先级选择）：
1. mumu_ipc ：MuMu Android 12 / 15 原生共享内存接口（external_renderer_ipc.dll）
              单帧 ~1ms、无 H.264 压缩色偏、极低 CPU、支持最小化、原生触控零 ADB 延迟。
2. window   ：Windows PrintWindow(PW_RENDERFULLCONTENT) 窗口直采 + ADB/scrcpy 触控
              兼容雷电 / 蓝叠 / 夜神 / 逍遥 / MuMu 等所有主流模拟器，无视频编解码开销、无压缩色偏。
3. scrcpy   ：ADB + scrcpy 视频流（限宽 800、降码率至 2.5Mbps 减负），作为真机/云手机/最小化兜底。
"""
import ctypes
import ctypes.wintypes as wt
import json
import math
import os
import subprocess
import threading
import time

import cv2
import numpy as np
import scrcpy
from adbutils import AdbError, adb

# ---------- 通用触控接口（兼容 MuMuController） ----------

class _MuMuIPCControl:
    """兼容 scrcpy.control.ControlSender 的 touch / swipe 接口，直接走 MuMu 原生 IPC"""

    def __init__(self, dll, connect_id, display_id=0):
        self._dll = dll
        self._cid = connect_id
        self._did = display_id
        self._lock = threading.Lock()
        self._has_finger = hasattr(dll, 'nemu_input_event_finger_touch_down')

    def touch(self, x, y, action=scrcpy.ACTION_DOWN, touch_id=1):
        ix, iy = int(round(x)), int(round(y))
        with self._lock:
            if action in (scrcpy.ACTION_DOWN, scrcpy.ACTION_MOVE):
                if self._has_finger:
                    self._dll.nemu_input_event_finger_touch_down(self._cid, self._did, int(touch_id), ix, iy)
                else:
                    self._dll.nemu_input_event_touch_down(self._cid, self._did, ix, iy)
            elif action == scrcpy.ACTION_UP:
                if self._has_finger:
                    self._dll.nemu_input_event_finger_touch_up(self._cid, self._did, int(touch_id))
                else:
                    self._dll.nemu_input_event_touch_up(self._cid, self._did)

    def swipe(self, start_x, start_y, end_x, end_y, move_step_length=5, move_steps_delay=0.005):
        sx, sy, ex, ey = int(round(start_x)), int(round(start_y)), int(round(end_x)), int(round(end_y))
        dist = math.hypot(ex - sx, ey - sy)
        steps = max(4, min(20, int(dist / max(4, move_step_length))))
        self.touch(sx, sy, scrcpy.ACTION_DOWN, 1)
        for i in range(1, steps + 1):
            t = i / steps
            self.touch(sx + (ex - sx) * t, sy + (ey - sy) * t, scrcpy.ACTION_MOVE, 1)
            time.sleep(move_steps_delay)
        self.touch(ex, ey, scrcpy.ACTION_UP, 1)


class _AdbInputControl:
    """纯 ADB input 兜底控制器（仅在 scrcpy 不可用时使用）"""

    def __init__(self, device, resolution):
        self._device = device
        self._res = resolution
        self._down_xy = None
        self._lock = threading.Lock()

    def touch(self, x, y, action=scrcpy.ACTION_DOWN, touch_id=1):
        with self._lock:
            if action == scrcpy.ACTION_DOWN:
                self._down_xy = (int(round(x)), int(round(y)))
            elif action == scrcpy.ACTION_UP:
                px, py = self._down_xy or (int(round(x)), int(round(y)))
                self._down_xy = None
                self._device.shell(f'input tap {px} {py}')

    def swipe(self, start_x, start_y, end_x, end_y, move_step_length=5, move_steps_delay=0.005):
        with self._lock:
            self._device.shell(
                f'input swipe {int(round(start_x))} {int(round(start_y))} '
                f'{int(round(end_x))} {int(round(end_y))} 120'
            )


class _BackendClient:
    """统一客户端句柄：向 MuMuController / FishingRunner 暴露 .control / .backend / .default_hook_latency"""

    def __init__(self, control, backend, default_hook_latency):
        self.control = control
        self.backend = backend
        self.default_hook_latency = default_hook_latency
        self.resolution = None


# ---------- 1. MuMu Android 12 / 15 原生 IPC 后端 ----------

def _mumu_registry_paths():
    """从当前用户及系统的卸载信息读取 MuMu 安装位置（兼容 32/64 位注册表）。"""
    if os.name != 'nt':
        return []
    import winreg

    paths = []
    uninstall = r'SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall'
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(hive, uninstall, 0, winreg.KEY_READ | view) as parent:
                    for i in range(winreg.QueryInfoKey(parent)[0]):
                        name = winreg.EnumKey(parent, i)
                        if 'mumu' not in name.lower():
                            continue
                        try:
                            with winreg.OpenKey(parent, name) as key:
                                path, _ = winreg.QueryValueEx(key, 'InstallLocation')
                                if isinstance(path, str) and path.strip():
                                    paths.append(os.path.expandvars(path.strip().strip('"')))
                        except OSError:
                            continue
            except OSError:
                continue
    return paths


def _find_mumu_roots():
    """查找本机 MuMu 安装根目录（Android 12 / 15 共用）。"""
    roots = []
    seen = set()

    def _add(p):
        if not p:
            return
        cur = os.path.normpath(p)
        # 设备子目录有 SDK 却没有管理器，必须向上找到完整的安装根目录。
        for _ in range(6):
            low = os.path.normcase(cur)
            if low in seen:
                return
            dll, manager = _locate_mumu_dll_and_manager(cur)
            if dll and manager:
                seen.add(low)
                roots.append(cur)
                return
            parent = os.path.dirname(cur)
            if parent == cur:
                return
            cur = parent

    # 1) 从正在运行的 MuMu 进程反查安装目录
    if os.name == 'nt':
        try:
            result = subprocess.run(
                ['powershell', '-NoProfile', '-Command',
                 "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
                 "Get-Process MuMuNxMain,MuMuNxDevice,MuMuPlayer -ErrorAction SilentlyContinue "
                 "| Select-Object -ExpandProperty Path"],
                timeout=3, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=0x08000000,
                check=False,
            )
            # 部分进程名称不存在时 PowerShell 返回 1，但 stdout 仍有有效路径。
            out = result.stdout.decode('utf-8-sig', errors='replace')
            for line in out.splitlines():
                p = line.strip()
                if not p or not os.path.isfile(p):
                    continue
                _add(os.path.dirname(p))
        except Exception:
            pass

    # 2) 安装注册表（自定义安装位置、进程路径不可读时仍可发现）
    for path in _mumu_registry_paths():
        _add(path)

    # 3) 常见安装路径
    for drive in ('C:', 'D:', 'E:', 'F:'):
        for sub in (
            r'Program Files\Netease\MuMu',
            r'Program Files\Netease\MuMuPlayer-12.0',
            r'Program Files\Netease\MuMuPlayerGlobal-12.0',
            r'Program Files\Netease\MuMu Player 12',
            r'Program Files\Netease\MuMuPlayer',
            r'tools\MuMuPlayer',
            r'MuMuPlayer',
            r'MuMuPlayer-12.0',
        ):
            _add(os.path.join(drive + os.sep, sub))
    return roots


def _locate_mumu_dll_and_manager(root):
    """在 MuMu 根目录下定位 external_renderer_ipc.dll 与 MuMuManager.exe"""
    dll_cands = [
        os.path.join(root, 'nx_main', 'sdk', 'external_renderer_ipc.dll'),
        os.path.join(root, 'shell', 'sdk', 'external_renderer_ipc.dll'),
        os.path.join(root, 'shell', 'external_renderer_ipc.dll'),
        os.path.join(root, 'nx_device', '15.0', 'shell', 'sdk', 'external_renderer_ipc.dll'),
        os.path.join(root, 'nx_device', '12.0', 'shell', 'sdk', 'external_renderer_ipc.dll'),
    ]
    mgr_cands = [
        os.path.join(root, 'nx_main', 'MuMuManager.exe'),
        os.path.join(root, 'shell', 'MuMuManager.exe'),
    ]
    dll = next((p for p in dll_cands if os.path.isfile(p)), None)
    mgr = next((p for p in mgr_cands if os.path.isfile(p)), None)
    return dll, mgr


def _query_mumu_instances(mgr_path):
    """调用 MuMuManager.exe info -v all 获取实例列表"""
    if not mgr_path or not os.path.isfile(mgr_path):
        return []
    try:
        out = subprocess.check_output(
            [mgr_path, 'info', '-v', 'all'],
            timeout=4, stderr=subprocess.DEVNULL, creationflags=0x08000000
        ).decode('utf-8', errors='ignore').strip()
        if not out:
            return []
        data = json.loads(out)
        if isinstance(data, dict):
            if 'index' in data:
                return [data]
            return [v for v in data.values() if isinstance(v, dict)]
    except Exception:
        pass
    return []


def _choose_mumu_index(instances, port):
    """根据用户配置的端口匹配运行中的 MuMu 实例索引"""
    running = [it for it in instances if it.get('is_android_started')]
    if not running:
        return None
    # 1) 精确匹配 adb_port
    for it in running:
        try:
            if int(it.get('adb_port', -1)) == int(port):
                return int(it['index'])
        except (TypeError, ValueError):
            pass
    # 2) 如果只运行了一个 MuMu 实例且端口是常见默认端口（7555 / 16384），直接绑定该实例
    if len(running) == 1 and int(port) in (7555, 16384):
        try:
            return int(running[0]['index'])
        except (TypeError, ValueError):
            pass
    # 3) 按 MuMu 标准端口规律 (16384 + 32 * idx) 推算
    if int(port) >= 16384 and (int(port) - 16384) % 32 == 0:
        idx = (int(port) - 16384) // 32
        for it in running:
            try:
                if int(it['index']) == idx:
                    return idx
            except (TypeError, ValueError):
                pass
    return None


class MuMuIPCBackend:
    """MuMu Android 12 / 15 原生共享内存直采 + 原生 IPC 触控"""

    name = 'mumu_ipc'
    label = 'MuMu 原生直采'
    default_hook_latency = 0.040

    def __init__(self, settings):
        if os.name != 'nt':
            raise RuntimeError('MuMu IPC 仅支持 Windows')
        self.port = int(settings['port'])
        self.cap_fps = max(10, min(120, int(settings.get('cap_fps', 30))))
        self._dll = None
        self._cid = 0
        self._did = 0
        self._running = False
        self._thread = None
        self._callbacks = []
        self._cb_lock = threading.Lock()
        self.resolution = None
        self.client = None
        self._connect()

    def _connect(self):
        roots = _find_mumu_roots()
        if not roots:
            raise RuntimeError('未检测到可用的 MuMu 安装目录（需要原生 SDK 和 MuMuManager）')
        last_err = '未找到匹配的运行中 MuMu 实例'
        for root in roots:
            dll_path, mgr_path = _locate_mumu_dll_and_manager(root)
            if not dll_path:
                continue
            instances = _query_mumu_instances(mgr_path)
            idx = _choose_mumu_index(instances, self.port)
            if idx is None:
                continue
            dll = ctypes.CDLL(dll_path)
            dll.nemu_connect.argtypes = [ctypes.c_wchar_p, ctypes.c_int]
            dll.nemu_connect.restype = ctypes.c_int
            dll.nemu_disconnect.argtypes = [ctypes.c_int]
            dll.nemu_capture_display.argtypes = [
                ctypes.c_int, ctypes.c_uint, ctypes.c_int,
                ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int), ctypes.c_void_p,
            ]
            dll.nemu_capture_display.restype = ctypes.c_int
            if hasattr(dll, 'nemu_input_event_finger_touch_down'):
                dll.nemu_input_event_finger_touch_down.argtypes = [
                    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int
                ]
                dll.nemu_input_event_finger_touch_up.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int]
            if hasattr(dll, 'nemu_input_event_touch_down'):
                dll.nemu_input_event_touch_down.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
                dll.nemu_input_event_touch_up.argtypes = [ctypes.c_int, ctypes.c_int]

            cid = dll.nemu_connect(root, idx)
            if cid <= 0:
                # 部分旧版 MuMu 12 传 shell 目录
                alt = os.path.dirname(os.path.dirname(dll_path))
                cid = dll.nemu_connect(alt, idx)
            if cid <= 0:
                last_err = f'nemu_connect 失败 (idx={idx})'
                continue

            w, h = ctypes.c_int(0), ctypes.c_int(0)
            ret = dll.nemu_capture_display(cid, 0, 0, ctypes.byref(w), ctypes.byref(h), None)
            if ret != 0 or w.value <= 0 or h.value <= 0:
                dll.nemu_disconnect(cid)
                last_err = f'nemu_capture_display 探测失败 (ret={ret})'
                continue

            self._dll = dll
            self._cid = cid
            self.resolution = (int(w.value), int(h.value))
            ctrl = _MuMuIPCControl(dll, cid, self._did)
            self.client = _BackendClient(ctrl, self.name, self.default_hook_latency)
            self.client.resolution = self.resolution
            print(f'已通过 MuMu 原生共享内存直采连接（实例 #{idx}，{w.value}x{h.value}，目标 {self.cap_fps} fps）')
            self._start_loop()
            return
        raise RuntimeError(last_err)

    def _start_loop(self):
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self):
        interval = 1.0 / self.cap_fps
        w = ctypes.c_int(self.resolution[0])
        h = ctypes.c_int(self.resolution[1])
        buf_size = w.value * h.value * 4
        buf = (ctypes.c_ubyte * buf_size)()
        next_t = time.perf_counter()
        while self._running:
            ret = self._dll.nemu_capture_display(self._cid, self._did, buf_size, ctypes.byref(w), ctypes.byref(h), buf)
            if ret == 0 and w.value > 0 and h.value > 0:
                need = w.value * h.value * 4
                if need != buf_size:
                    buf_size = need
                    buf = (ctypes.c_ubyte * buf_size)()
                    continue
                arr = np.frombuffer(buf, dtype=np.uint8).reshape((h.value, w.value, 4))
                bgr = cv2.cvtColor(np.flipud(arr), cv2.COLOR_RGBA2BGR)
                with self._cb_lock:
                    cbs = list(self._callbacks)
                for cb in cbs:
                    try:
                        cb(bgr)
                    except Exception:
                        pass
            next_t += interval
            sleep_s = next_t - time.perf_counter()
            if sleep_s > 0.001:
                time.sleep(sleep_s)
            else:
                next_t = time.perf_counter()

    def bind_callback(self, handle):
        with self._cb_lock:
            if handle not in self._callbacks:
                self._callbacks.append(handle)

    def unbind_callback(self, handle):
        with self._cb_lock:
            if handle in self._callbacks:
                self._callbacks.remove(handle)

    def get_client(self):
        return self.client

    def quit(self):
        self._running = False
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None
        if self._dll is not None and self._cid > 0:
            try:
                self._dll.nemu_disconnect(self._cid)
            except Exception:
                pass
            self._cid = 0


# ---------- 2. 通用窗口直采后端（兼容雷电 / 蓝叠 / 夜神 / 逍遥 / MuMu） ----------

_EMU_TITLE_KEYWORDS = (
    'mumu', '雷电', 'ldplayer', '蓝叠', 'bluestacks', '夜神', 'nox',
    '逍遥', 'memu', '手游助手', 'gameloop', '三国杀',
)
_RENDER_CLASS_HINTS = (
    'nemudisplay', 'renderwindow', 'therender', 'subwin', 'qt5156qwindowicon',
    'qt5qwindowicon', 'blueStacksapp', 'screenboardclassname', 'opengl',
)


def _find_emulator_render_hwnd():
    """在当前桌面查找主流模拟器的画面渲染窗口句柄（支持多款常见模拟器）"""
    if os.name != 'nt':
        return None, None
    u32 = ctypes.WinDLL('user32', use_last_error=True)
    WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    u32.EnumWindows.argtypes = [WNDENUMPROC, wt.LPARAM]
    u32.EnumWindows.restype = wt.BOOL
    u32.EnumChildWindows.argtypes = [wt.HWND, WNDENUMPROC, wt.LPARAM]
    u32.EnumChildWindows.restype = wt.BOOL
    u32.IsWindowVisible.argtypes = [wt.HWND]
    u32.IsIconic.argtypes = [wt.HWND]
    u32.GetWindowTextLengthW.argtypes = [wt.HWND]
    u32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    u32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    u32.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]

    candidates = []

    def enum_top(hwnd, _):
        if not u32.IsWindowVisible(hwnd) or u32.IsIconic(hwnd):
            return True
        n = u32.GetWindowTextLengthW(hwnd)
        if n <= 0:
            return True
        tb = ctypes.create_unicode_buffer(n + 1)
        u32.GetWindowTextW(hwnd, tb, n + 1)
        title = tb.value
        low = title.lower()
        if not any(k in low for k in _EMU_TITLE_KEYWORDS):
            return True
        r = wt.RECT()
        u32.GetClientRect(hwnd, ctypes.byref(r))
        if r.right < 320 or r.bottom < 180:
            return True
        candidates.append((hwnd, title, r.right, r.bottom))
        return True

    u32.EnumWindows(WNDENUMPROC(enum_top), 0)
    if not candidates:
        return None, None

    # 选面积最大的非最小化模拟器窗口，再找其内部最大的渲染子窗口
    candidates.sort(key=lambda x: x[2] * x[3], reverse=True)
    top_hwnd, top_title, tw, th = candidates[0]
    best_child = None

    def enum_child(ch, _):
        if not u32.IsWindowVisible(ch):
            return True
        r = wt.RECT()
        u32.GetClientRect(ch, ctypes.byref(r))
        if r.right < 320 or r.bottom < 180:
            return True
        cb = ctypes.create_unicode_buffer(128)
        u32.GetClassNameW(ch, cb, 128)
        cls_low = cb.value.lower()
        area = r.right * r.bottom
        # 优先匹配常见渲染控件类且宽高比接近横屏（1.4~2.2）
        ratio = r.right / max(1, r.bottom)
        bonus = 2.0 if any(h in cls_low for h in _RENDER_CLASS_HINTS) else 1.0
        if 1.3 <= ratio <= 2.3:
            bonus *= 1.5
        score = area * bonus
        nonlocal best_child
        if best_child is None or score > best_child[0]:
            best_child = (score, ch, r.right, r.bottom)
        return True

    u32.EnumChildWindows(top_hwnd, WNDENUMPROC(enum_child), 0)
    target = best_child[1] if best_child is not None else top_hwnd
    return target, top_title


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ('biSize', wt.DWORD), ('biWidth', wt.LONG), ('biHeight', wt.LONG),
        ('biPlanes', wt.WORD), ('biBitCount', wt.WORD), ('biCompression', wt.DWORD),
        ('biSizeImage', wt.DWORD), ('biXPelsPerMeter', wt.LONG), ('biYPelsPerMeter', wt.LONG),
        ('biClrUsed', wt.DWORD), ('biClrImportant', wt.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [('bmiHeader', _BITMAPINFOHEADER), ('bmiColors', wt.DWORD * 3)]


def _grab_hwnd_bgr(hwnd):
    """通过 PrintWindow(PW_RENDERFULLCONTENT=2) 抓取窗口客户区 BGR 图像"""
    u32 = ctypes.WinDLL('user32', use_last_error=True)
    gdi32 = ctypes.WinDLL('gdi32', use_last_error=True)
    u32.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    u32.GetWindowDC.argtypes = [wt.HWND]
    u32.GetWindowDC.restype = wt.HDC
    u32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
    u32.PrintWindow.argtypes = [wt.HWND, wt.HDC, wt.UINT]
    u32.PrintWindow.restype = wt.BOOL
    gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
    gdi32.CreateCompatibleDC.restype = wt.HDC
    gdi32.CreateCompatibleBitmap.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int]
    gdi32.CreateCompatibleBitmap.restype = wt.HBITMAP
    gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
    gdi32.SelectObject.restype = wt.HGDIOBJ
    gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
    gdi32.DeleteDC.argtypes = [wt.HDC]
    gdi32.GetDIBits.argtypes = [
        wt.HDC, wt.HBITMAP, wt.UINT, wt.UINT, ctypes.c_void_p, ctypes.POINTER(_BITMAPINFO), wt.UINT
    ]

    r = wt.RECT()
    if not u32.GetClientRect(hwnd, ctypes.byref(r)):
        return None
    w, h = int(r.right), int(r.bottom)
    if w <= 0 or h <= 0:
        return None
    hdc = u32.GetWindowDC(hwnd)
    if not hdc:
        return None
    memdc = gdi32.CreateCompatibleDC(hdc)
    hbmp = gdi32.CreateCompatibleBitmap(hdc, w, h)
    old = gdi32.SelectObject(memdc, hbmp)
    try:
        # PW_CLIENTONLY (1) | PW_RENDERFULLCONTENT (2) = 3
        ok = u32.PrintWindow(hwnd, memdc, 3)
        if not ok:
            ok = u32.PrintWindow(hwnd, memdc, 2)
        if not ok:
            return None
        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h  # top-down
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0  # BI_RGB
        buf = np.empty((h, w, 4), dtype=np.uint8)
        lines = gdi32.GetDIBits(memdc, hbmp, 0, h, buf.ctypes.data, ctypes.byref(bmi), 0)
        if lines <= 0:
            return None
        bgr = buf[:, :, :3].copy()
        if w > 960:
            nh = max(1, int(round(h * 800.0 / w)))
            bgr = cv2.resize(bgr, (800, nh), interpolation=cv2.INTER_AREA)
        return bgr
    finally:
        gdi32.SelectObject(memdc, old)
        gdi32.DeleteObject(hbmp)
        gdi32.DeleteDC(memdc)
        u32.ReleaseDC(hwnd, hdc)


def _connect_adb_device(target, timeout=15):
    start = time.perf_counter()
    try:
        adb.disconnect(target)
    except Exception:
        pass
    time.sleep(0.3)
    try:
        adb.connect(target)
    except AdbError as e:
        raise ConnectionError(f'无法连接模拟器 {target}，请检查端口 port 是否正确、模拟器是否已启动 ({e})')
    while not adb.device_list():
        time.sleep(0.3)
        if time.perf_counter() - start > timeout:
            break
    for d in adb.device_list():
        if d.get_serialno() == target:
            return d
    raise ConnectionError(f'模拟器连接出错: 未找到设备 {target}，请检查端口 port')


class WindowCaptureBackend:
    """通用窗口直采（PrintWindow）+ ADB/scrcpy 触控，兼容雷电/蓝叠/夜神/逍遥/MuMu"""

    name = 'window'
    label = '窗口直采'
    default_hook_latency = 0.055

    def __init__(self, settings):
        if os.name != 'nt':
            raise RuntimeError('窗口直采仅支持 Windows')
        self.target = settings['ip'] + ':' + str(settings['port'])
        self.cap_fps = max(10, min(120, int(settings.get('cap_fps', 30))))
        self._hwnd, self._title = _find_emulator_render_hwnd()
        if not self._hwnd:
            raise RuntimeError('未找到可见的模拟器窗口（请勿最小化模拟器）')
        probe = _grab_hwnd_bgr(self._hwnd)
        if probe is None or float(probe.mean()) < 1.0:
            raise RuntimeError(f'窗口直采探测黑屏（{self._title}），将自动切换其他采集方式')
        self.resolution = (probe.shape[1], probe.shape[0])
        self._device = _connect_adb_device(self.target)
        # 触控优先复用 scrcpy 低延迟触控（极低码率 1fps 仅保活控制通道），失败则降级 ADB input
        self._scrcpy_ctl = None
        try:
            sc = scrcpy.Client(device=self._device, max_width=160, bitrate=100_000, max_fps=1)
            sc.start(True, True)
            self._scrcpy_ctl = sc
            ctrl = sc.control
        except Exception:
            ctrl = _AdbInputControl(self._device, self.resolution)
        self.client = _BackendClient(ctrl, self.name, self.default_hook_latency)
        self.client.resolution = self.resolution
        self._callbacks = []
        self._cb_lock = threading.Lock()
        self._running = True
        print(f'已通过窗口直采连接（{self._title}，{self.resolution[0]}x{self.resolution[1]}，目标 {self.cap_fps} fps）')
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self):
        interval = 1.0 / self.cap_fps
        next_t = time.perf_counter()
        while self._running:
            frame = _grab_hwnd_bgr(self._hwnd)
            if frame is not None:
                with self._cb_lock:
                    cbs = list(self._callbacks)
                for cb in cbs:
                    try:
                        cb(frame)
                    except Exception:
                        pass
            next_t += interval
            sleep_s = next_t - time.perf_counter()
            if sleep_s > 0.001:
                time.sleep(sleep_s)
            else:
                next_t = time.perf_counter()

    def bind_callback(self, handle):
        with self._cb_lock:
            if handle not in self._callbacks:
                self._callbacks.append(handle)

    def unbind_callback(self, handle):
        with self._cb_lock:
            if handle in self._callbacks:
                self._callbacks.remove(handle)

    def get_client(self):
        return self.client

    def quit(self):
        self._running = False
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None
        if self._scrcpy_ctl is not None:
            try:
                self._scrcpy_ctl.stop()
            except Exception:
                pass
            self._scrcpy_ctl = None
        try:
            adb.disconnect(self.target)
        except Exception:
            pass


# ---------- 3. scrcpy 优化兜底后端 ----------

class ScrcpyBackend:
    """ADB + scrcpy 视频流（限宽 800、码率 2.5Mbps 减负）"""

    name = 'scrcpy'
    label = 'scrcpy 视频流'
    default_hook_latency = 0.095

    def __init__(self, settings):
        self.target = settings['ip'] + ':' + str(settings['port'])
        self.client = None
        self.device = None
        print('等待模拟器连接（scrcpy）')
        try:
            self.device = _connect_adb_device(self.target, timeout=20)
            self.client = scrcpy.Client(
                device=self.device,
                max_width=800,
                bitrate=2_500_000,
                max_fps=int(settings.get('cap_fps', 30)),
            )
            self.client.backend = self.name
            self.client.default_hook_latency = self.default_hook_latency
            self.client.start(True, True)
            print(f'已通过 scrcpy 连接（{self.target}，限宽 800，目标 {settings.get("cap_fps", 30)} fps）')
        except Exception:
            self.quit()
            raise

    def bind_callback(self, handle):
        self.client.add_listener(scrcpy.EVENT_FRAME, handle)

    def unbind_callback(self, handle):
        self.client.remove_listener(scrcpy.EVENT_FRAME, handle)

    def get_client(self):
        return self.client

    def quit(self):
        if self.client is not None:
            try:
                self.client.stop()
            except Exception:
                pass
            self.client = None
        try:
            adb.disconnect(self.target)
        except Exception:
            pass
