# -*- coding: utf-8 -*-
"""多模拟器采集与触控后端。

支持四种后端（auto 模式自动按优先级选择）：
1. mumu_ipc ：MuMu 12 / MuMu Nx 原生共享内存接口（external_renderer_ipc.dll）
              单帧 ~1ms、无 H.264 压缩色偏、极低 CPU、支持最小化、原生触控零 ADB 延迟。
2. ldplayer ：雷电模拟器（4 / 5 / 9）专享直采，通过 ldconsole.exe list2 精准匹配多开实例与渲染窗口，
              兼容 emulator-5554 与 127.0.0.1:5555，搭配像素级缩放校正的低延迟 scrcpy 触控。
3. window   ：Windows PrintWindow / BitBlt 通用窗口直采 + 缩放校正触控
              兼容蓝叠 / 夜神 / 逍遥 / 雷电 / MuMu 等主流模拟器，无视频编解码开销、无压缩色偏。
4. scrcpy   ：ADB + scrcpy 视频流（限宽 800、降码率至 2.5Mbps 减负），作为真机/云手机/最小化兜底。
"""
import ctypes
import ctypes.wintypes as wt
import json
import math
import os
import re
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


class _ScaledControl:
    """把采集帧坐标系（src_res）精确映射到触控后端坐标系（dst_res），彻底消除窗口缩放/scrcpy 限宽引起的点击偏移"""

    def __init__(self, inner, src_res, dst_res_getter):
        self._inner = inner
        self._src_res = (int(src_res[0]), int(src_res[1]))
        self._dst_getter = dst_res_getter if callable(dst_res_getter) else (lambda: dst_res_getter)

    def _ratios(self):
        dst = self._dst_getter()
        sw, sh = self._src_res
        if not dst or sw <= 0 or sh <= 0 or dst[0] <= 0 or dst[1] <= 0:
            return 1.0, 1.0, sw, sh
        return dst[0] / float(sw), dst[1] / float(sh), int(dst[0]), int(dst[1])

    def _map_xy(self, x, y):
        rx, ry, dw, dh = self._ratios()
        mx = int(round(x * rx))
        my = int(round(y * ry))
        if dw > 0:
            mx = max(0, min(dw - 1, mx))
        if dh > 0:
            my = max(0, min(dh - 1, my))
        return mx, my

    def touch(self, x, y, action=scrcpy.ACTION_DOWN, touch_id=1):
        mx, my = self._map_xy(x, y)
        return self._inner.touch(mx, my, action, touch_id)

    def swipe(self, start_x, start_y, end_x, end_y, move_step_length=5):
        rx, ry, _, _ = self._ratios()
        sx, sy = self._map_xy(start_x, start_y)
        ex, ey = self._map_xy(end_x, end_y)
        step = max(1, int(round(move_step_length * min(rx, ry))))
        return self._inner.swipe(sx, sy, ex, ey, step)


class _BackendClient:
    """统一客户端句柄：向 MuMuController / FishingRunner 暴露 .control / .backend / .default_hook_latency"""

    def __init__(self, control, backend, default_hook_latency):
        self.control = control
        self.backend = backend
        self.default_hook_latency = default_hook_latency
        self.resolution = None


# ---------- 1. MuMu 12 / Nx 原生 IPC 后端 ----------

