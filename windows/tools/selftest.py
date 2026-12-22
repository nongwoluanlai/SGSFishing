# -*- coding: utf-8 -*-
"""无需模拟器的自检：导入、资源、坐标换算、控制指令编码、真实画面识别、控制器仿真、配置读写、GUI 冒烟。

用法（在 Fishing 目录下）:
    .venv\\Scripts\\python.exe tools\\selftest.py

tools/samples/ 里是 MuMu 实机录下来的画面（800x448），用来回归验证识别逻辑。
"""
import fractions
import json
import os
import struct
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from unittest.mock import patch

if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
if hasattr(sys.stderr, 'reconfigure'):
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import cv2  # noqa: E402
import numpy as np  # noqa: E402
import yaml  # noqa: E402

FAILURES = []


def check(name, cond, detail=''):
    status = 'PASS' if cond else 'FAIL'
    print(f'[{status}] {name}' + (f'  ({detail})' if detail else ''))
    if not cond:
        FAILURES.append(name)


def sample(name):
    """读取实机录制的样例画面"""
    return cv2.imdecode(np.fromfile(os.path.join(ROOT, 'tools', 'samples', name), dtype=np.uint8), cv2.IMREAD_COLOR)


def default_settings():
    """与界面默认值一致的纯字典配置（不含 Tk）"""
    return {
        'ip': '127.0.0.1', 'port': 7555, 'progress_tracking': 0.8, 'burst_force': 0.8, 'auto_tune': True, 'delay_s': 6,
        'esc_ms': 0.05, 'fish_wait': 2, 'detect_conf': 0.65, 'cap_fps': 30, 'debug': False, 'load_save': False,
        'process_tl': [0.31, 0.06], 'process_br': [0.695, 0.133], 'cy_tl': [0.29, 0.14], 'cy_br': [0.71, 0.1667],
        'kill_tl': [0.1625, 0.1111], 'kill_br': [0.8375, 0.2889], 'click': [0.8483, 0.8075], 'fish': [0.8083, 0.8375],
        'up': [0.1854, 0.6111], 'down': [0.1854, 0.8479], 'left': [0.1124, 0.7347], 'right': [0.2584, 0.7347],
        'wind': [0.809, 0.6121], 'fire': [0.7416, 0.7347], 'thunder': [0.809, 0.8479], 'electricity': [0.8764, 0.7347],
    }


class FakeSocket:
    def __init__(self):
        self.chunks = []

    def send(self, b):
        self.chunks.append(b)


class FakeParent:
    def __init__(self, resolution=(800, 448)):
        self.resolution = resolution
        self.control_socket = FakeSocket()
        self.control_socket_lock = threading.Lock()


class FakeClient:
    """替代 scrcpy.Client，只记录控制指令"""

    def __init__(self, resolution=(800, 448)):
        import scrcpy
        self.parent = FakeParent(resolution)
        self.control = scrcpy.control.ControlSender(self.parent)


def make_fish():
    from fish import Fish
    settings = default_settings()
    fish = Fish(settings)
    frame = sample('pond.jpg')
    fish.update_frame(frame)
    deadline = time.time() + 2
    while 'region' not in settings and time.time() < deadline:
        time.sleep(0.01)
    return fish, settings


# ---------------------------------------------------------------- 导入 / 资源
def test_imports():
    import app, bamboo_daily, capture, config, control, coordinate, cv_utils, exit, fish, hook, manual, result, runner, screen_utils, tension, ui  # noqa: F401,A001
    import webview
    import scrcpy
    check('导入全部业务模块', True)
    check('scrcpy 包暴露 Client / 事件常量', hasattr(scrcpy, 'Client') and scrcpy.EVENT_FRAME == 'frame')


def test_assets():
    from cv_utils import cv_imread, get_path
    names = ('u.png', 'd.png', 'l.png', 'r.png', 'feng.png', 'huo.png', 'lei.png', 'dian.png', 'finish.png',
             'swing.png', 'again.png', 'result_price.png', 'result_broke.png', 'result_missed.png')
    missing = [n for n in names if cv_imread(get_path('assets/' + n)) is None]
    check(f'资源 assets/ 模板图 {len(names)} 张可读取', not missing, str(missing))
    check('scrcpy-server.jar 存在', os.path.isfile(os.path.join(ROOT, 'scrcpy', 'scrcpy-server.jar')))


def test_coordinate():
    from coordinate import MuMuCoordinate
    c = MuMuCoordinate(800, 448)
    check('坐标换算 中心点', c.get_coordinate(0.5, 0.5) == (400, 224))
    check('坐标换算 收线点默认值', c.get_coordinate(0.8483, 0.8075) == (679, 362))


