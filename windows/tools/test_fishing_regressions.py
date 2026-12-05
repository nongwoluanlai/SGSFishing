"""用户实机问题的回归测试；不连接模拟器、不点击游戏。

result_crab/burst_full 来自 MuMu Android 12 原生录帧；result_wide/hook_motion
来自用户提供的参考视频（宽屏结算画面、逐帧指针观测），用于复现旧代码的误判。
bait_list 来自 MuMu 原生录帧，复现缺少不足提示文字的鱼饵列表（顶部广播已遮挡）。
bait_exhausted 来自同一 MuMu 实例的全部鱼饵耗尽页面（顶部广播已遮挡）。
"""
import json
import os
import random
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import config
import scrcpy
from control import MuMuController, ReelRhythm
from hook import HookTiming, HookTracker
from result import ResultDetector
from runner import BurstGate, FishingRunner
from tension import AdaptiveCeiling, TensionController
from ui import FishingApp, Session


def sample(name):
    return cv2.imdecode(np.fromfile(ROOT / 'tools' / 'samples' / name, np.uint8), cv2.IMREAD_COLOR)


class FishingRegressions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {'FISHING_CONFIG': str(Path(self.tmp.name) / 'config.yaml')})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def runner(self, **extra):
        settings = config.default_settings()
        settings.update(region=(800, 448), **extra)
        return FishingRunner(settings, SimpleNamespace(default_hook_latency=0.04), SimpleNamespace(), log=lambda _: None)

    def test_real_catches_with_different_prices_and_resolutions(self):
        for name in ('result_catch.png', 'result_crab.jpg', 'result_wide.jpg'):
            frame = sample(name)
            for factor in (1, 2, 3.2):
                with self.subTest(name=name, factor=factor):
                    enlarged = cv2.resize(frame, None, fx=factor, fy=factor)
                    outcome, center = ResultDetector(enlarged.shape[1], enlarged.shape[0]).detect(enlarged)
                    self.assertEqual(outcome, 'caught')
                    self.assertGreater(center[1], enlarged.shape[0] * .7)

    def test_result_negatives_and_ambiguous_panel(self):
        detector = ResultDetector(800, 448)
        for name, expected in [('result_broke.jpg', 'broke'), ('result_missed.jpg', 'missed'),
                               ('pond.jpg', None), ('fight_high.jpg', None), ('burst_full.jpg', None)]:
            with self.subTest(name=name):
                self.assertEqual(detector.detect(sample(name))[0], expected)
        frame = sample('result_crab.jpg')
        frame[190:242, 330:580] = 0
        self.assertEqual(detector.detect(frame)[0], 'ended')

    def test_full_energy_bursts_even_at_low_tension(self):
        from fish import Fish
        fish = Fish(config.default_settings())
        try:
            frame = sample('burst_full.jpg')
            fish.init_frame(frame.shape[:2])
            force, energy = fish.detect_force(frame), fish.detect_ciyu(frame)
            self.assertLess(force, .55)
            self.assertGreaterEqual(energy, .98)
            gate = BurstGate()
            obs = dict(version=1, time=1., burst=energy, force=force, fishing=True)
            self.assertFalse(gate.ready(obs, 1.))
            obs.update(version=2, time=1.04)
            self.assertTrue(gate.ready(obs, 1.04))
        finally:
            fish.stop()

    def test_burst_requires_fresh_frames_and_obeys_cooldown(self):
        gate = BurstGate()
        obs = dict(version=1, time=1., burst=1., fishing=True)
        self.assertFalse(gate.ready(obs, 1.))
        self.assertFalse(gate.ready(obs, 1.01))
        obs.update(version=2, time=1.04)
        self.assertTrue(gate.ready(obs, 1.04))
        obs.update(version=3, time=1.1)
        self.assertFalse(gate.ready(obs, 1.1))
        obs.update(version=4, time=1.14)
        self.assertFalse(gate.ready(obs, 1.14))
        self.assertFalse(gate.ready(dict(obs, version=5), 2.5))
        self.assertFalse(gate.ready(dict(obs, version=6, time=3., burst=.95), 3.))

    def test_fight_sends_burst_gesture_at_low_ceiling(self):
        runner = self.runner(adaptive={'ceiling': .55, 'policy_version': 2})
        clock, version, gestures = [1.], [0], []
        def observation():
            version[0] += 1
            return dict(version=version[0], time=clock[0], burst=1., force=.42,
                        fishing=not gestures, swing=False)
        runner.fish = SimpleNamespace(snapshot=observation, start_kill=False)
        runner.work = SimpleNamespace(burst=lambda *args: gestures.append(args),
                                      reel_click=lambda pos, hold, on_down: on_down(clock[0]))
        runner.timer = SimpleNamespace(wait=lambda delay: clock.__setitem__(0, clock[0] + max(delay, .04)))
        with patch('runner.time.perf_counter', side_effect=lambda: clock[0]):
            runner._fight()
        self.assertEqual(len(gestures), 1)
        self.assertEqual(gestures[0][0], runner.settings['click'])

    def test_fish_publishes_complete_observations(self):
        from fish import Fish
        fish = Fish(config.default_settings())
        entered, release = threading.Event(), threading.Event()
        def delay_energy(_):
            entered.set()
            release.wait(2)
            return 1.
        try:
            with patch.object(fish, 'detect_ciyu', side_effect=delay_energy):
                fish.update_frame(sample('burst_full.jpg'))
                self.assertTrue(entered.wait(2))
                before = fish.snapshot()
                self.assertEqual(before['version'], 0)
                self.assertFalse(before['fishing'])
                release.set()
                deadline = time.perf_counter() + 2
                while fish.snapshot()['version'] == 0 and time.perf_counter() < deadline:
                    time.sleep(.005)
            after = fish.snapshot()
            self.assertEqual(after['version'], 1)
            self.assertEqual(after['time'], fish.capture_time)
            self.assertTrue(after['fishing'])
            self.assertEqual(after['burst'], 1.)
        finally:
            release.set()
            fish.stop()

    def test_finisher_detection_survives_transition_frames(self):
        from fish import Fish
        fish = Fish(config.default_settings())
        try:
            with patch.object(fish, 'detect_finish', side_effect=[True, False, False]), \
                    patch.object(fish, 'detect_kill', side_effect=[False, False, True]), \
                    patch.object(fish, 'match_kill', return_value=[]):
                for version in range(1, 6):
                    fish.update_frame(sample('fight_mid.jpg'))
                    deadline = time.perf_counter() + 2
                    while fish.snapshot()['version'] < version and time.perf_counter() < deadline:
                        time.sleep(.005)
                    self.assertEqual(fish.snapshot()['version'], version)
                self.assertTrue(fish.snapshot()['kill'])
        finally:
            fish.stop()

    def test_burst_holds_then_moves_and_releases_same_finger(self):
        settings = config.default_settings()
        settings['region'] = (800, 448)
        events = []
        control = SimpleNamespace(touch=lambda *args: events.append(args))
        work = MuMuController(SimpleNamespace(control=control), settings)
        waits = []
        work.timer = SimpleNamespace(wait=waits.append)
        work.burst(settings['click'], 80)
        self.assertEqual(events[0][2], scrcpy.ACTION_DOWN)
        self.assertTrue(all(e[2] == scrcpy.ACTION_MOVE for e in events[1:-1]))
        self.assertEqual(events[-1][2], scrcpy.ACTION_UP)
        self.assertTrue(all(e[3] == 1 and e[0] == events[0][0] for e in events))
        self.assertEqual(events[0][1] - events[-1][1], 80)
        self.assertGreaterEqual(waits[0], .08)

    def test_burst_releases_on_input_error(self):
        settings = dict(config.default_settings(), region=(800, 448))
        events = []
        def touch(*args):
            events.append(args)
            if args[2] == scrcpy.ACTION_MOVE:
                raise RuntimeError('device disconnected')
        work = MuMuController(SimpleNamespace(control=SimpleNamespace(touch=touch)), settings)
        work.timer = SimpleNamespace(wait=lambda _: None)
        with self.assertRaises(RuntimeError):
            work.burst(settings['click'], 80)
        self.assertEqual(events[-1][2], scrcpy.ACTION_UP)

    def test_unknown_and_missed_never_penalize_ceiling(self):
        tuner = AdaptiveCeiling(.85, .84)
        for outcome in ('ended', None, 'missed') * 12:
            value, message = tuner.on_result(outcome, .97, 5)
            self.assertEqual(value, .84)
            self.assertNotIn('未上鱼', message)
            self.assertNotIn('断线', message)

    def test_safe_catch_recovers_low_ceiling_and_delta_is_actual(self):
        tuner = AdaptiveCeiling(.85, .55)
        value, _ = tuner.on_result('caught', .77, 5)
        self.assertAlmostEqual(value, .58)
        tuner.ceiling = .84
        _, message = tuner.on_result('caught', .82, 0)
        self.assertIn('+0.01', message)
        value, _ = tuner.on_result('broke', .97, 3)
        self.assertAlmostEqual(value, .78)

    def test_legacy_learning_resets_once_and_respects_user_limit(self):
        settings = dict(config.default_settings(), progress_tracking=.7, adaptive={'ceiling': .55})
        self.assertAlmostEqual(AdaptiveCeiling.from_settings(settings).ceiling, .7)
        settings['adaptive']['policy_version'] = 2
        self.assertAlmostEqual(AdaptiveCeiling.from_settings(settings).ceiling, .55)
        saved = config.sanitize(settings)
        self.assertEqual(saved['adaptive']['policy_version'], 2)

    def test_summary_counts_and_logs_share_telemetry(self):
        app = FishingApp()
        runner = self.runner(adaptive={'ceiling': .84, 'policy_version': 2})
        runner.on_cast_end = app.count_cast
        app.session = SimpleNamespace(runner=runner)
        app.settings = runner.settings
        runner.ctl.max_force = .77
        for number, outcome in enumerate(['caught', 'ended', 'broke', 'missed', None], 1):
            runner.current_cast = number
            runner._finish_cast({'outcome': outcome, 'duration': 10.})
        packet = app.telemetry()
        st = packet['state']
        self.assertEqual(st['casts'], 5)
        self.assertEqual(st['current_cast'], 5)
        self.assertEqual([st[k] for k in ('caught', 'broke', 'missed', 'unknown')], [1, 1, 1, 2])
        self.assertEqual(st['casts'], sum(st[k] for k in ('caught', 'broke', 'missed', 'unknown')))
        self.assertTrue(any('上鱼！' in line[2] for line in packet['lines']))
        self.assertTrue(any('结果未确认' in line[2] for line in packet['lines']))
        self.assertEqual(app.telemetry(packet['next'])['lines'], [])

    def test_result_waits_for_title_and_multiple_fresh_frames(self):
        runner = self.runner()
        clock = [0.]
        frames = ['ended', 'ended', 'caught', 'caught', 'caught']
        fish = SimpleNamespace(image_lock=threading.Lock(), frame_version=0, image=frames[0])
        runner.fish = fish
        runner.results = SimpleNamespace(detect=lambda frame: (frame, (1, 1)), bait_exhausted=lambda _: False)
        def advance(delay):
            clock[0] += delay
            fish.frame_version += 1
            fish.image = frames[min(fish.frame_version, len(frames) - 1)]
        runner.timer = SimpleNamespace(wait=advance)
        with patch('runner.time.perf_counter', side_effect=lambda: clock[0]):
            self.assertEqual(runner._wait_result(timeout=.5), 'caught')
        self.assertGreaterEqual(fish.frame_version, 3)

    def test_single_frozen_result_is_not_confirmed(self):
        runner = self.runner()
        clock = [0.]
        runner.fish = SimpleNamespace(image_lock=threading.Lock(), frame_version=1, image='caught')
        runner.results = SimpleNamespace(detect=lambda frame: (frame, (1, 1)), bait_exhausted=lambda _: False)
        runner.timer = SimpleNamespace(wait=lambda delay: clock.__setitem__(0, clock[0] + delay))
        with patch('runner.time.perf_counter', side_effect=lambda: clock[0]):
            self.assertEqual(runner._wait_result(timeout=.2), 'ended')

    def test_hook_compensates_processing_age_across_speeds(self):
        zones = [(190, 212), (238, 260)]
        for speed in (80., 240., 600., -80., -240., -600.):
            for age in (0., .06, .12):
                for fps in (10., 30.):
                    with self.subTest(speed=speed, age=age, fps=fps):
                        tracker = HookTracker(latency=.04)
                        def position(t):
                            travel = abs(speed) * t % 480.
                            offset = travel if travel <= 240. else 480. - travel
                            return 100. + offset if speed > 0 else 340. - offset
                        frame_index, fired = -1, None
                        for now in np.arange(age, 4., .002):
                            index = int((now - age + 1e-8) * fps)
                            decision = ''
                            if index != frame_index:
                                frame_index = index
                                t = index / fps
                                decision = tracker.feed(t, position(t), zones, 448, now=now)
                            decision = decision or tracker.due(now)
                            if decision:
                                fired = position(now + .04)
                                break
                        self.assertIsNotNone(fired)
                        self.assertTrue(190 <= fired <= 260, fired)

    def test_hook_missing_stale_and_reversed_frames_cancel_appointment(self):
        zones = [(190, 212), (238, 260)]
        for mode in ('missing', 'stale', 'reverse'):
            with self.subTest(mode=mode):
                tracker = HookTracker(latency=.04)
                tracker.feed(0., 170., zones, 448)
                tracker.feed(.1, 194., zones, 448)
                self.assertIsNotNone(tracker.fire_at)
                if mode == 'missing':
                    self.assertEqual(tracker.feed(.15, None, [], 448), '')
                elif mode == 'reverse':
                    self.assertEqual(tracker.feed(.16, 180., zones, 448), '')
                self.assertEqual(tracker.due(.4 if mode == 'stale' else .19), '')

    def test_hook_does_not_guess_motion_from_one_or_static_frames(self):
        tracker = HookTracker(latency=.04)
        zones = [(190, 212), (238, 260)]
        for i in range(30):
            self.assertEqual(tracker.feed(i / 30, 205., zones, 448), '')
            self.assertEqual(tracker.due(i / 30), '')

    def test_hook_replays_reference_video_motion(self):
        rows = json.loads((ROOT / 'tools/samples/hook_motion.json').read_text())
        tracker = HookTracker(latency=.04)
        fired = None
        for i, row in enumerate(rows):
            now = row['t'] + .06
            decision = tracker.feed(row['t'], row['pointer'], row['zones'], row['height'], now=now)
            if decision or tracker.due(now):
                fired = now
                break
            if i + 1 < len(rows) and tracker.fire_at is not None and tracker.fire_at < rows[i + 1]['t'] + .06:
                scheduled = tracker.fire_at
                fired = scheduled if tracker.due(scheduled) else None
                if fired is not None:
                    break
        self.assertIsNotNone(fired)
        landing = float(np.interp(fired + .04, [r['t'] for r in rows], [r['pointer'] for r in rows]))
        self.assertTrue(606 <= landing <= 679, landing)

    def test_hook_original_protection_points_and_one_shot(self):
        zones = [(190, 212), (238, 260)]
        tracker = HookTracker(.04)
        tracker.feed(1., None, zones, 448)
        tracker.feed(1.59, None, zones, 448)
        self.assertEqual(tracker.protect(1.59), '')
        tracker.feed(1.60, None, zones, 448)
        self.assertEqual(tracker.protect(1.60), 'gauge_timer')
        self.assertEqual(tracker.protect(1.61), '')
        tracker = HookTracker(.04)
        tracker.feed(1., 100., zones, 448)
        for i in range(1, 5):
            tracker.feed(1. + i / 30, None, zones, 448)
            self.assertEqual(tracker.protect(1. + i / 30), '')
        tracker.feed(1.17, None, zones, 448)
        self.assertEqual(tracker.protect(1.17), 'gone')
        tracker = HookTracker(.04)
        tracker.feed(1., 100., zones, 448)
        tracker.feed(1.04, None, [], 448)
        self.assertEqual(tracker.protect(1.04), 'gone')
        tracker = HookTracker(.04)
        tracker.feed(1., 100., zones, 448)
        tracker.feed(4.49, 100., zones, 448)
        self.assertEqual(tracker.protect(4.49), '')
        tracker.feed(4.50, 100., zones, 448)
        self.assertEqual(tracker.protect(4.50), 'late')

    def test_hook_lost_pointer_uses_recent_center_time(self):
        tracker = HookTracker(.04)
        zones = [(190, 212), (238, 260)]
        for t, y in [(0., 150.), (.1, 174.), (.2, 198.)]:
            tracker.feed(t, y, zones, 448)
        center_at = tracker.center_at
        self.assertIsNotNone(center_at)
        for t in (.21, .22, .23, .24, .25):
            tracker.feed(t, None, zones, 448)
            self.assertEqual(tracker.protect(t), '')
        self.assertEqual(tracker.protect(center_at), 'gone')
        self.assertAlmostEqual(150 + 240 * (center_at + .04), 225.)
        # 画面停更不按过期轨迹点击；最终备用延时由 runner 独立保留。
        tracker = HookTracker(.04)
        tracker.feed(1., None, zones, 448)
        self.assertEqual(tracker.protect(2.), '')

    def test_runner_retains_gauge_and_final_blind_timeouts(self):
        self.assertEqual(config.default_settings()['delay_s'], 6)
        cases = [('gauge', None, '0.60s', .60), ('static', None, '3.5s', 3.5),
                 ('blind', None, '备用延时 6s', 6.),
                 *[('blind', delay, f'备用延时 {delay:g}s', delay) for delay in (1., 2.4, 8.5, 15.)]]
        for mode, delay, expected, elapsed in cases:
            with self.subTest(mode=mode, delay=delay):
                runner = self.runner(**({'delay_s': delay} if delay is not None else {}))
                clock, clicks = [10.], []
                def observation():
                    return dict(version=round(clock[0] * 100), time=clock[0], fishing=False,
                                pointer=100. if mode == 'static' else None,
                                zones=[] if mode == 'blind' else [(190, 212), (238, 260)])
                runner.fish = SimpleNamespace(snapshot=observation, image_lock=threading.Lock(), image=None)
                runner.results = SimpleNamespace(bait_dialog=lambda _: False, bait_exhausted=lambda _: False)
                runner.work = SimpleNamespace(drag=lambda *args: None,
                                              click=lambda _: clicks.append(clock[0]))
                runner.timer = SimpleNamespace(wait=lambda _: clock.__setitem__(0, clock[0] + .02))
                with patch('runner.time.perf_counter', side_effect=lambda: clock[0]):
                    how = runner._cast_and_hook()
                self.assertIn(expected, how)
                self.assertEqual(len(clicks), 1)
                self.assertTrue(elapsed <= clicks[0] - 10. <= elapsed + .021)

    @staticmethod
    def hook_attempt(timing, actual_latency=.10, direction=1, reason='perfect', observe=True):
        # 匀速轨迹的真实红心为 225；命令到游戏停针延迟由仿真给出。
        speed = 240. * direction
        start = 100. if direction > 0 else 350.
        click = (225. - start) / speed - timing.latency
        tracker = HookTracker(timing.latency)
        for t in np.linspace(click - .20, click - .02, 6):
            tracker.feed(t, start + speed * t, [(190, 212), (238, 260)], 448)
        tracker.gauge_first_t = 0.
        timing.begin(tracker, click, reason)
        landing = start + speed * (click + actual_latency)
        if observe:
            for i, delay in enumerate((.01, .05, .09), 1):
                t = click + actual_latency + delay
                timing.observe(dict(version=i, time=t, pointer=landing,
                                    zones=[(190, 212), (238, 260)]), t + .02)
        return landing

    def test_hook_learning_converges_to_center_in_both_directions(self):
        for direction in (1, -1):
            with self.subTest(direction=direction):
                timing = HookTiming(.04, 448, 800)
                errors = []
                for _ in range(18):
                    landing = self.hook_attempt(timing, direction=direction)
                    errors.append(abs(landing - 225.))
                    before = timing.latency
                    messages = timing.on_result('caught', True)
                    self.assertTrue(messages)
                    self.assertLessEqual(abs(timing.latency - before), .008001)
                self.assertLess(errors[-1], 1.)
                self.assertGreater(errors[0], 10.)
                self.assertEqual(timing.n_latency, 18)
                self.assertLessEqual(abs(timing.fallback_delay - (125 / 240 - .1)), .01)

    def test_hook_unknown_failure_and_moving_pointer_do_not_teach_latency(self):
        for outcome, entered in [('ended', True), (None, True), ('caught', False), ('missed', False)]:
            timing = HookTiming(.04, 448, 800)
            self.hook_attempt(timing)
            before = timing.model()
            self.assertEqual(timing.on_result(outcome, entered), [])
            self.assertEqual(timing.model(), before)
        for mode in ('absent', 'moving', 'duplicate', 'stale', 'wrong_zone'):
            with self.subTest(mode=mode):
                timing = HookTiming(.04, 448, 800)
                self.hook_attempt(timing, observe=False)
                click = timing.pending['click']
                for i in range(4):
                    t = click + .11 + .04 * i
                    zones = [(190, 212), (238, 260)]
                    if mode == 'wrong_zone':
                        zones = [(100, 122), (148, 170)]
                    timing.observe(dict(version=1 if mode == 'duplicate' else i, time=t,
                                        pointer=None if mode == 'absent' else 239.4 + (8 * i if mode == 'moving' else 0),
                                        zones=zones), t + (.3 if mode == 'stale' else 0))
                timing.on_result('caught', True)
                self.assertEqual(timing.n_latency, 0)
                self.assertEqual(timing.latency, .04)

    def test_hook_learned_timeout_reverts_on_failed_protection(self):
        timing = HookTiming(.04, 448, 800)
        timing.n_timer, timing.timer = 20, .44
        tracker = HookTracker(.04, fallback_delay=timing.fallback_delay)
        tracker.feed(0., None, [(190, 212), (238, 260)], 448)
        tracker.feed(.44, None, [(190, 212), (238, 260)], 448)
        self.assertEqual(tracker.protect(.44), 'gauge_timer')
        timing.begin(tracker, .44, 'gauge_timer')
        self.assertTrue(timing.on_result('missed', False))
        self.assertEqual(timing.n_timer, 1)
        self.assertEqual(timing.fallback_delay, .60)

    def test_hook_inconsistent_center_times_restore_original_protection(self):
        timing = HookTiming(.04, 448, 800)
        for _ in range(4):
            self.hook_attempt(timing)
            timing.on_result('caught', True)
        self.assertLess(timing.fallback_delay, .60)
        self.hook_attempt(timing)
        timing.pending['gauge'] -= .30
        timing.on_result('caught', True)
        self.assertEqual(timing.n_timer, 1)
        self.assertEqual(timing.fallback_delay, .60)

    def test_hook_lost_pointer_retains_motion_for_feedback(self):
        timing = HookTiming(.04, 448, 800)
        tracker = HookTracker(.04)
        zones = [(190, 212), (238, 260)]
        for t in (0., .04, .08, .12, .16, .20):
            tracker.feed(t, 150. + 240. * t, zones, 448)
        center_at = tracker.center_at
        for t in (.21, .22, .23, .24, .25):
            tracker.feed(t, None, zones, 448)
        self.assertFalse(tracker.track)
        self.assertEqual(tracker.protect(center_at), 'gone')
        timing.begin(tracker, center_at, 'gone')
        self.assertIn('speed', timing.pending)
        self.assertEqual(timing.on_result('missed', True), [])

    def test_hook_stop_learning_at_high_frame_rates_and_rejects_long_gaps(self):
        for fps in (10, 30, 60, 120):
            timing = HookTiming(.04, 448, 800)
            landing = self.hook_attempt(timing, observe=False)
            click = timing.pending['click']
            for i, t in enumerate(np.arange(click + .11, click + .45, 1 / fps)):
                timing.observe(dict(version=i, time=t, pointer=landing,
                                    zones=[(190, 212), (238, 260)]), t)
            timing.on_result('caught', True)
            self.assertEqual(timing.n_latency, 1, fps)
        timing = HookTiming(.04, 448, 800)
        landing = self.hook_attempt(timing, observe=False)
        click = timing.pending['click']
        for i, delay in enumerate((.11, .40, .70)):
            timing.observe(dict(version=i, time=click + delay, pointer=landing,
                                zones=[(190, 212), (238, 260)]), click + delay)
        timing.on_result('caught', True)
        self.assertEqual(timing.n_latency, 0)

    def test_hook_model_persistence_and_changed_profile_reset(self):
        timing = HookTiming(.04, 448, 800)
        self.hook_attempt(timing)
        timing.on_result('caught', True)
        config.write(dict(config.default_settings(), adaptive=timing.model()))
        saved, error = config.read()
        self.assertIsNone(error)
        loaded = HookTiming(.04, 448, 800, saved['adaptive'])
        self.assertEqual(loaded.model(), timing.model())
        for base, height, width, offset in [(.095, 448, 800, 0), (.04, 900, 1600, 0),
                                             (.04, 448, 800, .02)]:
            reset = HookTiming(base, height, width, saved['adaptive'], offset)
            self.assertEqual(reset.bias, 0.)
            self.assertEqual(reset.fallback_delay, .60)
        bad = config.sanitize({'adaptive': {'hook_bias': 'nan', 'hook_timer': 'bad', 'g': .02}})
        self.assertEqual(bad['adaptive'], {'g': .02})

    def test_runner_observes_stopped_pointer_before_fight(self):
        runner = self.runner()
        self.hook_attempt(runner.hook_timing, observe=False)
        p = runner.hook_timing.pending
        clock, version = [p['click'] + .11], [0]
        landing = p['y'] + p['speed'] * (p['click'] + .10 - p['t'])
        def observation():
            version[0] += 1
            return dict(version=version[0], time=clock[0], pointer=landing,
                        zones=[(190, 212), (238, 260)], fishing=version[0] > 5)
        runner.fish = SimpleNamespace(snapshot=observation, image_lock=threading.Lock(), image=None)
        runner.results = SimpleNamespace(detect=lambda _: (None, None), bait_exhausted=lambda _: False)
        runner.timer = SimpleNamespace(wait=lambda delay: clock.__setitem__(0, clock[0] + delay))
        with patch('runner.time.perf_counter', side_effect=lambda: clock[0]):
            self.assertTrue(runner._wait_fight_start())
        self.assertTrue(runner._hook_entered)
        runner._finish_cast({'outcome': 'caught', 'duration': 10.})
        self.assertEqual(runner.hook_timing.n_latency, 1)
        self.assertEqual(runner.settings['adaptive']['hook_n_latency'], 1)

    def test_reel_rhythm_is_bounded_balanced_and_variable(self):
        rhythm = ReelRhythm(random.Random(13))
        scales, holds = [], []
        for _ in range(200):
            rhythm.advance()
            scales.append(rhythm.scale)
            holds.append(rhythm.hold(.10))
        self.assertAlmostEqual(sum(scales) / len(scales), 1.)
        self.assertTrue(all(.92 <= scale <= 1.08 for scale in scales))
        self.assertGreater(max(holds) - min(holds), .005)
        self.assertTrue(all(.008 <= hold <= .040 for hold in holds))

    def test_reel_press_records_down_before_wait_and_releases_on_error(self):
        events = []
        client = SimpleNamespace(control=SimpleNamespace(touch=lambda *args: events.append(args)))
        work = MuMuController(client, dict(config.default_settings(), region=(800, 448)))
        work.timer = SimpleNamespace(wait=lambda delay: events.append(('wait', delay)))
        work.reel_click((.8, .8), .03, lambda t: events.append(('registered', t)))
        self.assertEqual(events[0][2], scrcpy.ACTION_DOWN)
        self.assertEqual(events[1][0], 'registered')
        self.assertEqual(events[2], ('wait', .03))
        self.assertEqual(events[3][2], scrcpy.ACTION_UP)
        self.assertEqual(events[0][:2], events[3][:2])
        events.clear()
        work.timer = SimpleNamespace(wait=lambda _: (_ for _ in ()).throw(RuntimeError('input interrupted')))
        with self.assertRaises(RuntimeError):
            work.reel_click((.8, .8), .02, lambda _: None)
        self.assertEqual(events[-1][2:], (scrcpy.ACTION_UP, 1))

    def test_reel_variation_never_bypasses_tension_age_or_minimum_interval(self):
        ctl = TensionController(.84)
        ctl.load_model({'g': .02, 'L': .12})
        ctl.reset(.84)
        ctl.on_frame(1., .82)
        self.assertFalse(ctl.allow(1.01, interval_scale=.92))
        self.assertFalse(ctl.allow(1.6, interval_scale=.92))
        ctl.on_frame(2., .1)
        ctl.on_click(2.)
        self.assertFalse(ctl.allow(2.01, interval_scale=.92))

    def test_reel_variation_preserves_control_throughput_and_safety(self):
        def simulate(dynamic, gain, latency):
            ctl = TensionController(.84)
            rhythm = ReelRhythm(random.Random(7))
            queue, forces = [], []
            force, blocked_until, next_frame = 0., 0., 0.
            dt = .003
            for t in np.arange(0., 20., dt):
                arrived = [c for c in queue if c <= t]
                force = max(0., force * (1 - .18 * dt) + gain * len(arrived))
                queue = [c for c in queue if c > t]
                if t >= next_frame:
                    ctl.on_frame(t, force)
                    next_frame += 1 / 30
                if t >= blocked_until and ctl.allow(t, rhythm.scale if dynamic else 1.):
                    ctl.on_click(t)
                    queue.append(t + latency)
                    if dynamic:
                        blocked_until = t + rhythm.hold(ctl.click_gap(t))
                        rhythm.advance()
                forces.append(force)
            return ctl.n_clicks, max(forces), sum(forces[-2000:]) / 2000
        for gain, latency in [(.02, .12), (.04, .18), (.02, .30)]:
            plain, dynamic = simulate(False, gain, latency), simulate(True, gain, latency)
            with self.subTest(gain=gain, latency=latency):
                self.assertLess(dynamic[1], .95)
                self.assertLessEqual(abs(dynamic[0] / plain[0] - 1), .05)
                self.assertLessEqual(abs(dynamic[2] - plain[2]), .03)

    def test_bait_list_without_shortage_text_at_native_resolutions(self):
        frame = sample('bait_list.jpg')
        for width, height in [(800, 450), (1600, 900), (2560, 1440)]:
            image = cv2.resize(frame, (width, height))
            detector = ResultDetector(width, height)
            with self.subTest(size=(width, height)):
                self.assertFalse(detector.bait_empty(image))
                self.assertTrue(detector.bait_dialog(image))
                buttons = detector.bait_use_buttons(image)
                self.assertEqual(len(buttons), 3)
                self.assertAlmostEqual(buttons[0][0] / width, 492 / 800, delta=.006)
                self.assertAlmostEqual(buttons[0][1] / height, 118 / 450, delta=.006)
        # 只剩一个可用鱼饵时也应识别，不依赖固定条目数量。
        frame[170:235, 440:540] = 0
        frame[255:325, 440:540] = 0
        self.assertEqual(len(ResultDetector(800, 450).bait_use_buttons(frame)), 1)
        self.assertTrue(ResultDetector(800, 450).bait_dialog(frame))

    def test_bait_original_shortage_text_and_dialog_negatives(self):
        detector = ResultDetector(800, 448)
        self.assertTrue(detector.bait_dialog(sample('bait_empty.jpg')))
        text_only = sample('bait_empty.jpg')
        text_only[90:320, 440:540] = 0
        self.assertTrue(detector.bait_empty(text_only))
        self.assertTrue(detector.bait_dialog(text_only))
        for name in ('pond.jpg', 'pond_no_bait.jpg', 'result_crab.jpg', 'fight_mid.jpg', 'hook_gauge.jpg'):
            self.assertFalse(detector.bait_dialog(sample(name)), name)
        unrelated = np.zeros((448, 800, 3), np.uint8)
        tpl = detector.templates['bait_use']
        unrelated[100:100 + tpl.shape[0], 450:450 + tpl.shape[1]] = tpl
        self.assertFalse(detector.bait_dialog(unrelated))

    def bait_runner(self, mode):
        runner = self.runner()
        clock, clicks, messages = [10.], [], []
        runner.log = messages.append
        fish = SimpleNamespace(image_lock=threading.Lock(), frame_version=1, capture_time=10.,
                               image='exhausted' if mode == 'exhausted' else 'loading' if mode == 'delayed' else 'list')
        runner.fish = fish
        runner.results = SimpleNamespace(bait_dialog=lambda f: f in ('loading', 'list', 'exhausted'),
                                         bait_exhausted=lambda f: f == 'exhausted',
                                         bait_use_buttons=lambda f: [(492, 118)] if f == 'list' else [],
                                         detect=lambda f: (None, None))
        def click(x, y, hold=0.):
            clicks.append((clock[0], x, y, hold))
        runner.work = SimpleNamespace(click_pixel=click)
        def advance(delay):
            clock[0] += delay
            if mode == 'stop':
                runner.stop()
            if mode == 'frozen':
                return
            fish.frame_version += 1
            fish.capture_time = clock[0]
            if mode == 'delayed' and clock[0] < 10.35:
                fish.image = 'loading'
            else:
                required = 2 if mode == 'retry' else 1
                closed = (mode not in ('ignored', 'no_buttons') and len(clicks) >= required
                          and clock[0] - clicks[-1][0] >= .10)
                fish.image = ('exhausted' if closed and mode == 'exhaust_after_click' else
                              'pond' if closed else 'loading' if mode == 'no_buttons' else 'list')
        runner.timer = SimpleNamespace(wait=advance)
        return runner, clock, clicks, messages

    def test_bait_waits_for_buttons_retries_and_confirms_new_frames(self):
        for mode, count in [('delayed', 1), ('retry', 2)]:
            with self.subTest(mode=mode):
                runner, clock, clicks, messages = self.bait_runner(mode)
                with patch('runner.time.perf_counter', side_effect=lambda: clock[0]):
                    self.assertTrue(runner._switch_bait())
                self.assertEqual(len(clicks), count)
                self.assertTrue(all(c[1:] == (492, 118, .05) for c in clicks))
                self.assertGreaterEqual(clock[0] - clicks[-1][0], .25)
                self.assertTrue(any('换饵已确认' in m for m in messages))

    def test_bait_failure_stop_and_frozen_frames_do_not_claim_success(self):
        for mode, count in [('ignored', 3), ('frozen', 1), ('no_buttons', 0), ('stop', 1)]:
            with self.subTest(mode=mode):
                runner, clock, clicks, messages = self.bait_runner(mode)
                if mode == 'no_buttons':
                    runner.fish.image = 'loading'
                with patch('runner.time.perf_counter', side_effect=lambda: clock[0]):
                    self.assertFalse(runner._switch_bait())
                self.assertEqual(len(clicks), count)
                self.assertFalse(any('换饵已确认' in m for m in messages))

    def test_bait_dialog_is_handled_before_cast_and_can_be_disabled(self):
        runner, clock, clicks, _ = self.bait_runner('ignored')
        with patch('runner.time.perf_counter', side_effect=lambda: clock[0]):
            runner._start_round()
            self.assertEqual(runner._cast_and_hook(), 'no_bait')
            runner.settings['auto_switch_bait'] = False
            self.assertEqual(runner.run(), 'no_bait')
        self.assertEqual(clicks, [])

    def test_bait_run_recasts_only_after_confirmation_and_stops_on_failure(self):
        for mode in ('delayed', 'ignored'):
            runner, clock, clicks, messages = self.bait_runner(mode)
            runner.max_casts = 1
            runner._cast_and_hook = Mock(side_effect=['no_bait', 'test_hook'])
            runner._wait_fight_start = Mock(return_value=True)
            runner._fight = Mock(return_value=1.)
            runner._kill_sequence = Mock()
            runner._wait_result = Mock(return_value='caught')
            with patch('runner.time.perf_counter', side_effect=lambda: clock[0]):
                outcome = runner.run()
            self.assertEqual(outcome, 'max_casts' if mode == 'delayed' else 'no_bait')
            self.assertEqual(runner._cast_and_hook.call_count, 2 if mode == 'delayed' else 1)

    def test_bait_repeated_shortage_after_selection_has_bounded_retries(self):
        runner, clock, _, _ = self.bait_runner('delayed')
        runner._cast_and_hook = Mock(return_value='no_bait')
        runner._switch_bait = Mock(return_value=True)
        with patch('runner.time.perf_counter', side_effect=lambda: clock[0]):
            self.assertEqual(runner.run(), 'no_bait')
        self.assertEqual(runner._switch_bait.call_count, 3)
        self.assertEqual(runner._cast_and_hook.call_count, 4)

    def test_bait_button_hold_releases_finger_when_interrupted(self):
        events = []
        work = MuMuController(SimpleNamespace(control=SimpleNamespace(touch=lambda *args: events.append(args))),
                              dict(config.default_settings(), region=(800, 448)))
        work.timer = SimpleNamespace(wait=lambda _: (_ for _ in ()).throw(RuntimeError('input interrupted')))
        with self.assertRaises(RuntimeError):
            work.click_pixel(492, 118, hold=.05)
        self.assertEqual(events, [(492, 118, scrcpy.ACTION_DOWN, 1), (492, 118, scrcpy.ACTION_UP, 1)])

    def test_all_bait_exhausted_image_and_partial_inventory_negatives(self):
        frame = sample('bait_exhausted.jpg')
        for width, height in [(800, 450), (1600, 900), (2560, 1440)]:
            image = cv2.resize(frame, (width, height))
            detector = ResultDetector(width, height)
            with self.subTest(size=(width, height)):
                self.assertTrue(detector.bait_exhausted(image))
                self.assertTrue(detector.bait_dialog(image))
                self.assertEqual(detector.bait_use_buttons(image), [])
                dark = np.clip(image.astype(np.float32) * .8, 0, 255).astype(np.uint8)
                self.assertTrue(detector.bait_exhausted(dark))
        detector = ResultDetector(800, 450)
        wide = cv2.copyMakeBorder(frame, 0, 0, 100, 100, cv2.BORDER_CONSTANT)
        self.assertTrue(detector.bait_exhausted(wide))
        for name in ('bait_list.jpg', 'bait_empty.jpg', 'pond.jpg', 'pond_no_bait.jpg',
                     'result_crab.jpg', 'result_broke.jpg', 'result_missed.jpg', 'fight_mid.jpg', 'hook_gauge.jpg'):
            self.assertFalse(detector.bait_exhausted(sample(name)), name)
        self.assertFalse(detector.bait_exhausted(None))

    def test_all_bait_exhausted_stops_before_any_input_and_finishes_session(self):
        for auto in (True, False):
            runner = self.runner(auto_switch_bait=auto)
            runner.fish = SimpleNamespace(image_lock=threading.Lock(), image=sample('bait_exhausted.jpg'))
            runner.work = Mock()
            runner._finish_cast = Mock()
            runner._switch_bait = Mock()
            self.assertEqual(runner.run(), 'bait_exhausted')
            self.assertEqual(runner.work.mock_calls, [])
            runner._finish_cast.assert_not_called()
            runner._switch_bait.assert_not_called()
            app = FishingApp()
            app.set_status('running', '')
            session = Session(app, runner.settings, 'fishing')
            session.reason = 'bait_exhausted'
            session.fish = SimpleNamespace(stop=Mock())
            session.cap = SimpleNamespace(quit=Mock())
            session._teardown()
            self.assertEqual(app.status, 'finished')
            self.assertIn('所有鱼饵已用完', app.message)
            session.fish.stop.assert_called_once()
            session.cap.quit.assert_called_once()

    def test_all_bait_exhausted_appearing_after_cast_skips_hook_timeout(self):
        runner = self.runner()
        fish = SimpleNamespace(image_lock=threading.Lock(), image=sample('pond.jpg'),
                               snapshot=lambda: dict(version=1, time=10., fishing=False, pointer=None, zones=[]))
        runner.fish = fish
        runner.work = Mock()
        runner.work.drag.side_effect = lambda *args: setattr(fish, 'image', sample('bait_exhausted.jpg'))
        with patch('runner.time.perf_counter', return_value=10.):
            self.assertEqual(runner._cast_and_hook(), 'bait_exhausted')
        runner.work.drag.assert_called_once()
        runner.work.click.assert_not_called()
        runner.work.click_pixel.assert_not_called()

    def test_all_bait_exhausted_during_selection_is_not_switch_success(self):
        for mode, attempts in [('exhausted', 0), ('exhaust_after_click', 1)]:
            runner, clock, clicks, messages = self.bait_runner(mode)
            runner._cast_and_hook = Mock(return_value='no_bait')
            runner._finish_cast = Mock()
            with patch('runner.time.perf_counter', side_effect=lambda: clock[0]):
                self.assertEqual(runner.run(), 'bait_exhausted')
            self.assertEqual(len(clicks), attempts)
            self.assertEqual(runner._cast_and_hook.call_count, 1)
            runner._finish_cast.assert_not_called()
            self.assertFalse(any('换饵已确认' in msg for msg in messages))
            self.assertTrue(any('所有鱼饵已用完' in msg for msg in messages))

    def test_all_bait_exhausted_in_late_transition_is_not_a_failed_cast(self):
        for phase in ('wait_fight', 'wait_result'):
            runner = self.runner()
            runner.fish = SimpleNamespace(image_lock=threading.Lock(), image=sample('bait_exhausted.jpg'),
                                           frame_version=1, snapshot=lambda: dict(version=1, time=time.perf_counter(),
                                                                                 pointer=None, zones=[], fishing=False))
            runner.work = Mock()
            runner._cast_and_hook = Mock(return_value='test_hook')
            runner._fight = Mock(return_value=1.)
            runner._kill_sequence = Mock()
            runner._finish_cast = Mock()
            if phase == 'wait_result':
                runner._wait_fight_start = Mock(return_value=True)
            self.assertEqual(runner.run(), 'bait_exhausted')
            runner._finish_cast.assert_not_called()
            self.assertEqual(runner.work.mock_calls, [])

    def test_legacy_two_unknown_casts_still_stop_without_empty_inventory_evidence(self):
        runner = self.runner()
        runner._start_round = Mock()
        runner._cast_and_hook = Mock(return_value='test_hook')
        runner._wait_fight_start = Mock(return_value=False)
        runner._wait_result = Mock(return_value=None)
        runner._finish_cast = Mock()
        runner.timer = SimpleNamespace(wait=lambda _: None)
        self.assertEqual(runner.run(), 'no_fish')
        self.assertEqual(runner._cast_and_hook.call_count, 2)


if __name__ == '__main__':
    unittest.main(verbosity=2)
