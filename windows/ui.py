# -*- coding: utf-8 -*-
"""应用核心 + 本地 HTTP 接口。

界面（web/ 目录下的静态页面）通过 http://127.0.0.1:<随机端口>/?t=<令牌> 访问，所有 /api/ 请求都要带
X-Token 请求头，并且只监听本机回环地址。同一个页面既可以用 pywebview 包成桌面窗口，也可以在浏览器里打开。
"""
import collections
import copy
import io
import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import cv2

import config
from backends import discover_emulators
from bamboo_daily import BambooDailyRunner, TASKS
from capture import Capture
from cv_utils import get_path
from exit import EscMonitor
from fish import Fish
from manual import APP_NAME, APP_VERSION, MANUAL
from runner import FishingRunner, zhuchou
from tension import AdaptiveCeiling

STATIC_FILES = {
    '/': ('index.html', 'text/html; charset=utf-8'),
    '/index.html': ('index.html', 'text/html; charset=utf-8'),
    '/app.css': ('app.css', 'text/css; charset=utf-8'),
    '/app.js': ('app.js', 'application/javascript; charset=utf-8'),
}


FINISH_MESSAGES = {
    'bamboo_done': ('finished', '竹筹每日任务已完成'),
    'bamboo_partial': ('finished', '竹筹每日任务已结束（部分未完成，详见日志）'),
    'no_bait': ('finished', '鱼饵不足：请在游戏弹出的鱼饵列表里选好鱼饵后再开始'),
    'no_fish': ('finished', '钓鱼已完成（连续两竿没有鱼上钩）'),
    'no_fish_converted': ('finished', '钓鱼已完成，竹筹已兑换'),
    'stopped': ('idle', '已停止'),
    'preview_stopped': ('idle', '已断开预览'),
    'error': ('error', ''),
}


class _Tee(io.TextIOBase):
    """把 print 输出同时送到界面日志和原来的流（打包成无控制台程序时原来的流可能不存在）"""

    def __init__(self, app, original, src):
        super().__init__()
        self._app, self._original, self._src, self._buf = app, original, src, ''
        self._lock = threading.Lock()

    def writable(self):
        return True

    def write(self, s):
        with self._lock:
            self._buf += s
            while '\n' in self._buf:
                line, self._buf = self._buf.split('\n', 1)
                if line.strip():
                    self._app.log(line.rstrip(), self._src)
            if self._original is not None:
                try:
                    self._original.write(s)
                except Exception:  # noqa: BLE001
                    pass
        return len(s)

    def flush(self):
        if self._original is not None:
            try:
                self._original.flush()
            except Exception:  # noqa: BLE001
                pass


class FrameBuffer:
    """竹筹只缓存最新一帧，不启动钓鱼识别线程。"""

    def __init__(self, settings):
        self.settings = settings
        self.image = None
        self.image_lock = threading.RLock()
        self.frame_version = 0
        self.frame_time = 0.0

    def update_frame(self, frame):
        if frame is None or not frame.size:
            return
        with self.image_lock:
            if self.image is None:
                self.settings['region'] = frame.shape[1], frame.shape[0]
            self.image = frame
            self.frame_version += 1
            self.frame_time = time.perf_counter()

    def snapshot_frame(self):
        with self.image_lock:
            return self.image.copy() if self.image is not None else None, self.frame_version, self.frame_time

    def stop(self):
        pass