# ---------------------------------------------------------------- 控制指令
def test_control_encoding():
    import scrcpy
    from scrcpy import const
    from control import Direction, MuMuController
    client = FakeClient()
    ctl = client.control

    ctl.touch(100, 200, const.ACTION_DOWN, 1)
    expected = struct.pack('>BqiiHHHii', const.ACTION_DOWN, 1, 100, 200, 800, 448, 65535, 1, 1)
    check('touch 指令字节与原版结构体一致',
          client.parent.control_socket.chunks[0] == struct.pack('>B', const.TYPE_INJECT_TOUCH_EVENT) + expected)
    check('touch 默认 touch_id 与原版一致', ctl.touch(1, 2) == struct.pack('>B', const.TYPE_INJECT_TOUCH_EVENT) +
          struct.pack('>BqiiHHHii', const.ACTION_DOWN, 0x1234567887654321, 1, 2, 800, 448, 65535, 1, 1))

    client.parent.control_socket.chunks.clear()
    ctl.swipe(400, 300, 400, 220, 1)
    check('swipe 80px/步长1 发送 82 个触摸事件', len(client.parent.control_socket.chunks) == 82)
    check('keycode 字节', ctl.keycode(const.KEYCODE_BACK, const.ACTION_DOWN, 0) ==
          struct.pack('>B', const.TYPE_INJECT_KEYCODE) + struct.pack('>Biii', const.ACTION_DOWN, const.KEYCODE_BACK, 0, 0))

    settings = {'region': (800, 448), 'up': [0.1854, 0.6111], 'down': [0.1854, 0.8479], 'left': [0.1124, 0.7347],
                'right': [0.2584, 0.7347], 'wind': [0.809, 0.6121], 'fire': [0.7416, 0.7347],
                'thunder': [0.809, 0.8479], 'electricity': [0.8764, 0.7347]}
    work = MuMuController(client, settings)

    def points(chunks):
        return [struct.unpack('>ii', c[10:18]) for c in chunks]

    client.parent.control_socket.chunks.clear()
    work.click([0.5, 0.5])
    pts = points(client.parent.control_socket.chunks)
    check('click 在中心点 ±2 像素内按下并抬起', len(pts) == 2 and all(abs(x - 400) <= 2 and abs(y - 224) <= 2 for x, y in pts),
          str(pts))

    client.parent.control_socket.chunks.clear()
    work.drag([0.5, 0.5], Direction.UP, 80)
    pts = points(client.parent.control_socket.chunks)
    ok = (len(pts) >= 80 and abs(pts[0][0] - 400) <= 2 and abs(pts[0][1] - 224) <= 2
          and abs((pts[0][1] - pts[-1][1]) - 80) <= 1 and abs(pts[-1][0] - pts[0][0]) <= 80 * np.sin(np.radians(3)) + 1)
    check('drag 向上滑动约 80 像素', ok, f'start={pts[0]} end={pts[-1]} n={len(pts)}')

    client.parent.control_socket.chunks.clear()
    work.click_pixel(568, 380)
    pts = points(client.parent.control_socket.chunks)
    check('click_pixel 精确点击（结算框按钮）', pts == [(568, 380), (568, 380)], str(pts))

    client.parent.control_socket.chunks.clear()
    work.kill(['up', 'left'])
    check('kill 依次点击对应按钮', len(client.parent.control_socket.chunks) == 4)

    check('scrcpy 2.x 12 字节视频头解析（避免把 h264 错解为 26674x13876）',
          scrcpy.Client._parse_video_header(b'h264', lambda n: struct.pack('>II', 800, 448)) == (800, 448)
          and scrcpy.Client._parse_video_header(struct.pack('>HH', 800, 450), lambda n: b'') == (800, 450))


