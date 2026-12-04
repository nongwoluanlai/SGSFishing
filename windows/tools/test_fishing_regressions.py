"""用户实机问题的回归测试；不连接模拟器、不点击游戏。

result_crab/burst_full 来自 MuMu Android 12 原生录帧；result_wide/hook_motion
来自用户提供的参考视频（宽屏结算画面、逐帧指针观测），用于复现旧代码的误判。
"""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import config
import scrcpy
from control import MuMuController
from hook import HookTracker
from result import ResultDetector
from runner import BurstGate, FishingRunner
from tension import AdaptiveCeiling
from ui import FishingApp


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
        runner.work = SimpleNamespace(burst=lambda *args: gestures.append(args), click=lambda _: None)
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
        runner.results = SimpleNamespace(detect=lambda frame: (frame, (1, 1)))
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
        runner.results = SimpleNamespace(detect=lambda frame: (frame, (1, 1)))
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
                fired = tracker.fire_at if tracker.due(tracker.fire_at) else None
                if fired is not None:
                    break
        self.assertIsNotNone(fired)
        landing = float(np.interp(fired + .04, [r['t'] for r in rows], [r['pointer'] for r in rows]))
        self.assertTrue(606 <= landing <= 679, landing)


if __name__ == '__main__':
    unittest.main(verbosity=2)