class Session(threading.Thread):
    """一次连接：kind='preview' 只采集画面，其余会话执行对应任务"""

    def __init__(self, app, settings, kind):
        super().__init__(daemon=True)
        self.app, self.settings, self.kind = app, copy.deepcopy(settings), kind
        self.stop_event = threading.Event()
        self.ready = threading.Event()
        self.runner = None
        self.fish = None
        self.cap = None
        self.esc_monitor = None
        self.reason = None
        self.error = None

    def request_stop(self):
        self.stop_event.set()
        if self.runner is not None:
            self.runner.stop()

    def _on_esc(self):
        self.app.log('检测到 ESC，正在停止…', 'warn')
        self.request_stop()

    def _on_cast_end(self, stats):
        self.app.count_cast(stats)

    def run(self):
        app, settings = self.app, self.settings
        try:
            if self.kind in ('fishing', 'bamboo_daily'):
                self.esc_monitor = EscMonitor(settings, on_trigger=self._on_esc)
                self.esc_monitor.start()
            fish = FrameBuffer(settings) if self.kind == 'bamboo_daily' else Fish(settings)
            self.fish = fish
            if self.stop_event.is_set():
                self.reason = 'preview_stopped' if self.kind == 'preview' else 'stopped'
                return
            cap = Capture(settings)
            self.cap = cap
            cap.bind_callback(fish.update_frame)
            start = time.perf_counter()
            while 'region' not in settings and time.perf_counter() - start < 10 and not self.stop_event.is_set():
                time.sleep(0.25)
            if self.stop_event.is_set():
                self.reason = 'preview_stopped' if self.kind == 'preview' else 'stopped'
                return
            if 'region' not in settings:
                raise RuntimeError('已连接但没有收到画面，请确认模拟器分辨率为 800x450')
            with app.lock:
                app.fish, app.cap = fish, cap
                if app.status != 'stopping':
                    if self.kind == 'preview':
                        app.set_status('preview', '实时预览中（只采集画面，不会点击游戏）')
                    else:
                        app.set_status('running', '')
            if self.kind == 'preview':
                self.ready.set()
                self.stop_event.wait()
                self.reason = 'preview_stopped'
            else:
                if self.kind == 'bamboo_daily':
                    self.runner = BambooDailyRunner(settings, cap.get_client(), fish, log=app.log)
                else:
                    self.runner = FishingRunner(settings, cap.get_client(), fish, log=app.log, on_cast_end=self._on_cast_end)
                self.ready.set()
                if self.stop_event.is_set():
                    self.runner.stop()
                self.reason = self.runner.run()
                if self.reason == 'no_fish' and settings['conversion']:
                    zhuchou(settings, self.runner.work)
                    self.reason = 'no_fish_converted'
        except Exception as e:  # noqa: BLE001
            self.error = str(e) or repr(e)
            app.log(f'出错：{self.error}', 'err')
            self.reason = 'error'
        finally:
            self.ready.set()
            self._teardown()

    def _teardown(self):
        try:
            if self.esc_monitor is not None:
                self.esc_monitor.stop()
                self.esc_monitor = None
        except Exception as e:  # noqa: BLE001
            self.app.log(f'停止 ESC 监听时出错：{e}', 'err')
        try:
            if self.fish is not None:
                self.fish.stop()
        except Exception as e:  # noqa: BLE001
            self.app.log(f'停止识别线程时出错：{e}', 'err')
        try:
            if self.cap is not None:
                self.cap.quit()
        except Exception as e:  # noqa: BLE001
            self.app.log(f'断开模拟器时出错：{e}', 'err')
        reason = self.reason
        if reason == 'error' and self.stop_event.is_set():
            reason = 'stopped'                 # 用户主动停止时，连接失败不算出错
        status, message = FINISH_MESSAGES.get(reason, ('finished', ''))
        if reason == 'error':
            message = self.error
        with self.app.lock:
            if self.app.session is not self:
                return
            if self.kind == 'bamboo_daily' and self.runner:
                self.app.last_bamboo = self.runner.snapshot()
            self.app.fish = self.app.cap = None
            self.app._preview_cache = (0.0, None)
            self.app.set_status(status, message)
        self.app.log(f'—— 本轮结束（{self.reason}）——', 'sys')