# ---------------------------------------------------------------- 提竿时机量条
def test_hook_gauge():
    from hook import HookTracker, read_gauge
    hg = sample('hook_gauge.jpg')
    p, zones = read_gauge(hg)
    check('提竿量条：识别指针与两个绿区', p is not None and abs(p - 140) <= 2 and len(zones) == 2
          and abs(zones[0][0] - 190) <= 3 and abs(zones[1][1] - 261) <= 3, f'pointer={p} zones={zones}')
    # 水平偏移 / 1080p 高分屏 / 暗画面压画质均应稳定识别
    p_shift, z_shift = read_gauge(np.roll(hg, 60, axis=1))
    p_hd, z_hd = read_gauge(cv2.resize(hg, (1920, 1080)))
    p_dark, z_dark = read_gauge(np.clip(hg.astype(np.float32) * 0.80, 0, 255).astype(np.uint8))
    check('提竿量条：横向偏移 / 1080p / 暗画面仍可自动定位',
          p_shift is not None and abs(p_shift - 140) <= 2 and len(z_shift) == 2
          and p_hd is not None and abs(p_hd / 1080 - 140 / 448) < 0.01 and len(z_hd) == 2
          and p_dark is not None and abs(p_dark - 140) <= 2 and len(z_dark) == 2,
          f'shift={p_shift} hd={p_hd} dark={p_dark}')
    for name in ('pond.jpg', 'fight_early.jpg', 'result_catch.png'):
        check(f'提竿量条：{name} 上不误报', read_gauge(sample(name)) == (None, []))

    # 指针下行每帧 8px (240px/s)：延迟 0.095s 时应在红心前提前触发，落点在红心 (212..238) 内
    tracker = HookTracker(latency=0.095)
    fired = None
    for i in range(60):
        y = 100 + 8 * i
        decision = tracker.feed(i / 30.0, y if y <= 340 else None, [(190, 212), (238, 260)], 448)
        if decision and fired is None:
            fired = (i, y, decision, y + 240 * 0.095)
    check('HookTracker 下行提前触发，落点命中中间红心（完美刺鱼）',
          fired and fired[2] == 'perfect' and 212 <= fired[3] <= 238, str(fired))

    # 指针折返上行时也能反向预测命中红心
    tracker_up = HookTracker(latency=0.095)
    fired_up = None
    for i in range(60):
        y = 330 - 8 * i
        decision = tracker_up.feed(i / 30.0, y if y >= 100 else None, [(190, 212), (238, 260)], 448)
        if decision and fired_up is None:
            fired_up = (i, y, decision, y - 240 * 0.095)
    check('HookTracker 折返上行也能命中红心',
          fired_up and fired_up[2] == 'perfect' and 212 <= fired_up[3] <= 238, str(fired_up))

    tracker = HookTracker(latency=0.095)
    out = [tracker.feed(i / 30.0, 100 + 8 * i, [(190, 212), (238, 260)], 448) for i in range(0, 20)]
    check('HookTracker 起始段不触发', all(o == '' for o in out[:5]))

    # 低帧率（10fps，每帧间隔 100ms）下仅靠 2 帧速度即可定时预约精准命中红心
    t_low = HookTracker(latency=0.04)
    d1 = t_low.feed(0.0, 110.0, [(190, 212), (238, 260)], 448)
    d2 = t_low.feed(0.1, 134.0, [(190, 212), (238, 260)], 448)  # 240 px/s
    fire_at = t_low.fire_at
    land_low = (134.0 + 240.0 * (fire_at - 0.1 + 0.04)) if fire_at is not None else -1
    check('HookTracker 10fps 低帧率 2 帧定时预约命中红心',
          d1 == '' and d2 == '' and fire_at is not None and t_low.due(fire_at - 0.01) == ''
          and t_low.due(fire_at) == 'perfect' and 212 <= land_low <= 238,
          f'fire_at={fire_at} land={land_low:.1f}')

    from backends import (
        _ScaledControl,
        _choose_ldplayer_instance,
        _choose_mumu_index,
        _ldplayer_candidate_serials,
        _parse_ldconsole_list2,
        _parse_wm_size,
    )
    insts = [
        {'index': '0', 'is_android_started': False, 'adb_port': 16384},
        {'index': '1', 'is_android_started': True, 'adb_port': 16416},
    ]
    check('MuMu 实例匹配：精确端口与默认端口回退',
          _choose_mumu_index(insts, 16416) == 1 and _choose_mumu_index(insts, 7555) == 1
          and _choose_mumu_index(insts, 5555) is None)

    ld_raw = (
        '0,雷电模拟器,1001,2001,1,3001,4001,800,450,160\n'
        '1,雷电模拟器-1,1002,2002,0,0,0,800,450,160\n'
        '2,雷电模拟器-2,1003,2003,1,3003,4003,1280,720,240\n'
    )
    ld_insts = _parse_ldconsole_list2(ld_raw)
    check('雷电 list2 解析：实例数、状态、句柄与端口',
          len(ld_insts) == 3 and ld_insts[0]['bind_hwnd'] == 2001 and ld_insts[0]['adb_port'] == 5555
          and ld_insts[0]['emulator_serial'] == 'emulator-5554'
          and ld_insts[1]['is_android_started'] is False
          and ld_insts[2]['adb_port'] == 5559 and ld_insts[2]['width'] == 1280)
    check('雷电实例匹配：支持 5555/5554/多开 5559 与端口隔离',
          _choose_ldplayer_instance(ld_insts, 5555)['index'] == 0
          and _choose_ldplayer_instance(ld_insts, 5554)['index'] == 0
          and _choose_ldplayer_instance(ld_insts, 5559)['index'] == 2
          and _choose_ldplayer_instance(ld_insts, 5557) is None
          and _choose_ldplayer_instance(ld_insts, 16384) is None)
    check('雷电单实例默认端口回退（7555 也能自动命中唯一运行中的雷电）',
          _choose_ldplayer_instance([ld_insts[0]], 7555)['index'] == 0)
    check('雷电 ADB 候选序列号同时包含 ip:port 与 emulator-xxxx',
          _ldplayer_candidate_serials('127.0.0.1', 5555) == ['127.0.0.1:5555', 'emulator-5554']
          and _ldplayer_candidate_serials('127.0.0.1', 5554) == ['emulator-5554', '127.0.0.1:5555']
          and _ldplayer_candidate_serials('127.0.0.1', 5559) == ['127.0.0.1:5559', 'emulator-5558']
          and _ldplayer_candidate_serials('127.0.0.1', 16384) == ['127.0.0.1:16384'])
    check('wm size 分辨率解析与横屏对齐',
          _parse_wm_size('Physical size: 720x1280\n', (800, 450)) == (1280, 720)
          and _parse_wm_size('Physical size: 1080x1920\nOverride size: 450x800\n', (800, 450)) == (800, 450))

    class _RecCtrl:
        def __init__(self):
            self.calls = []
        def touch(self, x, y, action=0, touch_id=1):
            self.calls.append(('touch', x, y, action, touch_id))
        def swipe(self, sx, sy, ex, ey, step=5):
            self.calls.append(('swipe', sx, sy, ex, ey, step))

    rec = _RecCtrl()
    sc_ctrl = _ScaledControl(rec, (800, 450), lambda: (160, 90))
    sc_ctrl.touch(400, 225, 0, 1)
    sc_ctrl.touch(800, 450, 1, 1)
    sc_ctrl.swipe(400, 300, 400, 150, 5)
    check('触控坐标缩放：800x450 → 160x90 精确映射且不越界',
          rec.calls == [('touch', 80, 45, 0, 1), ('touch', 159, 89, 1, 1), ('swipe', 80, 60, 80, 30, 1)],
          str(rec.calls))
    rec2 = _RecCtrl()
    adb_ctrl = _ScaledControl(rec2, (800, 450), (1280, 720))
    adb_ctrl.touch(400, 225, 0, 1)
    check('触控坐标缩放：800x450 → 1280x720 放大映射',
          rec2.calls == [('touch', 640, 360, 0, 1)], str(rec2.calls))


