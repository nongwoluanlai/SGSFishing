# -*- coding: utf-8 -*-
"""钓鱼流程。

每一竿：开始钓鱼 / 再钓一次 → 抛竿 → 视觉提竿 → 预测式张力控制遛鱼 → 识别结算。
张力上限按每竿结果自动微调（tension.AdaptiveCeiling），学到的参数写在 settings['adaptive'] 里，
由界面保存到配置文件，下次启动沿用。
"""
import threading
import time

from oclock import Event

from control import Direction, MuMuController
from hook import HookTracker
from result import ResultDetector
from tension import AdaptiveCeiling, TensionController


def reset_cache(config, work):
    """清除缓存：连点三次返回退出钓鱼界面，再从百市闲趣重新进入"""
    work.click(config['back'])
    time.sleep(2)
    work.click(config['back'])
    time.sleep(2)
    work.click(config['back'])
    time.sleep(2)
    work.click(config['bai_shi'])
    time.sleep(2)
    work.click(config['click'])
    time.sleep(1)


def zhuchou(config, work):
    """竹筹兑换流程"""
    work.click(config['back'])
    time.sleep(2)
    work.click(config['cm'])
    time.sleep(2)
    work.click(config['cm_good'])
    time.sleep(2)
    work.click(config['cm_bamboo'])
    time.sleep(2)
    work.click(config['cm_bamboo_add'])
    time.sleep(2)
    work.click(config['cm_bamboo_purchase'])
    time.sleep(2)
    work.click(config['cm_bamboo_purchase_confirm'])
    time.sleep(2)
    work.click(config['back'])
    time.sleep(1)


