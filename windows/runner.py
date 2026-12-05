# -*- coding: utf-8 -*-
"""钓鱼流程。

每一竿：开始钓鱼 / 再钓一次 → 抛竿 → 视觉提竿 → 预测式张力控制遛鱼 → 识别结算。
张力上限按每竿结果自动微调（tension.AdaptiveCeiling），学到的参数写在 settings['adaptive'] 里，
由界面保存到配置文件，下次启动沿用。
"""
import time

from oclock import Event

from control import Direction, MuMuController, ReelRhythm
from hook import HookTiming, HookTracker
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


class BurstGate:
    """连续新帧确认能量已满；手势无效时可重试，但不按轮询频率连发。"""

    def __init__(self):
        self.version = -1
        self.full_frames = 0
        self.last_burst = -1e9

    def ready(self, observation, now):
        if now - observation['time'] > 0.25:
            self.full_frames = 0
            return False
        if observation['version'] == self.version:
            return False
        self.version = observation['version']
        self.full_frames = self.full_frames + 1 if observation['burst'] >= 0.98 else 0
        if observation['fishing'] and self.full_frames >= 2 and now - self.last_burst >= 1.2:
            self.last_burst = now
            self.full_frames = 0
            return True
        return False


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
        self.running = True
        self.phase = ('idle', '未开始')      # (阶段键, 中文说明)，供界面显示当前步骤
        self.current_cast = 0
        self.drag_distance = settings['region'][0] // 10
        self.results = ResultDetector(*settings['region'])

        adaptive = settings.get('adaptive') or {}
        self.auto = bool(settings.get('auto_tune', True))
        self.tuner = AdaptiveCeiling.from_settings(settings)
        if self.auto and 'ceiling' in adaptive and adaptive.get('policy_version') != AdaptiveCeiling.POLICY_VERSION:
            self.log(f'已重置旧版结算策略的学习上限，从 {self.tuner.ceiling:.2f} 重新学习')
        if not self.auto:
            self.tuner.ceiling = self.tuner.nominal
        self.ctl = TensionController(ceiling=self.tuner.ceiling)
        if adaptive:
            self.ctl.load_model(adaptive)
        base_lat = float(getattr(client, 'default_hook_latency', self.DEFAULT_HOOK_LATENCY))
        offset_s = float(settings.get('hook_offset_ms', 0)) / 1000.0
        self.hook_timing = HookTiming(base_lat, settings['region'][1], settings['region'][0],
                                      adaptive if self.auto else None, offset=offset_s)
        self.hook_latency = self.hook_timing.latency
        self._hook_entered = False
        self._bait_exhausted = False

    def stop(self):
        self.running = False

    def _phase(self, key, text):
        self.phase = (key, text)

    # ---------- 小工具 ----------
    def _frame(self):
        with self.fish.image_lock:
            return self.fish.image

    def _check_bait_exhausted(self, frame):
        if not self.results.bait_exhausted(frame):
            return False
        if not self._bait_exhausted:
            self.log('所有鱼饵已用完，自动停止钓鱼')
        self._bait_exhausted = True
        return True

    # ---------- 流程 ----------
    def run(self):
        """主循环。返回结束原因：'stopped' / 'max_casts' / 'no_fish' / 'no_bait' / 'bait_exhausted'"""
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
            self.current_cast = casts
            self.ctl.reset(self.tuner.ceiling)
            fish.marker = None
            self._phase('prepare', f'第 {casts} 竿：准备')
            self.log(f'—— 第 {casts} 竿（张力上限 {self.tuner.ceiling:.2f}）——')

            self._start_round()
            if not self.running:
                return 'stopped'
            how = self._cast_and_hook()
            # 保留首个可用鱼饵策略和换饵失败即停止的兜底；再次不足时也只有限重试。
            for _ in range(3):
                if how != 'no_bait' or not s.get('auto_switch_bait') or not self.running:
                    break
                if self._switch_bait():
                    self.timer.wait(1.5)
                    how = self._cast_and_hook()
                else:
                    if self._bait_exhausted and self.running:
                        return 'bait_exhausted'
                    break
            if not self.running:
                return 'stopped'
            if how in ('no_bait', 'bait_exhausted'):
                return how
            if how == 'stopped' or not self.running:
                return 'stopped'

            self.log(f'提竿：{how}')
            started = self._wait_fight_start()
            if not self.running:
                return 'stopped'
            if self._bait_exhausted:
                return 'bait_exhausted'
            if not started:
                outcome = self._wait_result(timeout=1.5)
                if not self.running:
                    return 'stopped'
                if self._bait_exhausted:
                    return 'bait_exhausted'
                if outcome in ('caught', 'broke', 'missed'):
                    no_fish_rounds = 0
                    self._finish_cast({'outcome': outcome})
                    self.timer.wait(s['fish_wait'])
                    continue
                no_fish_rounds += 1
                self.log(f'未确认进入遛鱼（连续 {no_fish_rounds} 次）')
                self._finish_cast({'outcome': None})
                if no_fish_rounds > 1:
                    return 'no_fish'
                self.timer.wait(2.0)
                continue

            duration = self._fight()
            if not self.running:
                return 'stopped'
            self._kill_sequence()
            outcome = self._wait_result()
            if self._bait_exhausted:
                return 'bait_exhausted' if self.running else 'stopped'
            if outcome == 'caught':
                fish_count += 1
                no_fish_rounds = 0
            self._finish_cast({'outcome': outcome, 'duration': round(duration, 1)})
            self.timer.wait(s['fish_wait'])
        return 'stopped'

    def _start_round(self):
        """有结算框就点「再钓一次」，否则点「开始钓鱼」"""
        frame = self._frame()
        if self.results.bait_dialog(frame):
            return  # 不点弹窗外的开始按钮，以免关掉需要处理的鱼饵列表。
        outcome, center = self.results.detect(frame)
        if center is not None:
            self.work.click_pixel(*center)
            self.timer.wait(2.0)           # 等进入抛竿场景
        else:
            self.work.click(self.settings['fish'])
            self.timer.wait(2.0)

    def _switch_bait(self, timeout=4.0):
        """等待按钮、有限重试，并以连续新帧确认列表已关闭；不把发出点击当作成功。"""
        self._phase('prepare', '更换鱼饵')
        start = time.perf_counter()
        last_version = -1
        attempts = closed_frames = 0
        clicked_at, closed_since = None, None
        while self.running and time.perf_counter() - start < timeout:
            now = time.perf_counter()
            with self.fish.image_lock:
                version, captured, frame = self.fish.frame_version, self.fish.capture_time, self.fish.image
            if version != last_version and frame is not None and 0 <= now - captured <= .45:
                last_version = version
                if self._check_bait_exhausted(frame):
                    return False
                dialog = self.results.bait_dialog(frame)
                if clicked_at is not None and captured > clicked_at and not dialog:
                    if closed_since is None:
                        closed_since = captured
                    closed_frames += 1
                    if closed_frames >= 2 and captured - closed_since >= .15:
                        self.log('换饵已确认：使用按钮点击后，鱼饵列表已关闭')
                        return True
                else:
                    closed_frames, closed_since = 0, None
                if dialog and attempts < 3 and (clicked_at is None or now - clicked_at >= .70):
                    buttons = self.results.bait_use_buttons(frame)
                    if buttons and self.running:
                        attempts += 1
                        clicked_at = time.perf_counter()
                        self.work.click_pixel(*buttons[0], hold=.05)
                        self.log(f'尝试使用列表中第一个可用鱼饵（{attempts}/3）')
            self.timer.wait(.05)
        if self.running:
            self.log('自动换饵未确认：未识别到可用按钮或列表仍未关闭，停止本轮以免空饵抛竿')
        return False

    def _cast_and_hook(self):
        """上滑抛竿，然后等咬钩并提竿。返回提竿方式；鱼饵不足时返回 'no_bait'"""
        s, fish = self.settings, self.fish
        if not self.running:
            return 'stopped'
        frame = self._frame()
        if self._check_bait_exhausted(frame):
            return 'bait_exhausted'
        if self.results.bait_dialog(frame):
            self.log('检测到鱼饵选择列表，需要先使用可用鱼饵')
            return 'no_bait'
        self._phase('cast', '抛竿')
        self.work.drag(s['fish'], Direction.UP, self.drag_distance)
        t_cast = time.perf_counter()
        self._phase('wait_bite', '等待咬钩')
        self.hook_latency = self.hook_timing.latency
        self.hook_timing.pending = None
        self._hook_entered = False
        tracker = HookTracker(latency=self.hook_latency, fallback_delay=self.hook_timing.fallback_delay)
        height = s['region'][1]
        last_version = -1
        last_bait_check = 0.0
        timeout = float(s['delay_s'])  # 最终保护直接采用界面设置，不能用隐藏下限覆盖。
        while self.running:
            now = time.perf_counter()
            observation = fish.snapshot()
            if observation['fishing']:
                self._hook_entered = True
                return '已进入遛鱼'
            decision = ''
            # 必须先使用新帧修正/取消预约，不能先按旧速度开火。
            if observation['version'] != last_version:
                last_version = observation['version']
                decision = tracker.feed(observation['time'], observation['pointer'], observation['zones'], height, now=now)
            if not decision:
                decision = tracker.due(now)
            if not decision:
                decision = tracker.protect(now)
            if decision:
                self._phase('hook', '提竿')
                self.hook_timing.begin(tracker, time.perf_counter(), decision)
                self.work.click(s['click'])
                return {'perfect': '按预测红心位置提竿', 'top': '按预测上绿区位置提竿',
                        'bottom': '按预测下绿区位置提竿',
                        'gauge_timer': f'量条已出现但指针未识别，按 {tracker.fallback_delay:.2f}s 保护点提竿',
                        'gone': '量条消失或连续丢失 5 帧，按最近轨迹或原补点保护提竿',
                        'late': '量条阶段超过 3.5s，最终保护补点'}[decision] + '（刺鱼效果以游戏显示为准）'
            if now - last_bait_check > 0.4:
                last_bait_check = now
                frame = self._frame()
                if self._check_bait_exhausted(frame):
                    return 'bait_exhausted'
                if self.results.bait_dialog(frame):
                    self.log('检测到鱼饵不足提示或鱼饵选择列表')
                    return 'no_bait'
            if now - t_cast >= timeout:
                self.work.click(s['click'])
                return f'未完成视觉提竿，按设置的备用延时 {timeout:g}s 保护提竿'
            self.timer.wait(0.002)
        return 'stopped'

    def _wait_fight_start(self, timeout=5.0):
        """提竿后等进入遛鱼；期间弹出脱钩结算则返回 False"""
        start = time.perf_counter()
        while self.running:
            observation = self.fish.snapshot()
            self.hook_timing.observe(observation, time.perf_counter())
            if observation['fishing']:
                self._hook_entered = True
                return True
            frame = self._frame()
            if self._check_bait_exhausted(frame):
                return False
            if self.results.detect(frame)[0] is not None:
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
        burst_gate = BurstGate()
        rhythm = ReelRhythm()
        last_version = -1
        ended_since = None
        while self.running:
            t = time.perf_counter()
            observation = fish.snapshot()
            fishing = observation['fishing'] and t - observation['time'] <= 0.45
            if observation['version'] != last_version:
                last_version = observation['version']
                if fishing:
                    self.ctl.on_frame(observation['time'], observation['force'])
            if fishing:
                ended_since = None
                if burst_gate.ready(observation, t):
                    work.burst(s['click'], self.drag_distance)
                    self.ctl.disturb_t = time.perf_counter()
                    self.log('爆发收线：能量已满，按住收线按钮向上滑动')
                    continue  # 手势后重新读取画面，避免依据手势前的状态接着摆竿或点击。
                elif self.ctl.allow(t, interval_scale=rhythm.scale):
                    work.reel_click(s['click'], rhythm.hold(self.ctl.click_gap(t)), self.ctl.on_click)
                    rhythm.advance()
                if observation['swing'] and t - last_swing > 1:
                    fish.is_swing = False
                    last_swing = t
                    work.drag(s['swing_p'], Direction.LEFT, self.drag_distance)
                    work.drag(s['swing_p'], Direction.RIGHT, self.drag_distance)
            else:
                if ended_since is None:
                    ended_since = t
                elif t - ended_since > 1.0 or fish.start_kill:
                    return t - start
            if t - start > self.MAX_FIGHT:
                self.log('遛鱼超时')
                return t - start
            self.timer.wait(0.003)
        return time.perf_counter() - start

    def _kill_sequence(self):
        """出现斩杀（方向按钮）界面时按提示依次点击"""
        fish = self.fish
        start = time.perf_counter()
        while self.running and not fish.start_kill and not fish.start_fish:
            if self.results.detect(self._frame())[0] is not None or time.perf_counter() - start > 4.0:
                return False
            self.timer.wait(0.02)
        if not self.running or not fish.start_kill:
            return False
        self._phase('kill', '斩杀')
        fish.kill_event.set()
        while fish.start_kill and self.running:
            res = fish.kill_res
            if res:
                self.log(f"斩杀：{''.join(res)}")
                self.work.kill(res)
                self.timer.wait(2)
                if not fish.start_kill:
                    break
            else:
                self.timer.wait(0.005)
        fish.kill_event.clear()
        self.timer.wait(1.5)
        return True

    def _peek_result(self):
        return self.results.detect(self._frame())[0]

    def _wait_result(self, timeout=8.0):
        self._phase('result', '结算')
        start = time.perf_counter()
        last_version = -1
        candidate, candidate_since, count = None, 0.0, 0
        saw_panel = False
        while self.running:
            with self.fish.image_lock:
                version, frame = self.fish.frame_version, self.fish.image
            if version != last_version:
                last_version = version
                if self._check_bait_exhausted(frame):
                    return None
                outcome, _ = self.results.detect(frame)
                saw_panel = saw_panel or outcome is not None
                if outcome in ('caught', 'broke', 'missed'):
                    if outcome != candidate:
                        candidate, candidate_since, count = outcome, time.perf_counter(), 0
                    count += 1
                    if count >= 2 and time.perf_counter() - candidate_since >= 0.05:
                        return candidate
                else:
                    candidate, count = None, 0
            if time.perf_counter() - start > timeout:
                return 'ended' if saw_panel else None
            self.timer.wait(0.05)
        return None

    def _finish_cast(self, stats):
        """汇总本竿数据，按结果调整张力上限，并通知界面保存"""
        stats.update(max_force=round(self.ctl.max_force, 3), clicks=self.ctl.n_clicks, model=self.ctl.model())
        fought = stats['outcome'] in ('caught', 'broke', 'ended', None) and stats.get('duration') is not None
        messages = self.hook_timing.on_result(stats['outcome'], self._hook_entered) if self.auto else []
        if self.auto and fought:
            self.tuner.ceiling, why = self.tuner.on_result(stats['outcome'], self.ctl.max_force,
                                                           self.ctl.overshoots)
            messages.append(why)
        self.settings['adaptive'] = {'ceiling': round(self.tuner.ceiling, 3), **self.ctl.model(),
                                    **self.hook_timing.model(),
                                    'policy_version': AdaptiveCeiling.POLICY_VERSION}
        label = {'caught': '上鱼！', 'broke': '鱼线断了', 'missed': '鱼脱钩了',
                 'ended': '已出现结算框，结果未确认', None: '未确认本竿结果'}[stats['outcome']]
        messages.append(label + f"（张力峰值 {stats['max_force']:.2f}，点击 {stats['clicks']} 次" +
                        (f"，用时 {stats['duration']:.1f}s" if 'duration' in stats else '') + '）')
        stats['messages'] = messages
        if self.on_cast_end:
            self.on_cast_end(dict(stats, adaptive=dict(self.settings['adaptive'])))
        else:
            for message in messages:
                self.log(message)
        return stats