# ---------------------------------------------------------------- 遛鱼画面识别
def test_fish_vision():
    fish, settings = make_fish()
    try:
        check('首帧后写入 settings[region] = (800, 448)', settings.get('region') == (800, 448), str(settings.get('region')))
        expected = {'fight_early.jpg': 0.143, 'fight_mid.jpg': 0.523, 'fight_high.jpg': 0.854}
        for name, value in expected.items():
            fr = sample(name)
            f = fish._bar_fill(fr, fish.force_tl, fish.force_br)
            check(f'张力读数 {name} ≈ {value}', abs(f - value) <= 0.01, f'{f:.3f}')
            mk = fish._find_marker(fr, fish.force_tl, fish.force_br)
            check(f'爆发点竖针 {name} ≈ 0.80', mk is not None and abs(mk - 0.80) < 0.01, str(mk))
            check(f'遛鱼中判定 {name}', fish.detect_finish(fr) is True)
        cy = fish._bar_fill(sample('fight_high.jpg'), fish.cy_tl, fish.cy_br)
        check('爆发进度 fight_high ≈ 0.20', abs(cy - 0.20) <= 0.01, f'{cy:.3f}')

        gauge = sample('hook_gauge.jpg')
        check('提竿量条阶段不误判为遛鱼中（沙漏位置区分）', fish.detect_finish(gauge) is False)
        check('抛竿画面不是遛鱼中', fish.detect_finish(sample('pond.jpg')) is False)

        # 合成条：只看中间高度、取最右填充列
        bar = np.zeros((448, 800), dtype=np.uint8)
        check('空条张力为 0', fish._bar_fill(bar, fish.force_tl, fish.force_br) == 0.0)
        bar[27:60, 248:556] = 255
        check('整条填满张力为 1', fish._bar_fill(bar, fish.force_tl, fish.force_br) == 1.0)
        bar[:] = 0
        bar[36:52, 248:402] = 255
        f = fish._bar_fill(bar, fish.force_tl, fish.force_br)
        check('填到一半张力 ≈ 0.5', 0.49 <= f <= 0.51, f'{f:.3f}')
        bar[:] = 0
        bar[27:34, 248:556] = 255
        check('只有上下描边亮不算填充', fish._bar_fill(bar, fish.force_tl, fish.force_br) == 0.0)

        # 斩杀按钮识别（8 模板多峰 NMS：含完整 8 键及不含 up 键的 4 键组合）
        from cv_utils import cv_imread, get_path
        tpl = {n: cv2.resize(cv_imread(get_path('assets/' + n + '.png')), (40, 40)) for n in
               ('u', 'd', 'l', 'r', 'feng', 'huo', 'lei', 'dian')}
        frame = np.full((448, 800, 3), (60, 40, 40), dtype=np.uint8)
        names = list(tpl)
        for i, n in enumerate(names):
            frame[70:110, 140 + i * 66:180 + i * 66] = tpl[n]
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        res = fish.match_kill(gray)
        check('match_kill 识别 8 个按钮（按 x 排序）',
              res == ['up', 'down', 'left', 'right', 'feng', 'huo', 'lei', 'dian'], str(res))

        frame2 = np.full((448, 800, 3), (60, 40, 40), dtype=np.uint8)
        for i, n in enumerate(('d', 'l', 'feng', 'huo')):
            frame2[70:110, 180 + i * 90:220 + i * 90] = tpl[n]
        check('detect_kill 在不含 up 箭头时也能正确触发斩杀',
              fish.detect_kill(frame2) is True and fish.match_kill(frame2) == ['down', 'left', 'feng', 'huo'])
    finally:
        fish.stop()


# ---------------------------------------------------------------- 结算框
def test_result():
    from result import ResultDetector
    r = ResultDetector(800, 448)
    for name, outcome, center in (('result_catch.png', 'caught', (568, 380)),
                                  ('result_broke.jpg', 'broke', (588, 380)),
                                  ('result_missed.jpg', 'missed', (588, 380))):
        got = r.detect(sample(name))
        check(f'结算识别 {name} → {outcome}', got[0] == outcome and abs(got[1][0] - center[0]) <= 4
              and abs(got[1][1] - center[1]) <= 4, str(got))
    for name in ('pond.jpg', 'fight_mid.jpg', 'hook_gauge.jpg'):
        check(f'结算识别 {name} 无结算框', r.detect(sample(name)) == (None, None))
    buttons = r.bait_use_buttons(sample('bait_empty.jpg'))
    check('鱼饵不足弹窗：识别提示文字与 3 个「使用」按钮（从上到下）',
          r.bait_empty(sample('bait_empty.jpg')) and len(buttons) == 3
          and all(abs(b[0] - 492) <= 4 for b in buttons) and [b[1] for b in buttons] == sorted(b[1] for b in buttons)
          and abs(buttons[0][1] - 117) <= 4, str(buttons))
    check('鱼饵不足弹窗：其它画面不误报', not any(r.bait_empty(sample(n)) for n in
          ('pond.jpg', 'pond_no_bait.jpg', 'result_catch.png', 'fight_mid.jpg')))