class FishingRunner:
    """一次「开始钓鱼」到结束的完整流程。stop() 可随时请求停止。"""

    MAX_FIGHT = 120          # 单竿遛鱼最长秒数
    DEFAULT_HOOK_LATENCY = 0.095  # 提竿点击到指针停住的实测延迟（约 0.08~0.10s，不与张力条刷新延迟混用）

    def __init__(self, settings, client, fish, log=print, on_cast_end=None, max_casts=None):
        self.settings = settings
        self.fish = fish
        self.work = MuMuController(client, settings)
        self.log = log
        self.on_cast_end = on_cast_end      # 每竿结束回调 on_cast_end(stats_dict)
        self.max_casts = max_casts
        self.timer = Event()
        self._stop_event = threading.Event()
        self.running = True
        self.phase = ('idle', '未开始')      # (阶段键, 中文说明)，供界面显示当前步骤
        self.drag_distance = settings['region'][0] // 10
        self.results = ResultDetector(*settings['region'])

        adaptive = settings.get('adaptive') or {}
        self.auto = bool(settings.get('auto_tune', True))
        nominal = float(settings.get('progress_tracking', 0.85))
        self.tuner = AdaptiveCeiling(nominal, adaptive.get('ceiling') if self.auto else None)
        if not self.auto:
            # 关闭自动调参时严格按用户设定的目标张力运行（0.55~0.95），不再被 0.88 截断
            self.tuner.ceiling = min(max(nominal, AdaptiveCeiling.FLOOR), 0.95)
        self.ctl = TensionController(ceiling=self.tuner.ceiling, centered=(not self.auto))
        if adaptive:
            self.ctl.load_model(adaptive)
        base_lat = float(getattr(client, 'default_hook_latency', self.DEFAULT_HOOK_LATENCY))
        offset_s = float(settings.get('hook_offset_ms', 0)) / 1000.0
        self.hook_latency = max(0.01, min(0.35, base_lat + offset_s))

    def stop(self):
        self.running = False
        self._stop_event.set()

    def _sleep(self, seconds):
        """可被 stop() 立即唤醒的等待，避免点击停止/退出时卡等 2 秒"""
        if seconds > 0 and self.running:
            self._stop_event.wait(seconds)

    def _phase(self, key, text):
        self.phase = (key, text)

    # ---------- 小工具 ----------
    def _frame(self):
        with self.fish.image_lock:
            return self.fish.image

    # ---------- 流程 ----------
    def run(self):
        """主循环。返回结束原因：'stopped' / 'max_casts' / 'no_fish' / 'no_bait'"""
        s, fish = self.settings, self.fish
        casts, fish_count, no_fish_rounds = 0, 0, 0
        while self.running:
            if self.max_casts is not None and casts >= self.max_casts:
                return 'max_casts'
            if s['clear_cache_switch'] and fish_count >= s['clear_cache']:
                fish_count = 0
                self.log('清除缓存：退出钓鱼界面重新进入')
                reset_cache(s, self.work)
            casts += 1
            self.ctl.reset(self.tuner.ceiling)
            fish.marker = None
            self._phase('prepare', f'第 {casts} 竿：准备')
            self.log(f'—— 第 {casts} 竿（张力上限 {self.tuner.ceiling:.2f}）——')

            self._start_round()
            how = self._cast_and_hook()
            if how == 'no_bait' and s.get('auto_switch_bait'):
                # 换用鱼饵列表里的第一种，然后重新抛竿
                buttons = self.results.bait_use_buttons(self._frame())
                if buttons:
                    self.work.click_pixel(*buttons[0])
                    self.log('鱼饵用完，已切换到列表里的第一种鱼饵')
                    self._sleep(1.5)
                    how = self._cast_and_hook()
            if how == 'no_bait':
                return 'no_bait'
            if how == 'stopped' or not self.running:
                return 'stopped'

            self.log(f'提竿：{how}')
            started = self._wait_fight_start()
            if not started:
                outcome = self._peek_result()
                if outcome == 'missed':
                    self.log('提竿时机不对，鱼脱钩了')
                    no_fish_rounds = 0
                    self._finish_cast({'outcome': 'missed'})
                    self._sleep(s['fish_wait'])
                    continue
                no_fish_rounds += 1
                self.log(f'没有鱼上钩（连续 {no_fish_rounds} 次）')
                if no_fish_rounds > 1:
                    return 'no_fish'
                self._sleep(2.0)
                continue

            duration = self._fight()
            if not self.running:
                return 'stopped'
            self._kill_sequence()
            outcome = self._wait_result()
            if outcome == 'caught':
                fish_count += 1
                no_fish_rounds = 0
            stats = self._finish_cast({'outcome': outcome, 'duration': round(duration, 1)})
            self.log({'caught': '上鱼！', 'broke': '鱼线断了', 'ended': '本竿结束',
                      None: '未识别到结算框'}.get(outcome, outcome) +
                     f"（张力峰值 {stats['max_force']:.2f}，点击 {stats['clicks']} 次，用时 {duration:.1f}s）")
            self._sleep(s['fish_wait'])
        return 'stopped'

    def _start_round(self):
        """有结算框就点「再钓一次」，否则点「开始钓鱼」"""
        outcome, center = self.results.detect(self._frame())
        if center is not None:
            self.work.click_pixel(*center)
            self._sleep(2.0)           # 等进入抛竿场景
        else:
            self.work.click(self.settings['fish'])
            self._sleep(2.0)

    def _cast_and_hook(self):
        """上滑抛竿，然后等咬钩并提竿。返回提竿方式；鱼饵不足时返回 'no_bait'"""
        s, fish = self.settings, self.fish
        self._phase('cast', '抛竿')
        self.work.drag(s['fish'], Direction.UP, self.drag_distance)
        t_cast = time.perf_counter()
        self._phase('wait_bite', '等待咬钩')
        tracker = HookTracker(latency=self.hook_latency)
        height = s['region'][1]
        last_version = -1
        last_bait_check = 0.0
        timeout = max(float(s['delay_s']), 12.0)
        while self.running:
            snap = fish.snapshot()
            if snap['start_fish']:
                return 'already'
            now = time.perf_counter()
            decision = tracker.due(now)
            if not decision:
                v = snap['version']
                if v != last_version:
                    last_version = v
                    decision = tracker.feed(snap['frame_time'], snap['hook_pointer'], snap['hook_zones'], height)
            if decision:
                self._phase('hook', '提竿')
                self.work.click(s['click'])
                return {'perfect': '指针命中红心（完美刺鱼）', 'top': '指针进入绿区（上）',
                        'bottom': '指针进入绿区（下）', 'gauge_timer': '已识别量条，按时序提竿',
                        'gone': '错过窗口，补点', 'late': '接近超时，补点'}[decision]
            if now - last_bait_check > 0.4:
                last_bait_check = now
                if self.results.bait_empty(self._frame()):
                    self.log('当前使用的鱼饵数量不足')
                    return 'no_bait'
            if now - t_cast > timeout:
                self.work.click(s['click'])
                return '没识别到量条，按备用延时提竿'
            self.timer.wait(0.002)
        return 'stopped'

    def _wait_fight_start(self, timeout=5.0):
        """提竿后等进入遛鱼；期间弹出脱钩结算则返回 False"""
        start = time.perf_counter()
        while self.running:
            if self.fish.start_fish:
                return True
            if self.results.detect(self._frame())[0] is not None:
                return False
            if time.perf_counter() - start > timeout:
                return False
            self.timer.wait(0.02)
        return False

    def _fight(self):
        """遛鱼：张力控制器决定何时点收线；摆竿、爆发沿用原版规则。返回用时（秒）"""
        s, fish, work = self.settings, self.fish, self.work
        self.ctl.reset(self.tuner.ceiling)
        self._phase('fight', '遛鱼')
        start = last_swing = time.perf_counter()
        last_burst = -1e9
        last_version = -1
        ended_since = None
        while self.running:
            t = time.perf_counter()
            snap = fish.snapshot()
            fishing = snap['start_fish']
            if snap['version'] != last_version:
                last_version = snap['version']
                if fishing:
                    self.ctl.on_frame(snap['frame_time'], snap['force'])
            if fishing:
                ended_since = None
                if self.ctl.allow(t):
                    work.click(s['click'])
                    self.ctl.on_click(time.perf_counter())
                if snap['is_swing'] and t - last_swing > 1:
                    fish.is_swing = False
                    last_swing = t
                    work.drag(s['swing_p'], Direction.LEFT, self.drag_distance)
                    work.drag(s['swing_p'], Direction.RIGHT, self.drag_distance)
                burst_ready = False
                if s.get('burst_any_tension', True):
                    burst_ready = snap['cy_progress'] >= 0.97
                else:
                    mk = snap['marker']
                    burst_force = min(float(s['burst_force']), mk - 0.02) if mk else float(s['burst_force'])
                    burst_ready = snap['cy_progress'] >= 0.99 and burst_force <= snap['force'] < 0.99
                if burst_ready and t - last_burst > 1.2:
                    last_burst = t
                    work.drag(s['click'], Direction.UP, self.drag_distance)
                    self.log(f"爆发！（能量 {round(snap['cy_progress'] * 100)}%，张力 {snap['force']:.2f}）")
                    self.timer.wait(0.1)
            else:
                if ended_since is None:
                    ended_since = t
                elif t - ended_since > 1.0 or snap['start_kill']:
                    return t - start
            if t - start > self.MAX_FIGHT:
                self.log('遛鱼超时')
                return t - start
            self.timer.wait(0.003)
        return time.perf_counter() - start

    def _kill_sequence(self):
        """主动检测斩杀（方向按钮）界面并按提示依次点击（兼容沙漏先消失后的 1.5~3s 过渡动画）"""
        fish = self.fish
        conf = min(float(self.settings.get('detect_conf', 0.65)), 0.58)
        acted = False
        wait_timeout = 3.8
        start = time.perf_counter()
        fish.kill_event.set()
        try:
            while self.running and time.perf_counter() - start < wait_timeout:
                frame = self._frame()
                if frame is None:
                    self._sleep(0.03)
                    continue
                if self.results.detect(frame)[0] is not None:
                    return acted
                seq = fish.match_kill(frame, conf=conf)
                if len(seq) >= 3:
                    self._phase('kill', '斩杀')
                    # 等待 150ms 让全部按钮弹出完整后二次确认，取更完整的序列
                    self._sleep(0.15)
                    if not self.running:
                        return acted
                    frame2 = self._frame()
                    if frame2 is not None:
                        seq2 = fish.match_kill(frame2, conf=max(0.54, conf - 0.02))
                        if len(seq2) >= len(seq):
                            seq = seq2
                    self.log(f"斩杀序列({len(seq)})：{' '.join(seq)}")
                    self.work.kill(seq)
                    acted = True
                    self._sleep(1.2)
                    # 重置等待计时以支持多轮斩杀，若已进入结算下一循环会自动返回
                    start = time.perf_counter()
                    wait_timeout = 2.2
                    continue
                if fish.start_fish and not acted:
                    return False
                self._sleep(0.04)
        finally:
            fish.kill_event.clear()
        return acted

    def _peek_result(self):
        return self.results.detect(self._frame())[0]

    def _wait_result(self, timeout=8.0):
        self._phase('result', '结算')
        start = time.perf_counter()
        while self.running:
            outcome = self._peek_result()
            if outcome is not None:
                return outcome
            if time.perf_counter() - start > timeout:
                return None
            self.timer.wait(0.05)
        return None

    def _finish_cast(self, stats):
        """汇总本竿数据，按结果调整张力上限，并通知界面保存"""
        stats.update(max_force=round(self.ctl.max_force, 3), clicks=self.ctl.n_clicks, model=self.ctl.model())
        # 仅在明确识别到「上鱼」或「断线」结算时调整上限，避免手动停止或未识别结算误降上限
        fought = stats['outcome'] in ('caught', 'broke') and stats.get('duration') is not None
        if self.auto and fought:
            self.tuner.ceiling, why = self.tuner.on_result(stats['outcome'] == 'caught', self.ctl.max_force,
                                                           self.ctl.overshoots)
            self.log(why)
        self.settings['adaptive'] = {'ceiling': round(self.tuner.ceiling, 3), **self.ctl.model()}
        if self.on_cast_end:
            self.on_cast_end(dict(stats, adaptive=dict(self.settings['adaptive'])))
        return stats