def _find_mumu_roots():
    """查找本机 MuMu 12 / Nx 安装根目录"""
    roots = []
    seen = set()

    def _add(p):
        if not p:
            return
        norm = os.path.normpath(p)
        low = norm.lower()
        if low not in seen and os.path.isdir(norm):
            seen.add(low)
            roots.append(norm)

    # 1) 从正在运行的 MuMu 进程反查安装目录
    if os.name == 'nt':
        try:
            out = subprocess.check_output(
                ['powershell', '-NoProfile', '-Command',
                 "Get-Process MuMuNxMain,MuMuNxDevice,MuMuPlayer -ErrorAction SilentlyContinue "
                 "| Select-Object -ExpandProperty Path"],
                timeout=3, stderr=subprocess.DEVNULL, creationflags=0x08000000
            ).decode('utf-8', errors='ignore')
            for line in out.splitlines():
                p = line.strip()
                if not p or not os.path.isfile(p):
                    continue
                cur = os.path.dirname(p)
                for _ in range(5):
                    if (os.path.isfile(os.path.join(cur, 'nx_main', 'sdk', 'external_renderer_ipc.dll'))
                            or os.path.isfile(os.path.join(cur, 'shell', 'sdk', 'external_renderer_ipc.dll'))
                            or os.path.isfile(os.path.join(cur, 'shell', 'external_renderer_ipc.dll'))):
                        _add(cur)
                        break
                    nxt = os.path.dirname(cur)
                    if nxt == cur:
                        break
                    cur = nxt
        except Exception:
            pass

    # 2) 常见安装路径
    for drive in ('C:', 'D:', 'E:', 'F:'):
        for sub in (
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
    # 3) 按 MuMu 12 标准端口规律 (16384 + 32 * idx) 推算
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
    """MuMu 12 / MuMu Nx 原生共享内存直采 + 原生 IPC 触控"""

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
        self.device_resolution = None
        self.client = None
        self._connect()

    def _connect(self):
        roots = _find_mumu_roots()
        if not roots:
            raise RuntimeError('未检测到运行中的 MuMu 12 / Nx 模拟器')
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
            self.device_resolution = self.resolution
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
        winmm = None
        if os.name == 'nt':
            try:
                winmm = ctypes.WinDLL('winmm')
                winmm.timeBeginPeriod(1)
            except Exception:
                winmm = None
        interval = 1.0 / self.cap_fps
        w = ctypes.c_int(self.resolution[0])
        h = ctypes.c_int(self.resolution[1])
        buf_size = w.value * h.value * 4
        buf = (ctypes.c_ubyte * buf_size)()
        next_t = time.perf_counter()
        try:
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
        finally:
            if winmm is not None:
                try:
                    winmm.timeEndPeriod(1)
                except Exception:
                    pass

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


# ---------- 2. 雷电模拟器（4 / 5 / 9）实例发现与端口匹配 ----------

def _find_ldplayer_roots():
    """查找本机雷电模拟器（LDPlayer 4 / 5 / 9）安装根目录"""
    roots = []
    seen = set()

    def _add(p):
        if not p:
            return
        norm = os.path.normpath(p)
        low = norm.lower()
        if low not in seen and os.path.isdir(norm):
            seen.add(low)
            roots.append(norm)

    if os.name == 'nt':
        # 1) 从运行中的雷电进程反查安装目录
        try:
            out = subprocess.check_output(
                ['powershell', '-NoProfile', '-Command',
                 "Get-Process dnplayer,LDPlayer,ld9boxheadless,LdBoxHeadless -ErrorAction SilentlyContinue "
                 "| Select-Object -ExpandProperty Path"],
                timeout=3, stderr=subprocess.DEVNULL, creationflags=0x08000000
            ).decode('utf-8', errors='ignore')
            for line in out.splitlines():
                p = line.strip()
                if not p or not os.path.isfile(p):
                    continue
                cur = os.path.dirname(p)
                for _ in range(4):
                    if (os.path.isfile(os.path.join(cur, 'ldconsole.exe'))
                            or os.path.isfile(os.path.join(cur, 'dnconsole.exe'))):
                        _add(cur)
                        break
                    nxt = os.path.dirname(cur)
                    if nxt == cur:
                        break
                    cur = nxt
        except Exception:
            pass

        # 2) 从 Windows 注册表读取雷电安装路径
        try:
            import winreg
            reg_keys = (
                (winreg.HKEY_CURRENT_USER, r'Software\leidian\LDPlayer9'),
                (winreg.HKEY_CURRENT_USER, r'Software\leidian\LDPlayer64'),
                (winreg.HKEY_CURRENT_USER, r'Software\leidian\LDPlayer'),
                (winreg.HKEY_CURRENT_USER, r'Software\ChangZhi\dnplayer2'),
                (winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\leidian\LDPlayer9'),
            )
            for root_hkey, subkey in reg_keys:
                try:
                    with winreg.OpenKey(root_hkey, subkey) as k:
                        val, _ = winreg.QueryValueEx(k, 'InstallDir')
                        _add(val)
                except OSError:
                    continue
        except Exception:
            pass

    # 3) 常见默认安装路径
    for drive in ('C:', 'D:', 'E:', 'F:'):
        for sub in (
            r'leidian\LDPlayer9',
            r'leidian\LDPlayer64',
            r'leidian\LDPlayer4',
            r'leidian\LDPlayer3',
            r'leidian\LDPlayer',
            r'LDPlayer\LDPlayer9',
            r'LDPlayer\LDPlayer4.0',
            r'ChangZhi\dnplayer2',
            r'Program Files\leidian\LDPlayer9',
        ):
            _add(os.path.join(drive + os.sep, sub))
    return roots


def _locate_ldconsole(root):
    """定位 ldconsole.exe（雷电 4/5/9）或 dnconsole.exe（旧版）"""
    for name in ('ldconsole.exe', 'dnconsole.exe'):
        path = os.path.join(root, name)
        if os.path.isfile(path):
            return path
    return None


def _parse_ldconsole_list2(text):
    """解析 ldconsole.exe list2 输出。

    每行格式：index,title,top_hwnd,bind_hwnd,is_android_started,pid,vbox_pid[,width,height,dpi]
    """
    instances = []
    for raw_line in (text or '').splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(',')
        if len(parts) < 7:
            continue
        try:
            idx = int(parts[0].strip())
            top_hwnd = int(parts[2].strip())
            bind_hwnd = int(parts[3].strip())
            started = int(parts[4].strip()) == 1
            pid = int(parts[5].strip())
            vbox_pid = int(parts[6].strip())
        except ValueError:
            continue
        item = {
            'index': idx,
            'title': parts[1].strip(),
            'top_hwnd': top_hwnd,
            'bind_hwnd': bind_hwnd,
            'is_android_started': started,
            'pid': pid,
            'vbox_pid': vbox_pid,
            'adb_port': 5555 + idx * 2,
            'emulator_serial': f'emulator-{5554 + idx * 2}',
        }
        if len(parts) >= 9:
            try:
                item['width'] = int(parts[7].strip())
                item['height'] = int(parts[8].strip())
            except ValueError:
                pass
        instances.append(item)
    return instances


def _query_ldplayer_instances(console_path):
    """调用 ldconsole.exe list2 获取雷电多开实例列表"""
    if not console_path or not os.path.isfile(console_path):
        return []
    try:
        raw = subprocess.check_output(
            [console_path, 'list2'],
            timeout=4, stderr=subprocess.DEVNULL, creationflags=0x08000000
        )
        try:
            text = raw.decode('utf-8')
        except UnicodeDecodeError:
            text = raw.decode('gbk', errors='ignore')
        return _parse_ldconsole_list2(text)
    except Exception:
        return []


def _choose_ldplayer_instance(instances, port):
    """根据用户配置的端口匹配运行中的雷电模拟器实例（兼容 5555+2*idx 与 5554+2*idx）"""
    running = [it for it in instances if it.get('is_android_started')]
    if not running:
        return None
    try:
        p = int(port)
    except (TypeError, ValueError):
        return None
    # 1) 精确匹配标准 ADB 端口（5555, 5557, ...）或 emulator 控制台端口（5554, 5556, ...）
    for it in running:
        idx = int(it['index'])
        if p == 5555 + idx * 2 or p == 5554 + idx * 2:
            return it
    # 2) 如果仅运行了 1 个雷电实例且用户保留常见默认端口（5555 / 5554 / 7555），直接绑定该实例
    if len(running) == 1 and p in (5555, 5554, 7555):
        return running[0]
    return None


def _ldplayer_candidate_serials(ip, port):
    """按端口推算可能的 ADB 设备序列号（同时兼容 127.0.0.1:5555 与 emulator-5554 两种形式）"""
    serials = []
    try:
        p = int(port)
    except (TypeError, ValueError):
        return [f'{ip}:{port}']

    def _add(s):
        if s and s not in serials:
            serials.append(s)

    if 5554 <= p <= 5682:
        if p % 2 == 1:
            # 5555 -> 优先 127.0.0.1:5555，同时兼容本地 emulator-5554
            _add(f'{ip}:{p}')
            _add(f'emulator-{p - 1}')
        else:
            # 5554 -> 优先 emulator-5554，同时兼容 127.0.0.1:5555
            _add(f'emulator-{p}')
            _add(f'{ip}:{p + 1}')
    else:
        _add(f'{ip}:{p}')
    return serials


# ---------- 3. 通用窗口直采工具与 ADB 辅助 ----------

_EMU_TITLE_KEYWORDS = (
    'mumu', '雷电', 'ldplayer', '蓝叠', 'bluestacks', '夜神', 'nox',
    '逍遥', 'memu', '手游助手', 'gameloop', '三国杀',
)
_RENDER_CLASS_HINTS = (
    'nemudisplay', 'renderwindow', 'therender', 'subwin', 'qt5156qwindowicon',
    'qt5qwindowicon', 'bluestacksapp', 'screenboardclassname', 'opengl',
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
        tb = ctypes.create_unicode_buffer(128)
        u32.GetWindowTextW(ch, tb, 128)
        txt_low = tb.value.lower()
        area = r.right * r.bottom
        # 优先匹配常见渲染控件类或标题（如雷电的 RenderWindow / TheRender）且宽高比接近横屏（1.3~2.3）
        ratio = r.right / max(1, r.bottom)
        bonus = 2.0 if any(h in cls_low or h in txt_low for h in _RENDER_CLASS_HINTS) else 1.0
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


SRCCOPY = 0x00CC0020


class _WindowGrabber:
    """复用 GDI DC 与 CreateDIBSection 的高速窗口抓取器（优先 BitBlt，黑屏自动回退 PrintWindow）。

    相比每帧重新 CreateCompatibleBitmap + PrintWindow + GetDIBits：
    在 2560x1440 雷电窗口上可将单帧耗时从 ~180ms（5fps）降到 ~10~25ms（25~30fps）。
    """

    def __init__(self, hwnd):
        self.hwnd = hwnd
        self.u32 = ctypes.WinDLL('user32', use_last_error=True)
        self.gdi32 = ctypes.WinDLL('gdi32', use_last_error=True)
        self.u32.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
        self.u32.GetWindowDC.argtypes = [wt.HWND]
        self.u32.GetWindowDC.restype = wt.HDC
        self.u32.GetDC.argtypes = [wt.HWND]
        self.u32.GetDC.restype = wt.HDC
        self.u32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
        self.u32.PrintWindow.argtypes = [wt.HWND, wt.HDC, wt.UINT]
        self.u32.PrintWindow.restype = wt.BOOL
        self.gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
        self.gdi32.CreateCompatibleDC.restype = wt.HDC
        self.gdi32.CreateDIBSection.argtypes = [
            wt.HDC, ctypes.POINTER(_BITMAPINFO), wt.UINT,
            ctypes.POINTER(ctypes.c_void_p), wt.HANDLE, wt.DWORD,
        ]
        self.gdi32.CreateDIBSection.restype = wt.HBITMAP
        self.gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
        self.gdi32.SelectObject.restype = wt.HGDIOBJ
        self.gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
        self.gdi32.DeleteDC.argtypes = [wt.HDC]
        self.gdi32.BitBlt.argtypes = [
            wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wt.HDC, ctypes.c_int, ctypes.c_int, wt.DWORD,
        ]
        self.gdi32.BitBlt.restype = wt.BOOL

        self._w = 0
        self._h = 0
        self._memdc = None
        self._hbmp = None
        self._old_obj = None
        self._bits = None
        self._use_bitblt = True

    def _release_dib(self):
        if self._memdc:
            if self._old_obj:
                try:
                    self.gdi32.SelectObject(self._memdc, self._old_obj)
                except Exception:
                    pass
                self._old_obj = None
            if self._hbmp:
                try:
                    self.gdi32.DeleteObject(self._hbmp)
                except Exception:
                    pass
                self._hbmp = None
            try:
                self.gdi32.DeleteDC(self._memdc)
            except Exception:
                pass
            self._memdc = None
        self._bits = None
        self._w = self._h = 0

    def _ensure_dib(self, ref_dc, w, h):
        if self._memdc and self._w == w and self._h == h and self._bits:
            return True
        self._release_dib()
        memdc = self.gdi32.CreateCompatibleDC(ref_dc)
        if not memdc:
            return False
        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h  # top-down BGRA
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0  # BI_RGB
        bits = ctypes.c_void_p()
        hbmp = self.gdi32.CreateDIBSection(memdc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
        if not hbmp or not bits.value:
            self.gdi32.DeleteDC(memdc)
            return False
        old = self.gdi32.SelectObject(memdc, hbmp)
        self._memdc = memdc
        self._hbmp = hbmp
        self._old_obj = old
        self._bits = bits
        self._w = w
        self._h = h
        return True

    def _view_bgr(self, w, h):
        raw = (ctypes.c_ubyte * (w * h * 4)).from_address(self._bits.value)
        arr = np.frombuffer(raw, dtype=np.uint8).reshape((h, w, 4))
        if w > 960:
            nh = max(1, int(round(h * 800.0 / w)))
            # INTER_LINEAR 在 2560x1440 下比 INTER_AREA 快约 4 倍，足够精准
            return cv2.resize(arr[:, :, :3], (800, nh), interpolation=cv2.INTER_LINEAR)
        return arr[:, :, :3].copy()

    def _try_bitblt(self, w, h):
        cdc = self.u32.GetDC(self.hwnd)
        if not cdc:
            return None
        try:
            if not self._ensure_dib(cdc, w, h):
                return None
            if not self.gdi32.BitBlt(self._memdc, 0, 0, w, h, cdc, 0, 0, SRCCOPY):
                return None
            return self._view_bgr(w, h)
        finally:
            self.u32.ReleaseDC(self.hwnd, cdc)

    def _try_printwindow(self, w, h):
        wdc = self.u32.GetWindowDC(self.hwnd)
        if not wdc:
            return None
        try:
            if not self._ensure_dib(wdc, w, h):
                return None
            ok = self.u32.PrintWindow(self.hwnd, self._memdc, 3)
            if not ok:
                ok = self.u32.PrintWindow(self.hwnd, self._memdc, 2)
            if not ok:
                return None
            return self._view_bgr(w, h)
        finally:
            self.u32.ReleaseDC(self.hwnd, wdc)

    def grab(self):
        r = wt.RECT()
        if not self.u32.GetClientRect(self.hwnd, ctypes.byref(r)):
            return None
        w, h = int(r.right), int(r.bottom)
        if w <= 0 or h <= 0:
            return None

        if self._use_bitblt:
            bgr = self._try_bitblt(w, h)
            if bgr is not None and float(bgr[::8, ::8].mean()) >= 1.0:
                return bgr
            # BitBlt 黑屏时自动回退 PrintWindow
            bgr2 = self._try_printwindow(w, h)
            if bgr2 is not None and float(bgr2[::8, ::8].mean()) >= 1.0:
                self._use_bitblt = False
                return bgr2
            return bgr
        else:
            bgr = self._try_printwindow(w, h)
            if bgr is not None and float(bgr[::8, ::8].mean()) >= 1.0:
                return bgr
            bgr2 = self._try_bitblt(w, h)
            if bgr2 is not None and float(bgr2[::8, ::8].mean()) >= 1.0:
                self._use_bitblt = True
                return bgr2
            return bgr

    def close(self):
        self._release_dib()


def _grab_hwnd_bgr(hwnd, allow_bitblt=True):
    """一次性抓取窗口客户区 BGR 图像（兼容旧调用）"""
    grabber = _WindowGrabber(hwnd)
    grabber._use_bitblt = bool(allow_bitblt)
    try:
        return grabber.grab()
    finally:
        grabber.close()


def _parse_wm_size(output, fallback_res):
    """解析 `adb shell wm size` 输出并按采集画面的横竖屏方向对齐"""
    if not output:
        return fallback_res
    w = h = None
    # 优先取 Override size，其次 Physical size
    for label in ('Override size', 'Physical size'):
        m = re.search(rf'{label}:\s*(\d+)\s*x\s*(\d+)', output, re.IGNORECASE)
        if m:
            w, h = int(m.group(1)), int(m.group(2))
            break
    if w is None or h is None or w <= 0 or h <= 0:
        return fallback_res
    if fallback_res and fallback_res[0] >= fallback_res[1]:
        return (max(w, h), min(w, h))
    if fallback_res and fallback_res[0] < fallback_res[1]:
        return (min(w, h), max(w, h))
    return (w, h)


def _query_adb_screen_size(device, fallback_res):
    """查询安卓设备当前逻辑分辨率（供 ADB input 坐标缩放使用）"""
    try:
        out = device.shell('wm size')
        return _parse_wm_size(out, fallback_res)
    except Exception:
        return fallback_res


def _find_online_device(candidates):
    """在当前 adb.device_list() 中查找匹配候选序列号的在线设备"""
    try:
        devices = adb.device_list()
    except Exception:
        return None, None
    by_serial = {}
    for d in devices:
        try:
            sn = d.get_serialno()
        except Exception:
            sn = getattr(d, 'serial', '')
        if sn:
            by_serial[sn] = d
    for cand in candidates:
        if cand in by_serial:
            return by_serial[cand], cand
    return None, None


def _connect_adb_device(ip, port, timeout=15, prefer_serials=None):
    """连接 ADB 设备，自动兼容雷电 emulator-5554 与标准 ip:port 两种形态。

    返回 (AdbDevice, 实际使用的序列号)。
    """
    candidates = []
    for s in list(prefer_serials or []) + _ldplayer_candidate_serials(ip, port):
        if s and s not in candidates:
            candidates.append(s)

    # 1) 优先直接复用已经在线的设备（雷电本地 ADB 的 emulator-5554 无需也不可 disconnect）
    dev, serial = _find_online_device(candidates)
    if dev is not None:
        return dev, serial

    # 2) 对 ip:port 形式的候选地址执行 adb connect
    tcp_targets = [c for c in candidates if ':' in c]
    last_err = None
    for target in tcp_targets:
        try:
            adb.connect(target)
        except AdbError as e:
            last_err = e

    start = time.perf_counter()
    while time.perf_counter() - start <= timeout:
        dev, serial = _find_online_device(candidates)
        if dev is not None:
            return dev, serial
        time.sleep(0.3)

    if last_err is not None:
        raise ConnectionError(f'无法连接模拟器 {ip}:{port}，请检查端口与模拟器 ADB 设置 ({last_err})')
    raise ConnectionError(
        f'模拟器连接出错: 未找到设备（已尝试 {", ".join(candidates)}），请确认模拟器已启动并开启 ADB 调试'
    )


class _BaseWindowCaptureBackend:
    """窗口直采公共基类：PrintWindow/BitBlt 抓图 + 坐标缩放校正的 scrcpy/ADB 触控"""

    name = 'window'
    label = '窗口直采'
    default_hook_latency = 0.055

    def __init__(self, settings, hwnd, title, adb_ip, adb_port, prefer_serials=None, extra_info='', device_resolution=None):
        self._ip = adb_ip
        self._port = int(adb_port)
        self._adb_serial = None
        self.cap_fps = max(10, min(120, int(settings.get('cap_fps', 30))))
        self._hwnd = hwnd
        self._title = title
        self._grabber = _WindowGrabber(self._hwnd)
        probe = self._grabber.grab()
        if probe is None or float(probe.mean()) < 1.0:
            self._grabber.close()
            raise RuntimeError(f'窗口直采探测黑屏（{self._title}），将自动切换其他采集方式')
        self.resolution = (probe.shape[1], probe.shape[0])
        self._device, self._adb_serial = _connect_adb_device(self._ip, self._port, prefer_serials=prefer_serials)
        if device_resolution and device_resolution[0] > 0 and device_resolution[1] > 0:
            self.device_resolution = (int(device_resolution[0]), int(device_resolution[1]))
        else:
            self.device_resolution = _query_adb_screen_size(self._device, self.resolution)

        # 触控优先复用 scrcpy 低延迟通道（max_width=800 保持 1px 精度、1fps 极低码率几乎零开销），
        # 并通过 _ScaledControl 将采集帧坐标精确映射到触控坐标系
        self._scrcpy_ctl = None
        ctl_mode = 'ADB input'
        try:
            sc = scrcpy.Client(device=self._device, max_width=800, bitrate=100_000, max_fps=1)
            sc.start(True, True)
            self._scrcpy_ctl = sc
            ctrl = _ScaledControl(sc.control, self.resolution, lambda: sc.resolution or self.resolution)
            ctl_mode = f'scrcpy 触控 {sc.resolution[0]}x{sc.resolution[1]}' if sc.resolution else 'scrcpy 触控'
        except Exception:
            dev_res = self.device_resolution or _query_adb_screen_size(self._device, self.resolution)
            raw_ctrl = _AdbInputControl(self._device, dev_res)
            ctrl = _ScaledControl(raw_ctrl, self.resolution, dev_res)
            ctl_mode = f'ADB 触控 {dev_res[0]}x{dev_res[1]}'

        self.client = _BackendClient(ctrl, self.name, self.default_hook_latency)
        self.client.resolution = self.resolution
        self._callbacks = []
        self._cb_lock = threading.Lock()
        self._running = True
        info = f'{extra_info}，' if extra_info else ''
        if self.device_resolution and self.device_resolution != self.resolution:
            size_desc = f'模拟器 {self.device_resolution[0]}x{self.device_resolution[1]}（识别缩放 {self.resolution[0]}x{self.resolution[1]}）'
        else:
            size_desc = f'画面 {self.resolution[0]}x{self.resolution[1]}'
        grab_mode = 'BitBlt' if self._grabber._use_bitblt else 'PrintWindow'
        print(
            f'已通过{self.label}连接（{self._title}，{info}{size_desc}，'
            f'{grab_mode}，{ctl_mode}，ADB {self._adb_serial}，目标 {self.cap_fps} fps）'
        )
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self):
        winmm = None
        if os.name == 'nt':
            try:
                winmm = ctypes.WinDLL('winmm')
                winmm.timeBeginPeriod(1)
            except Exception:
                winmm = None
        interval = 1.0 / self.cap_fps
        next_t = time.perf_counter()
        try:
            while self._running:
                frame = self._grabber.grab()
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
        finally:
            if winmm is not None:
                try:
                    winmm.timeEndPeriod(1)
                except Exception:
                    pass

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
        if getattr(self, '_grabber', None) is not None:
            try:
                self._grabber.close()
            except Exception:
                pass
        if self._scrcpy_ctl is not None:
            try:
                self._scrcpy_ctl.stop()
            except Exception:
                pass
            self._scrcpy_ctl = None
        if self._adb_serial and ':' in self._adb_serial:
            try:
                adb.disconnect(self._adb_serial)
            except Exception:
                pass


class LDPlayerBackend(_BaseWindowCaptureBackend):
    """雷电模拟器（4 / 5 / 9）专享直采：ldconsole 精准定位实例与渲染句柄，支持多开"""

    name = 'ldplayer'
    label = '雷电模拟器直采'
    default_hook_latency = 0.080

    def __init__(self, settings):
        if os.name != 'nt':
            raise RuntimeError('雷电模拟器直采仅支持 Windows')
        port = int(settings['port'])
        roots = _find_ldplayer_roots()
        if not roots:
            raise RuntimeError('未检测到本机雷电模拟器安装目录')

        chosen = None
        for root in roots:
            console = _locate_ldconsole(root)
            if not console:
                continue
            insts = _query_ldplayer_instances(console)
            inst = _choose_ldplayer_instance(insts, port)
            if inst is not None:
                chosen = inst
                break

        if chosen is None:
            raise RuntimeError(f'未找到匹配端口 {port} 的运行中雷电实例（雷电默认 5555，多开 5557/5559…）')

        u32 = ctypes.WinDLL('user32', use_last_error=True)
        u32.IsIconic.argtypes = [wt.HWND]
        top_hwnd = int(chosen.get('top_hwnd') or 0)
        bind_hwnd = int(chosen.get('bind_hwnd') or 0)
        if top_hwnd and u32.IsIconic(top_hwnd):
            raise RuntimeError(f'雷电实例 #{chosen["index"]}（{chosen["title"]}）当前已最小化，将尝试切换 scrcpy')
        if not bind_hwnd:
            raise RuntimeError(f'雷电实例 #{chosen["index"]} 未就绪（无有效渲染窗口句柄 bind_hwnd）')
        target_hwnd = bind_hwnd

        prefer = [chosen['emulator_serial'], f'{settings["ip"]}:{chosen["adb_port"]}']
        dev_res = (chosen['width'], chosen['height']) if chosen.get('width') and chosen.get('height') else None
        super().__init__(
            settings=settings,
            hwnd=target_hwnd,
            title=chosen['title'] or f'雷电模拟器 #{chosen["index"]}',
            adb_ip=settings['ip'],
            adb_port=chosen['adb_port'],
            prefer_serials=prefer,
            extra_info=f'实例 #{chosen["index"]}',
            device_resolution=dev_res,
        )


class WindowCaptureBackend(_BaseWindowCaptureBackend):
    """通用窗口直采（PrintWindow / BitBlt）+ 缩放校正触控，兼容蓝叠/夜神/逍遥/雷电/MuMu"""

    name = 'window'
    label = '窗口直采'
    default_hook_latency = 0.055

    def __init__(self, settings):
        if os.name != 'nt':
            raise RuntimeError('窗口直采仅支持 Windows')
        hwnd, title = _find_emulator_render_hwnd()
        if not hwnd:
            raise RuntimeError('未找到可见的模拟器窗口（请勿最小化模拟器）')
        super().__init__(
            settings=settings,
            hwnd=hwnd,
            title=title,
            adb_ip=settings['ip'],
            adb_port=int(settings['port']),
        )


# ---------- 4. scrcpy 优化兜底后端 ----------

class ScrcpyBackend:
    """ADB + scrcpy 视频流（限宽 800、码率 2.5Mbps 减负），支持雷电最小化与真机"""

    name = 'scrcpy'
    label = 'scrcpy 视频流'
    default_hook_latency = 0.095

    def __init__(self, settings):
        self.ip = settings['ip']
        self.port = int(settings['port'])
        self.target = f'{self.ip}:{self.port}'
        self._adb_serial = None
        self.device_resolution = None
        self.client = None
        self.device = None
        print('等待模拟器连接（scrcpy）')
        try:
            self.device, self._adb_serial = _connect_adb_device(self.ip, self.port, timeout=20)
            self.client = scrcpy.Client(
                device=self.device,
                max_width=800,
                bitrate=2_500_000,
                max_fps=int(settings.get('cap_fps', 30)),
            )
            self.client.backend = self.name
            self.client.default_hook_latency = self.default_hook_latency
            self.client.start(True, True)
            self.device_resolution = _query_adb_screen_size(self.device, self.client.resolution)
            print(f'已通过 scrcpy 连接（{self._adb_serial}，限宽 800，目标 {settings.get("cap_fps", 30)} fps）')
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
        if self._adb_serial and ':' in self._adb_serial:
            try:
                adb.disconnect(self._adb_serial)
            except Exception:
                pass


def discover_emulators():
    """扫描本机正在运行的 MuMu 与雷电模拟器实例，返回可直接填入设置的列表。"""
    found = []
    seen = set()

    if os.name != 'nt':
        return found

    # 1) 扫描 MuMu 12 / Nx
    for root in _find_mumu_roots():
        _, mgr = _locate_mumu_dll_and_manager(root)
        if not mgr:
            continue
        for it in _query_mumu_instances(mgr):
            if not it.get('is_android_started'):
                continue
            try:
                idx = int(it.get('index', 0))
            except (TypeError, ValueError):
                idx = 0
            try:
                port = int(it.get('adb_port') or (16384 + 32 * idx))
            except (TypeError, ValueError):
                port = 16384 + 32 * idx
            key = ('mumu_ipc', idx, port)
            if key in seen:
                continue
            seen.add(key)
            w = it.get('width') or it.get('resolution_width')
            h = it.get('height') or it.get('resolution_height')
            res = f'{w}x{h}' if w and h else ''
            found.append({
                'capture_mode': 'mumu_ipc',
                'type_label': 'MuMu',
                'index': idx,
                'name': str(it.get('name') or f'MuMu 模拟器 #{idx}'),
                'port': port,
                'resolution': res,
            })

    # 2) 扫描雷电 4 / 5 / 9
    for root in _find_ldplayer_roots():
        console = _locate_ldconsole(root)
        if not console:
            continue
        for it in _query_ldplayer_instances(console):
            if not it.get('is_android_started'):
                continue
            idx = int(it['index'])
            port = int(it['adb_port'])
            key = ('ldplayer', idx, port)
            if key in seen:
                continue
            seen.add(key)
            w, h = it.get('width'), it.get('height')
            res = f'{w}x{h}' if w and h else ''
            found.append({
                'capture_mode': 'ldplayer',
                'type_label': '雷电',
                'index': idx,
                'name': str(it.get('title') or f'雷电模拟器 #{idx}'),
                'port': port,
                'resolution': res,
            })

    return found