# ---------------------------------------------------------------- 控制器仿真
def test_tension_controller():
    from tension import TensionController

    def sim(g, d, L, ceiling, T=20.0, pull_at=None):
        ctl = TensionController(ceiling=ceiling)
        clicks, hist = [], []
        x = t = next_frame = max_x = 0.0
        while t < T:
            if next_frame <= t:
                past = max(0.0, next_frame - L)
                xs = [h for h in hist if h[0] <= past]
                ctl.on_frame(next_frame, xs[-1][1] if xs else 0.0)
                next_frame += 1 / 30
                continue
            if ctl.allow(t):
                ctl.on_click(t)
                clicks.append(t + L)
            for c in [c for c in clicks if c <= t]:
                x += g
            clicks = [c for c in clicks if c > t]
            x = max(0.0, x - d * 0.003 * x - 0.02 * 0.003)
            if pull_at is not None and abs(t - pull_at) < 0.0015:
                x += 0.15                      # 鱼突然外拉
            hist.append((t, x))
            max_x = max(max_x, x)
            t += 0.003
        return max_x, ctl

    for label, g, d, L, ceiling in (('小增益', 0.02, 0.08, 0.12, 0.62), ('大增益', 0.10, 0.08, 0.12, 0.62),
                                    ('长延迟', 0.02, 0.02, 0.25, 0.62), ('上限 0.85', 0.03, 0.05, 0.12, 0.85)):
        max_x, ctl = sim(g, d, L, ceiling)
        check(f'张力控制器仿真[{label}] 不超过上限', max_x <= ceiling + 0.02 and ctl.overshoots == 0,
              f'max={max_x:.3f} ceiling={ceiling} {ctl.model()}')
    max_x, ctl = sim(0.02, 0.08, 0.12, 0.62, pull_at=10.0)
    check('鱼突然外拉 +0.15 时控制器停手不再加点', max_x <= 0.62 + 0.15 + 0.02, f'max={max_x:.3f}')

    # 实测模型（第 3 竿拟合：每次点击 +0.0177，衰减 0.152/s）+ 反复拉扯：学到的增益不能被带偏
    def sim_pulls():
        ctl = TensionController(ceiling=0.70)
        clicks, hist = [], []
        x = t = nf = 0.0
        max_x = hold = hold_n = 0.0
        pulls = {12.0: -0.12, 16.0: 0.12, 21.0: -0.10, 25.0: 0.08}
        while t < 40:
            if nf <= t:
                past = max(0.0, nf - 0.12)
                xs = [h for h in hist if h[0] <= past]
                ctl.on_frame(nf, xs[-1][1] if xs else 0.0)
                nf += 1 / 30
                continue
            if ctl.allow(t):
                ctl.on_click(t)
                clicks.append(t + 0.12)
            for c in [c for c in clicks if c <= t]:
                x += 0.0177
            clicks = [c for c in clicks if c > t]
            x = max(0.0, x - 0.152 * 0.003 * x)
            for pt, amt in pulls.items():
                if abs(t - pt) < 0.0015:
                    x = max(0.0, x + amt)
            hist.append((t, x))
            max_x = max(max_x, x)
            if t > 30:
                hold += x
                hold_n += 1
            t += 0.003
        return max_x, hold / max(1, hold_n), ctl
    max_x, avg, ctl = sim_pulls()
    check('实测模型 + 反复拉扯：增益估计不被带偏、张力维持在上限下', ctl.g < 0.06 and avg > 0.45 and max_x < 0.95,
          f'max={max_x:.3f} avg={avg:.3f} {ctl.model()}')

    # 收鱼过场动画单帧跳 1.00 不污染 max_force，且 load_model 同步 g_hi
    c2 = TensionController(ceiling=0.84)
    c2.load_model({'g': 0.025, 'd': 0.18, 'L': 0.18, 'L_mean': 0.16})
    c2.on_frame(1.0, 0.78)
    c2.on_frame(1.03, 1.00)
    check('过场单帧 1.00 不污染峰值，且 load_model 同步 g_hi',
          abs(c2.max_force - 0.78) < 1e-9 and abs(c2.g_hi - 0.03125) < 1e-6,
          f'max={c2.max_force} g_hi={c2.g_hi:.5f}')

    # 逼近上限时发生单帧骤升 > 0.12：进入 0.14s 冷静期停手
    c3 = TensionController(ceiling=0.86, centered=True)
    c3.load_model({'g': 0.025, 'd': 0.18, 'L': 0.12, 'L_mean': 0.12})
    c3.on_frame(1.00, 0.70)
    c3.on_frame(1.03, 0.85)
    check('单帧骤升触发短暂冷静期停手，过后恢复',
          c3.allow(1.08) is False and c3.allow(1.20) is True)


def test_adaptive_ceiling():
    from tension import AdaptiveCeiling
    a = AdaptiveCeiling(0.85)
    check('自适应上限初值', abs(a.ceiling - 0.84) < 1e-9, f'{a.ceiling:.2f}')
    c, _ = a.on_result(True, 0.82, 0)
    check('上鱼顺利 → 上限上调至设定值', abs(c - 0.85) < 1e-9, f'{c:.2f}')
    c, _ = a.on_result(False, 0.97, 2)
    check('断线 → 上限 -0.07', abs(c - 0.78) < 1e-9, f'{c:.2f}')
    for _ in range(10):
        c, _ = a.on_result(True, 0.70, 0)
    check('连续上鱼也封顶在设定值', abs(c - 0.85) < 1e-9, f'{c:.2f}')
    b = AdaptiveCeiling(0.95)
    check('设定值高于 0.88 时按 0.88 封顶', abs(b.nominal - 0.88) < 1e-9, f'{b.nominal:.2f}')


# ---------------------------------------------------------------- 配置
def test_config():
    import config
    d = config.default_settings()
    check('配置：默认值包含全部字段且类型正确', all(k in d for k in config.FIELD_KEYS)
          and isinstance(d['port'], int) and d['auto_tune'] is True
          and d['auto_switch_bait'] is True and d['click'] == [0.8483, 0.8075])
    meta = config.field_meta()
    check('配置：参数元数据覆盖所有字段并分组', len(meta['fields']) == len(config.FIELDS)
          and {f['group'] for f in meta['fields']} <= {g for g, _ in meta['groups']}
          and all(f['type'] in ('number', 'bool', 'point', 'select') for f in meta['fields']))
    check('配置：采集方式下拉选项校验',
          config.sanitize({'capture_mode': 'mumu_ipc'})['capture_mode'] == 'mumu_ipc'
          and config.sanitize({'capture_mode': 'ldplayer'})['capture_mode'] == 'ldplayer'
          and config.sanitize({'capture_mode': 'invalid'})['capture_mode'] == 'auto')
    dirty = config.sanitize({'port': '16384', 'progress_tracking': '0.75', 'auto_tune': 'false',
                             'click': ['0.85', 0.8075], 'key': 'legacy', 'machine_id': 'x', 'kp': 50,
                             'adaptive': {'ceiling': '0.66', 'g': 0.02, 'junk': 1}, 'click_bad': 1})
    check('配置：修正类型并丢弃未知/旧版字段', dirty['port'] == 16384 and dirty['progress_tracking'] == 0.75
          and dirty['auto_tune'] is False and dirty['click'] == [0.85, 0.8075]
          and not {'key', 'machine_id', 'kp', 'click_bad'} & set(dirty), str(sorted(dirty))[:80])
    check('配置：adaptive 只保留认识的键', dirty['adaptive'] == {'ceiling': 0.66, 'g': 0.02})
    check('配置：点坐标格式不对时用默认值', config.sanitize({'click': [1]})['click'] == [0.8483, 0.8075])

    path = os.environ['FISHING_CONFIG']
    data, err = config.read(path)
    check('配置：文件不存在时返回空', data is None and err is None)
    dirty['adaptive'] = {'ceiling': 0.66, 'g': 0.02, 'd': 0.1, 'L': 0.24, 'L_mean': 0.2}
    keys = ('bamboo_cake', 'bamboo_match3', 'bamboo_claim_reward')
    check('竹筹：旧配置补齐默认值', all(dirty[k] is True for k in keys))
    dirty.update(dict.fromkeys(keys, False))
    config.write(dirty, path)
    with open(path, 'r', encoding='utf-8') as f:
        raw = yaml.safe_load(f)
    check('配置：写入文件包含参数与 adaptive', raw['port'] == 16384 and raw['progress_tracking'] == 0.75
          and raw['adaptive'] == dirty['adaptive'] and 'ip' in raw)
    check('配置：不写入运行期字段', not {'region', 'swing_p', 'key', 'machine_id', 'kp'} & set(raw))
    loaded, err = config.read(path)
    check('竹筹：关闭状态与自适应参数读回', loaded and all(loaded[k] is False for k in keys)
          and loaded['adaptive'] == dirty['adaptive'])
    check('配置：读回与写入一致', err is None and loaded == config.sanitize(dirty), str(err))
    with open(path, 'w', encoding='utf-8') as f:
        f.write('port: [1, 2]\nnot a dict')
    loaded, err = config.read(path)
    check('配置：文件损坏时返回错误而不是崩溃', loaded is None and isinstance(err, str))