class FishingApp:
    def __init__(self, log_file=None):
        self.lock = threading.RLock()
        self.token = secrets.token_urlsafe(16)
        self.status = 'idle'
        self.message = ''
        self.settings = config.default_settings()
        self.counters = {'casts': 0, 'caught': 0, 'broke': 0, 'missed': 0}
        self.session = None
        self.last_bamboo = None
        self.fish = None
        self.cap = None
        self.server = None
        self.port = None
        self.closed = threading.Event()
        self.on_quit = None
        self._log_seq = 0
        self._stop_seq = 0
        self._logs = collections.deque(maxlen=2000)
        self._preview_cache = (0.0, None)
        self._fps = (time.perf_counter(), 0, 0.0)
        self._log_file = open(log_file, 'a', encoding='utf-8') if log_file else None
        data, _ = config.read()
        if data and data.get('load_save', True):
            self.settings = data

    # ---------- 日志 ----------
    def log(self, text, src='app'):
        text = str(text)
        with self.lock:
            self._log_seq += 1
            self._logs.append((self._log_seq, time.strftime('%H:%M:%S'), text, src))
            if self._log_file is not None:
                try:
                    self._log_file.write(f'{time.strftime("%Y-%m-%d %H:%M:%S")} [{src}] {text}\n')
                    self._log_file.flush()
                except Exception:  # noqa: BLE001
                    pass

    def install_log_tee(self):
        sys.stdout = _Tee(self, sys.__stdout__, 'sys')
        sys.stderr = _Tee(self, sys.__stderr__, 'err')

    def logs_since(self, since):
        with self.lock:
            return [l for l in self._logs if l[0] > since]

    def set_status(self, status, message=''):
        with self.lock:
            self.status = status
            self.message = message

    def count_cast(self, stats):
        with self.lock:
            self.counters['casts'] += 1
            outcome = stats.get('outcome')
            if outcome == 'caught':
                self.counters['caught'] += 1
            elif outcome == 'broke':
                self.counters['broke'] += 1
            elif outcome == 'missed':
                self.counters['missed'] += 1
            adaptive = stats.get('adaptive')
            if adaptive:
                self.settings['adaptive'] = dict(adaptive)
                if os.path.exists(config.config_path()) or self.settings.get('load_save'):
                    try:
                        config.write(self.settings)
                    except Exception as e:  # noqa: BLE001
                        self.log(f'保存配置时出错：{e}', 'err')

    # ---------- 会话 ----------
    def start(self, settings, kind):
        with self.lock:
            stop_seq = self._stop_seq
            preview = self.session if self.status == 'preview' else None
        if preview:
            self.stop('preview', preview)
            preview.join(6)
        with self.lock:
            if self._stop_seq != stop_seq:
                raise RuntimeError('已取消启动')
            if preview and preview.is_alive():
                raise RuntimeError('预览尚未退出，请稍后重试')
            if (self.status in ('connecting', 'running', 'stopping', 'preview')
                    or self.session and self.session.is_alive()):
                raise RuntimeError('正在运行中，请先停止')
            if kind == 'bamboo_daily':
                merged = self._merged_settings(settings)
                if not any(merged['bamboo_'+k] for k, _ in TASKS):
                    raise ValueError('请至少开启一项竹筹任务或领奖')
                session_settings = config.sanitize({
                    k: v for k, v in merged.items()
                    if k in ('port', 'capture_mode') or k.startswith('bamboo_') or k in (settings or {})
                })
            else:
                merged = config.sanitize(settings)
                if 'adaptive' not in merged and isinstance(self.settings.get('adaptive'), dict):
                    merged['adaptive'] = dict(self.settings['adaptive'])
                session_settings = merged
            self.settings = merged
            if kind == 'fishing':
                self.counters = {'casts': 0, 'caught': 0, 'broke': 0, 'missed': 0}
            elif kind == 'bamboo_daily':
                self.last_bamboo = None
            self._fps = (time.perf_counter(), 0, 0.0)
            self._preview_cache = (0.0, None)
            session = self.session = Session(self, session_settings, kind)
            self.set_status('connecting', '正在连接模拟器（仅预览）…' if kind == 'preview' else '正在连接模拟器…')
            self.log({'preview': '测试连接（仅预览）', 'fishing': '开始钓鱼', 'bamboo_daily': '开始竹筹每日任务'}[kind])
            session.start()
            return session

    def test_connection(self, settings, timeout=25.0):
        session = self.start(settings, 'preview')
        if not session.ready.wait(timeout):
            self.stop('preview', session)
            return {'ok': False, 'error': '连接超时'}
        if session.stop_event.is_set():
            return {'ok': False, 'error': '已取消连接', 'cancelled': True}
        if session.error:
            return {'ok': False, 'error': session.error}
        region = session.settings.get('region') or (None, None)
        dev_res = session.cap.device_resolution or region
        if dev_res and region and tuple(dev_res) != tuple(region):
            self.log(f'连接成功，模拟器 {dev_res[0]}x{dev_res[1]}（识别画面 {region[0]}x{region[1]}）')
        else:
            self.log(f'连接成功，画面 {region[0]}x{region[1]}')
        return {'ok': True, 'resolution': list(dev_res), 'capture_resolution': list(region)}

    def scan_emulators(self):
        items = discover_emulators()
        return {'ok': True, 'emulators': items}

    def stop(self, kind=None, expected=None):
        with self.lock:
            if expected is None:
                self._stop_seq += 1
            s = self.session
            if (s and s.is_alive() and (expected is None or expected is s)
                    and (kind is None or s.kind == kind) and self.status in ('connecting', 'running', 'preview')):
                self.set_status('stopping', '正在停止…')
            else:
                return True
        s.request_stop()
        return True

    def shutdown(self, wait_timeout=0.0):
        self.stop()
        s = self.session
        if wait_timeout and s is not None and s.is_alive():
            s.join(timeout=wait_timeout)
        self.closed.set()

    def request_quit(self):
        self.shutdown(wait_timeout=1.0)
        cb = self.on_quit
        if callable(cb):
            try:
                cb()
            except Exception:  # noqa: BLE001
                pass

    # ---------- 状态 ----------
    def state(self):
        with self.lock:
            fish, session = self.fish, self.session
            region = session.settings.get('region') if session and session.is_alive() else None
            st = {
                'bamboo': self.last_bamboo,
                'app_name': APP_NAME,
                'active_task': (session.kind if session is not None and session.is_alive()
                                and session.kind != 'preview' else None),
                'status': self.status, 'message': self.message, 'version': APP_VERSION,
                'port': self.settings.get('port'), 'connected': self.fish is not None and region is not None,
                'backend': self.cap.backend_label if self.cap is not None else '',
                'perf_mode': bool(self.settings.get('perf_mode', False)),
                'region': list(region or (0, 0)),
                'device_region': list((self.cap.device_resolution if self.cap is not None and self.cap.device_resolution else None)
                                      or region or (0, 0)),
                'preview': self.fish is not None,
                'tension': None, 'burst': None, 'pred': None, 'clicks': 0, 'fps': 0.0,
                'fishing': False, 'kill': False, 'pointer': None, 'marker': None,
                'ceiling': 0.0, 'burst_force': float(self.settings.get('burst_force', 0.8)),
                'calibrated': False, 'model': {}, 'phase': ['idle', '未开始'], 'casts': 0,
            }
            st.update(self.counters)
        if st['active_task'] == 'bamboo_daily' and session.runner:
            st['bamboo'] = session.runner.snapshot()
            st['phase'] = st['bamboo']['phase']
        if session and session.kind == 'fishing' and session.runner:
            runner = session.runner
            ctl = runner.ctl
            st['phase'] = list(runner.phase)
            st['ceiling'] = round(float(runner.tuner.ceiling), 3)
            st['clicks'] = ctl.n_clicks
            st['model'] = ctl.model()
            st['calibrated'] = ctl.n_gain > 0 and ctl.n_lat > 0
            if ctl.frames:
                st['pred'] = round(max(0.0, float(ctl.predict(time.perf_counter()))), 3)
        else:
            adaptive = self.settings.get('adaptive') if isinstance(self.settings.get('adaptive'), dict) else None
            nominal = float(self.settings.get('progress_tracking', 0.85))
            if self.settings.get('auto_tune', True):
                saved = adaptive.get('ceiling') if adaptive else None
                st['ceiling'] = round(float(AdaptiveCeiling(nominal, saved).ceiling), 3)
            else:
                st['ceiling'] = round(min(max(nominal, AdaptiveCeiling.FLOOR), 0.95), 3)
            st['model'] = {k: adaptive.get(k) for k in ('g', 'd', 'L')} if adaptive else {}
            st['calibrated'] = bool(adaptive and 'L' in adaptive)
        if isinstance(fish, Fish) and region:
            snap = fish.snapshot()
            st['fishing'] = bool(snap['start_fish'])
            # 只有遛鱼中（左上角有沙漏）时才有张力条，其它画面不显示读数
            st['tension'] = round(float(snap['force']), 3) if st['fishing'] else None
            st['burst'] = round(float(snap['cy_progress']), 3) if st['fishing'] else None
            st['kill'] = bool(snap['start_kill'])
            st['pointer'] = None if snap['hook_pointer'] is None else round(float(snap['hook_pointer']), 1)
            st['marker'] = None if snap['marker'] is None else round(float(snap['marker']), 3)
        if fish is not None:
            t, v, fps = self._fps
            version = fish.frame_version
            if v > version:                       # 换了新的会话：重新统计
                t, v, fps = time.perf_counter(), version, 0.0
            if t > 0 and version > v:
                now = time.perf_counter()
                inst = (version - v) / max(1e-6, now - t)
                fps = inst if fps == 0.0 else 0.65 * fps + 0.35 * inst
                self._fps = (now, version, fps)
            st['fps'] = round(fps, 1)
        return st

    def preview_jpeg(self):
        """最新一帧画面，叠加张力条 / 爆发进度 / 斩杀区 / 爆发点 / 提竿量条的识别框"""
        if self.status == 'running' and self.settings.get('perf_mode'):
            return None
        now = time.perf_counter()
        cached = self._preview_cache[1]
        if cached is not None and now - self._preview_cache[0] < 0.08:
            return cached
        with self.lock:
            fish, session = self.fish, self.session
        region = session.settings.get('region') if session else None
        if not region or fish is None or fish.image is None:
            return None
        with fish.image_lock:
            vis = fish.image.copy()
        snap = fish.snapshot() if hasattr(fish, 'snapshot') else None
        w, h = region
        try:
            if snap and fish.force_tl is not None:
                for tl, br, color in ((fish.force_tl, fish.force_br, (45, 212, 191)),
                                      (fish.cy_tl, fish.cy_br, (245, 158, 11)),
                                      (fish.kill_tl, fish.kill_br, (248, 113, 113))):
                    cv2.rectangle(vis, tuple(tl), tuple(br), color, 1)
                if snap['marker'] is not None:
                    mx = int(fish.force_tl[0] + snap['marker'] * (fish.force_br[0] - fish.force_tl[0]))
                    cv2.line(vis, (mx, fish.force_tl[1] - 4), (mx, fish.force_br[1] + 4), (56, 189, 248), 2)
                for key, color in (('click', (45, 212, 191)), ('fish', (168, 85, 247))):
                    p = (round(w * session.settings[key][0]), round(h * session.settings[key][1]))
                    cv2.drawMarker(vis, p, color, cv2.MARKER_CROSS, 14, 2)
                if snap['hook_zones']:
                    gx0, gx1 = snap['hook_x'] if snap['hook_x'] else (int(w * 0.31), int(w * 0.35))
                    gx0, gx1 = max(0, gx0 - 10), min(w - 1, gx1 + 10)
                    for (a, b), color in zip(snap['hook_zones'], ((45, 212, 191), (45, 212, 191))):
                        cv2.line(vis, (gx0, int(a)), (gx1, int(a)), color, 2)
                        cv2.line(vis, (gx0, int(b)), (gx1, int(b)), color, 2)
                    if snap['hook_pointer'] is not None:
                        py = int(snap['hook_pointer'])
                        cv2.line(vis, (max(0, gx0 - 6), py), (min(w - 1, gx1 + 6), py), (248, 113, 113), 2)
                if fish.swing_coord is not None:
                    cv2.rectangle(vis, tuple(fish.swing_coord[0]), tuple(fish.swing_coord[1]), (251, 191, 36), 1)
            if snap is None:
                info = session.runner.phase[0] if session.runner else 'connecting'
            elif snap['start_fish']:
                info = f"tension {snap['force']:.2f}   burst {snap['cy_progress']:.2f}"
            elif snap['hook_pointer'] is not None:
                info = 'hook gauge'
            else:
                info = 'idle'
            cv2.putText(vis, f'{info}   {int(self._fps[2])} fps', (12, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.6,
                        (255, 255, 255), 2)
            ok, buf = cv2.imencode('.jpg', vis, [cv2.IMWRITE_JPEG_QUALITY, 80])
            data = buf.tobytes() if ok else None
        except Exception:  # noqa: BLE001
            data = None
        with self.lock:
            if fish is self.fish:
                self._preview_cache = (now, data)
        return data

    # ---------- 设置 ----------
    def settings_payload(self):
        return {'settings': copy.deepcopy(self.settings), 'meta': config.field_meta(),
                'path': config.config_path(), 'exists': os.path.exists(config.config_path())}

    def _merged_settings(self, settings):
        merged = dict(self.settings)
        merged.update(settings or {})
        if 'adaptive' in self.settings:
            updates = (settings or {}).get('adaptive')
            merged['adaptive'] = dict(self.settings['adaptive'])
            if isinstance(updates, dict):
                merged['adaptive'].update(updates)
        return config.sanitize(merged)

    def update_settings(self, settings):
        with self.lock:
            self.settings = self._merged_settings(settings)
            return self.settings_payload()

    def load_settings_file(self):
        data, err = config.read()
        if err:
            return {'ok': False, 'error': err}
        if data is None:
            return {'ok': False, 'error': '配置文件不存在'}
        self.settings = data
        self.log('已读取配置文件')
        return {'ok': True, 'settings': copy.deepcopy(data)}

    def save_settings_file(self, settings, silent=False):
        try:
            with self.lock:
                self.settings = self._merged_settings(settings)
                path = config.write(self.settings)
        except Exception as e:  # noqa: BLE001
            return {'ok': False, 'error': str(e)}
        if not silent:
            self.log(f'配置已保存：{path}')
        return {'ok': True, 'path': path}

    def reset_settings(self):
        self.settings = config.default_settings()
        return copy.deepcopy(self.settings)

    def open_config_dir(self):
        path = config.config_path()
        if os.path.exists(path):
            cmd = f'explorer /select,"{os.path.normpath(path)}"'
        else:
            cmd = f'explorer "{os.path.normpath(os.path.dirname(path))}"'
        subprocess.Popen(cmd)
        return {'ok': True}

    def export_diag(self):
        """导出诊断包（当前原始帧 + 最近提竿量条帧 + 环境与日志），方便排查不同模拟器/画质问题"""
        base = os.environ.get('LOCALAPPDATA') or tempfile.gettempdir()
        folder = os.path.join(base, 'SGSHelper', 'diag_' + time.strftime('%Y%m%d_%H%M%S'))
        os.makedirs(folder, exist_ok=True)
        saved_frames = 0
        fish = self.fish
        if fish is not None:
            with fish.image_lock:
                cur = fish.image.copy() if fish.image is not None else None
            if cur is not None:
                cv2.imencode('.png', cur)[1].tofile(os.path.join(folder, 'current_frame.png'))
                saved_frames += 1
            for i, (_, frm) in enumerate(list(getattr(fish, '_recent_hook_frames', ())), 1):
                cv2.imencode('.png', frm)[1].tofile(os.path.join(folder, f'hook_frame_{i}.png'))
                saved_frames += 1
        with self.lock:
            region = self.session.settings.get('region') if self.session else None
            logs = list(self._logs)
            cap = self.cap
        info = {
            'version': APP_VERSION,
            'time': time.strftime('%Y-%m-%d %H:%M:%S'),
            'status': self.status,
            'backend': cap.backend_label if cap else '',
            'region': list(region or (0, 0)),
            'fps': round(float(self._fps[2]), 1),
            'settings': copy.deepcopy(self.settings),
            'recent_logs': [f'[{t}] {m}' for _, t, m, _ in logs[-80:]],
        }
        with open(os.path.join(folder, 'diag_info.json'), 'w', encoding='utf-8') as f:
            json.dump(info, f, ensure_ascii=False, indent=2)
        if os.name == 'nt':
            try:
                subprocess.Popen(f'explorer "{os.path.normpath(folder)}"')
            except Exception:
                pass
        self.log(f'已导出诊断包（含 {saved_frames} 张原始帧）：{folder}')
        return {'ok': True, 'path': folder, 'frames': saved_frames}

    # ---------- HTTP ----------
    def serve(self):
        app = self

        class Handler(BaseHTTPRequestHandler):
            server_version = 'SGSHelper'

            def log_message(self, *args):
                pass

            def _send(self, code, body, ctype='application/json; charset=utf-8', extra=None):
                if isinstance(body, (dict, list)):
                    body = json.dumps(body, ensure_ascii=False).encode('utf-8')
                elif isinstance(body, str):
                    body = body.encode('utf-8')
                self.send_response(code)
                self.send_header('Content-Type', ctype)
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'no-store')
                for k, v in (extra or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def _authorized(self, query=''):
                host = self.headers.get('Host', '')
                if not (host.startswith('127.0.0.1:') or host.startswith('localhost:')):
                    self._send(403, {'ok': False, 'error': 'forbidden host'})
                    return False
                # <img> 这类请求带不了自定义请求头，所以也接受查询参数里的令牌
                token = self.headers.get('X-Token') or dict(p.split('=', 1) for p in query.split('&') if '=' in p).get('t', '')
                if token != app.token:
                    self._send(403, {'ok': False, 'error': 'bad token'})
                    return False
                return True

            def do_GET(self):
                path, _, query = self.path.partition('?')
                if path in STATIC_FILES or path.startswith('/api/'):
                    if path.startswith('/api/') and not self._authorized(query):
                        return
                    try:
                        self._route_get(path, query)
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                        pass
                    except Exception as e:  # noqa: BLE001
                        app.log(f'接口出错 {path}：{e}', 'err')
                        self._send(500, {'ok': False, 'error': str(e)})
                else:
                    self._send(404, {'ok': False, 'error': 'not found'})

            def _route_get(self, path, query):
                if path in STATIC_FILES:
                    name, ctype = STATIC_FILES[path]
                    with open(get_path('web/' + name), 'rb') as f:
                        self._send(200, f.read(), ctype)
                elif path == '/api/state':
                    self._send(200, app.state())
                elif path == '/api/logs':
                    params = dict(p.split('=', 1) for p in query.split('&') if '=' in p)
                    since = int(params.get('since', 0))
                    lines = app.logs_since(since)
                    self._send(200, {'lines': lines, 'next': lines[-1][0] if lines else since})
                elif path == '/api/preview.jpg':
                    data = app.preview_jpeg()
                    if data is None:
                        self._send(404, {'ok': False, 'error': 'no frame'})
                    else:
                        self._send(200, data, 'image/jpeg')
                elif path == '/api/settings':
                    self._send(200, app.settings_payload())
                elif path == '/api/manual':
                    self._send(200, MANUAL)
                elif path == '/api/emulators':
                    self._send(200, app.scan_emulators())
                else:
                    self._send(404, {'ok': False, 'error': 'not found'})

            def do_POST(self):
                if not self._authorized():
                    return
                length = int(self.headers.get('Content-Length') or 0)
                raw = self.rfile.read(length) if length else b''
                try:
                    body = json.loads(raw.decode('utf-8')) if raw else {}
                except ValueError:
                    body = {}
                path = self.path.partition('?')[0]
                try:
                    self._route_post(path, body)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass
                except Exception as e:  # noqa: BLE001
                    app.log(f'接口出错 {path}：{e}', 'err')
                    self._send(500, {'ok': False, 'error': str(e)})

            def _route_post(self, path, body):
                if path in ('/api/start', '/api/test'):
                    settings = body.get('settings') or {}
                    try:
                        if path == '/api/test':
                            self._send(200, app.test_connection(settings))
                            return
                        task = body.get('task', 'fishing')
                        if task not in ('fishing', 'bamboo_daily'):
                            self._send(400, {'ok': False, 'error': f'未知任务：{task}'})
                            return
                        app.start(settings, task)
                    except ValueError as exc:
                        self._send(400, {'ok': False, 'error': str(exc)})
                        return
                    except RuntimeError as exc:
                        self._send(409, {'ok': False, 'error': str(exc)})
                        return
                    self._send(200, {'ok': True})
                elif path == '/api/stop':
                    app.stop()
                    self._send(200, {'ok': True})
                elif path == '/api/settings':
                    self._send(200, app.update_settings(body.get('settings') or {}))
                elif path == '/api/settings/save':
                    self._send(200, app.save_settings_file(body.get('settings'), silent=bool(body.get('silent'))))
                elif path == '/api/settings/load':
                    self._send(200, app.load_settings_file())
                elif path == '/api/settings/defaults':
                    self._send(200, {'ok': True, 'settings': app.reset_settings()})
                elif path == '/api/open_config':
                    self._send(200, app.open_config_dir())
                elif path == '/api/diag':
                    self._send(200, app.export_diag())
                elif path == '/api/quit':
                    self._send(200, {'ok': True})
                    threading.Thread(target=app.request_quit, daemon=True).start()
                else:
                    self._send(404, {'ok': False, 'error': 'not found'})

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self.port

    @property
    def url(self):
        return f'http://127.0.0.1:{self.port}/?t={self.token}'

    def wait(self):
        """阻塞到界面请求退出"""
        self.closed.wait()

    def close(self):
        if self.server is not None:
            srv = self.server
            self.server = None
            t = threading.Thread(target=srv.shutdown, daemon=True)
            t.start()
            t.join(timeout=1.0)
            try:
                srv.server_close()
            except Exception:  # noqa: BLE001
                pass
        if self._log_file is not None:
            try:
                self._log_file.close()
            except Exception:  # noqa: BLE001
                pass
            self._log_file = None


SGSHelperApp = FishingApp