# ---------------------------------------------------------------- 界面接口
def _http(method, path, token, body=None):
    req = urllib.request.Request('http://127.0.0.1:%d%s' % (PORT, path), method=method,
                                 headers={'X-Token': token, 'Content-Type': 'application/json'})
    data = json.dumps(body).encode('utf-8') if body is not None else None
    try:
        with urllib.request.urlopen(req, data, timeout=10) as r:
            return r.status, r.read(), r.headers.get('Content-Type', '')
    except urllib.error.HTTPError as e:
        return e.code, e.read(), ''


def test_ui_api():
    import config
    import ui
    global PORT
    app = ui.FishingApp()
    PORT = app.serve()
    token = app.token
    import socket
    def adb_server_running():
        try:
            with socket.create_connection(('127.0.0.1', 5037), timeout=0.5):
                return True
        except OSError:
            return False
    adb_before = adb_server_running()
    try:
        code, body, _ = _http('GET', '/api/state', token)
        st = json.loads(body)
        initial_code = code
        check('接口：应用名称与空闲任务', st['app_name'] == ui.APP_NAME and st['active_task'] is None)
        disabled = dict(bamboo_cake=False, bamboo_match3=False, bamboo_claim_reward=False)
        for task, error in [('bamboo_daily', '请至少开启一项竹筹任务或领奖'), ('other', '未知任务：other')]:
            code, data, _ = _http('POST', '/api/start', token, {'task': task, 'settings': disabled})
            check(f'接口：拒绝 {task} 且不创建会话', code == 400 and app.session is None
                  and json.loads(data) == {'ok': False, 'error': error})
        check('接口：初始状态', initial_code == 200 and st['status'] == 'idle' and st['preview'] is False
              and st['ceiling'] == 0.84 and st['phase'] == ['idle', '未开始'] and st['casts'] == 0, body[:120])
        code, body, _ = _http('GET', '/api/settings', token)
        payload = json.loads(body)
        check('接口：设置含元数据与默认值', code == 200 and len(payload['meta']['fields']) == len(config.FIELDS)
              and payload['settings'] == app.settings and payload['path'].endswith('selftest_config.yaml'))
        changed = dict(payload['settings'], port=16384, progress_tracking=0.8, auto_tune=False)
        code, body, _ = _http('POST', '/api/settings', token, {'settings': changed})
        check('接口：更新设置', code == 200 and json.loads(body)['settings']['port'] == 16384
              and json.loads(body)['settings']['auto_tune'] is False)
        code, body, _ = _http('GET', '/api/state', token)
        check('接口：关闭自动调参后上限等于设定值', json.loads(body)['ceiling'] == 0.8)
        code, body, _ = _http('POST', '/api/settings/load', token)
        check('接口：读取不存在的配置文件返回失败', code == 200 and json.loads(body)['ok'] is False)
        config.write(dict(app.settings, adaptive={'ceiling': 0.7, 'g': 0.02, 'd': 0.1, 'L': 0.2, 'L_mean': 0.18}),
                    config.config_path())
        code, body, _ = _http('POST', '/api/settings/load', token)
        check('接口：读取配置文件', json.loads(body)['ok'] and json.loads(body)['settings']['port'] == 16384)
        code, body, _ = _http('GET', '/api/state', token)
        st = json.loads(body)
        check('接口：自动调参关闭时上限等于设定值，模型显示保存的参数', st['ceiling'] == 0.8 and st['model']['g'] == 0.02, body[:160])
        code, body, _ = _http('POST', '/api/settings', token, {'settings': dict(app.settings, auto_tune=True)})
        code, body, _ = _http('GET', '/api/state', token)
        check('接口：自动调参开启时上限取保存的 adaptive.ceiling', json.loads(body)['ceiling'] == 0.7)
        code, body, _ = _http('POST', '/api/settings/save', token, {'settings': dict(app.settings, port=5561, capture_mode='ldplayer', fish_wait=3)})
        saved, _ = config.read(config.config_path())
        reopened = ui.FishingApp()
        check('接口：保存配置文件并在重新打开时自动记住配置',
              json.loads(body)['ok'] and saved['fish_wait'] == 3
              and reopened.settings['port'] == 5561 and reopened.settings['capture_mode'] == 'ldplayer'
              and reopened.settings['fish_wait'] == 3)
        reopened.close()
        code, body, _ = _http('POST', '/api/settings/defaults', token)
        check('接口：恢复默认', json.loads(body)['settings'] == config.default_settings())
        code, body, _ = _http('GET', '/api/manual', token)
        m = json.loads(body)
        check('接口：使用说明内容与版本日期', code == 200 and len(m['sections']) >= 4 and m['version'] == '2.0.0' and m.get('date') == '2026-12-22')
        check('接口：程序标题为三国杀助手', ui.APP_NAME == '三国杀助手')
        code, body, _ = _http('GET', '/api/emulators', token)
        emu_res = json.loads(body)
        check('接口：扫描模拟器接口返回列表', code == 200 and emu_res.get('ok') is True and isinstance(emu_res.get('emulators'), list))
        code, body, _ = _http('POST', '/api/settings', token, {'settings': dict(app.settings, progress_tracking=0.92, auto_tune=False)})
        code, body, _ = _http('GET', '/api/state', token)
        check('接口：关闭自动调参时上限严格等于用户设定值（支持 > 0.88）', json.loads(body)['ceiling'] == 0.92)
        code, body, _ = _http('POST', '/api/settings/defaults', token)
        code, body, _ = _http('POST', '/api/stop', token, {})
        check('接口：POST /api/stop 正常响应', code == 200 and json.loads(body)['ok'] is True)
        app.log('测试日志行', 'app')
        code, body, _ = _http('GET', '/api/logs?since=0', token)
        lines = json.loads(body)['lines']
        check('接口：日志', bool(lines) and lines[-1][2] == '测试日志行' and lines[-1][3] == 'app')
        code, body, _ = _http('GET', '/api/logs?since=%d' % lines[-1][0], token)
        check('接口：日志增量读取', json.loads(body)['lines'] == [])
        code, body, _ = _http('GET', '/api/preview.jpg?t=' + token, token)
        check('接口：没有画面时预览返回 404', code == 404)
        code, body, ctype = _http('GET', '/?t=' + token, token)
        check('接口：首页可访问', code == 200 and b'app.js' in body and 'text/html' in ctype)
        for name in ('/app.css', '/app.js'):
            code, body, _ = _http('GET', name, token)
            check(f'接口：静态文件 {name}', code == 200 and len(body) > 1000)
        code, body, _ = _http('GET', '/api/state', 'wrong-token')
        check('接口：令牌错误被拒绝', code == 403)
        code, body, _ = _http('GET', '/../requirements.txt', token)
        check('接口：路径穿越被拒绝', code == 404)
        client = FakeClient((800, 450))
        chunks = client.parent.control_socket.chunks
        with (patch.object(ui, 'Capture') as capture, patch.object(ui, 'EscMonitor'),
              patch.object(ui.subprocess, 'Popen'), patch.dict(os.environ, LOCALAPPDATA=os.path.dirname(config.config_path()))):
            cap = capture.return_value
            cap.device_resolution, cap.backend_label = (800, 450), 'mock'
            cap.get_client.return_value = client
            cap.bind_callback.side_effect = lambda cb: cb(sample('bamboo/hub.jpg'))
            code, _, _ = _http('POST', '/api/start', token, {'task': 'bamboo_daily'})
            session = app.session
            check('竹筹会话启动', code == 200 and session.ready.wait(5) and not session.error, str(session.error))
            deadline = time.monotonic()+2
            while not chunks and time.monotonic() < deadline:
                time.sleep(.01)
            _http('POST', '/api/settings/save', token, {'settings': {'bamboo_cake': False}})
            st = json.loads(_http('GET', '/api/state', token)[1])
            check('竹筹会话配置隔离及状态', st['active_task'] == 'bamboo_daily' and st['connected']
                  and st['region'] == [800, 450] and session.settings['bamboo_cake'] and st['bamboo']['steps'])
            check('竹筹预览', _http('GET', '/api/preview.jpg', token)[0] == 200)
            check('竹筹诊断包', json.loads(_http('POST', '/api/diag', token, {})[1])['frames'] == 1)
            for path in ('/api/start', '/api/test'):
                check('竹筹互斥 '+path, _http('POST', path, token, {})[0] == 409 and app.session is session)
            _http('POST', '/api/stop', token, {})
            sent = len(chunks)
            session.fish.update_frame(sample('bamboo/cake_mode.jpg'))
            session.join(3)
            st = json.loads(_http('GET', '/api/state', token)[1])
            check('竹筹停止无新增点击且保留进度', sent > 0 and sent == len(chunks) and not session.is_alive()
                  and not st['connected'] and st['active_task'] is None and st['bamboo']['phase'][1] == '已停止')
        # 端口 1 上没有任何设备：只验证"连接失败"这条路径，绝不会连到真实模拟器
        app.settings['conversion'] = True
        code, body, _ = _http('POST', '/api/start', token, {'settings': {'port': 1}})
        check('接口：启动进入连接流程', code == 200 and app.settings['port'] == 1)
        check('接口：仅传端口启动钓鱼不继承自动兑换', app.session.settings['conversion'] is False)
        code, body, _ = _http('POST', '/api/start', token, {'settings': {'port': 1}})
        check('接口：连接期间重复启动被拒绝', code == 409)
        app.stop()
        app.session.join(40)
        check('接口：连接失败后给出原因且会话结束', app.status in ('idle', 'error') and isinstance(app.message, str)
              and not app.session.is_alive(), f'{app.status} {app.message}')
        code, body, _ = _http('GET', '/api/state', token)
        st = json.loads(body)
        check('接口：会话结束后不再有画面', st['preview'] is False and st['connected'] is False and st['active_task'] is None)
    finally:
        app.shutdown()
        app.close()
        try:                       # adbutils 连接时会顺带拉起 adb server：只有测试前没开才关掉
            import subprocess
            from adbutils._utils import adb_path
            if not adb_before and adb_server_running():
                subprocess.run([adb_path(), 'kill-server'], capture_output=True, timeout=20)
        except Exception:  # noqa: BLE001
            pass


def test_bamboo_daily():
    import config
    from scrcpy import const
    from bamboo_daily import BAMBOO_TEMPLATES, BambooVision, BambooDailyRunner
    from cv_utils import cv_imread, get_path
    check('竹筹模板', len(BAMBOO_TEMPLATES) == 25 and all(
        cv_imread(get_path('assets/'+n)) is not None for n in BAMBOO_TEMPLATES.values()))
    v = BambooVision(800, 450)
    frames = {name: sample('bamboo/'+name+'.jpg') for name in (
        'hub', 'cake_mode', 'cake_rules', 'cake_play_0', 'cake_play_190', 'cake_play_bad', 'cake_play_bomb',
        'cake_over', 'match3_page1', 'match3_page3', 'match3_board', 'match3_victory', 'reward_cake', 'reward_match3',
        'reward_hub_claimed')}
    for name, key in [('hub', 'entry_cake'), ('hub', 'entry_match3'), ('cake_mode', 'cake_normal_mode'),
                      ('cake_rules', 'cake_continue'), ('match3_page1', 'match3_level1'), ('match3_page3', 'match3_prev')]:
        check('竹筹入口 '+key, v.match(frames[name], key)[1] is not None)
    check('闲趣百市与结算', v.is_hub(frames['hub']) and v.is_cake_over(frames['cake_over']))
    for name, red in [('hub', False), ('cake_over', True)]:
        f = frames[name]
        btn = v.find_reward_button(f)
        check('领奖红点 '+name, btn and v.has_reward_red_dot(f, btn) == red)
    for suffix, score, kind in [('0', 0, 'good'), ('190', 190, 'good'), ('bad', 220, 'bad'), ('bomb', 475, 'bomb')]:
        f = frames['cake_play_'+suffix]
        got = v.read_cake_score(f), v.detect_cake_hook(f)[0]
        check('蛋糕 '+suffix, v.is_cake_playing(f) and got == (score, kind), str(got))
    check('空台与塔顶', v.detect_cake_tower_x(frames['cake_play_0'])[0] == .5
          and abs(v.detect_cake_tower_x(frames['cake_play_190'])[0]-.4625) < .03)
    for name, count in [('reward_cake', 1), ('reward_match3', 2)]:
        f = frames[name]
        check('领奖弹窗 '+name, v.is_reward_popup(f) and not v.is_match3_select(f)
              and len(v.find_all(f, 'btn_claim')) == count)
    f = frames['reward_hub_claimed']
    check('已领取卡片不误报', v.is_reward_popup(f) and v.find_all(f, 'btn_claim') == [])
    check('选关与胜利', v.is_match3_select(frames['match3_page1']) and v.is_match3_select(frames['match3_page3'])
          and v.is_match3_victory(frames['match3_victory']))
    board = v.read_match3_board(frames['match3_board'])
    expected = [[None if ch == '.' else ch for ch in row] for row in
                ('.BGYYB.', 'BOBYGOB', 'BYOBBYG', 'RRYGGOR', 'YBBYRYB', 'BGOGORB', '.BRBYB.')]
    check('45 格稳定棋盘', board == expected and not v.has_match3_lines(board), str(board))
    move = v.find_best_match3_move(board) if board else None
    check('优先下方蓝色三消', move == ((5, 0), (5, 1)), str(move))

    # 用实机图模拟领取后按钮消失；逐帧回放，脚本耗尽即暴露意外读帧。
    for count, name in [(1, 'reward_cake'), (2, 'reward_match3')]:
        f = frames[name].copy()
        for i, (x, y) in enumerate(v.find_all(f, 'btn_claim')):
            h, w = v.templates['btn_claim'].shape[:2]
            f[y-h:y+h, x-w:x+w] = 0
            frames[name+str(i+1)] = f.copy()

    class Replay:
        def __init__(self, names):
            self.frames = iter(enumerate(names.split(), 1))

        def snapshot_frame(self):
            version, name = next(self.frames)
            return frames[name], version, time.perf_counter()

    settings = dict(config.default_settings(), region=(800, 450))
    source = Replay('hub cake_mode cake_rules cake_play_190 cake_play_bomb cake_play_bomb cake_over '
                    'hub match3_page3 match3_page1 match3_page1 match3_board match3_board match3_victory '
                    'match3_page1 hub reward_cake reward_cake1 reward_match3 reward_match31 reward_match32 '
                    'reward_match32 hub')
    logs = []
    client = FakeClient((800, 450))
    runner = BambooDailyRunner(settings, client, source, logs.append)
    runner._sleep = lambda seconds: runner._check()
    check('竹筹完整回放', runner.run() == 'bamboo_done' and all(s['status'] == 'done' for s in runner.steps)
          and any('300' in msg for msg in logs), str(logs))
    # drag 有随机角度偏移，仅核对两次上滑的纵向轨迹。
    move_y = [struct.unpack_from('>BBqii', packet)[-1] for packet in client.parent.control_socket.chunks
              if packet[0] == const.TYPE_INJECT_TOUCH_EVENT and packet[1] == const.ACTION_MOVE]
    start_y, distance = round(.72*v.h), round(.32*v.h)
    expected_y = [start_y-i for i in range(1, distance+1)]
    check('统一领奖上滑翻页并再次上滑确认到底', move_y == expected_y*2)

    client = FakeClient((800, 450))
    source = Replay('hub match3_page1 match3_board match3_board')
    runner = BambooDailyRunner(dict(settings, bamboo_cake=False), client, source)
    def interrupt(seconds):
        if seconds == .10:
            runner.stop()
    runner._sleep = interrupt
    check('交换中断后无第二次点击', runner.run() == 'stopped' and len(client.parent.control_socket.chunks) == 6)


def main():
    print('=' * 60)
    print(f'{APP_NAME_FOR_LOG} 自检')
    print('=' * 60)
    tmp = tempfile.mkdtemp()
    os.environ['FISHING_CONFIG'] = os.path.join(tmp, 'selftest_config.yaml')
    test_imports()
    test_assets()
    test_coordinate()
    test_control_encoding()
    test_hook_gauge()
    test_fish_vision()
    test_result()
    test_tension_controller()
    test_adaptive_ceiling()
    test_config()
    test_bamboo_daily()
    test_ui_api()
    print('=' * 60)
    if FAILURES:
        print(f'失败 {len(FAILURES)} 项: {FAILURES}')
        return 1
    print('全部通过')
    return 0


APP_NAME_FOR_LOG = '三国杀助手'
PORT = 0

if __name__ == '__main__':
    sys.exit(main())
