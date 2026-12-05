import math
import random
import time
from enum import Enum

import scrcpy
from oclock import Event

from coordinate import MuMuCoordinate


class Direction(Enum):
    """简化后的方向枚举"""
    UP = (0, -1)
    DOWN = (0, 1)
    LEFT = (-1, 0)
    RIGHT = (1, 0)


class ReelRhythm:
    """小幅、成对平衡的节奏变化；不积攒点击，也不越过控制器的最短间隔。"""

    def __init__(self, rng=None):
        self.rng = rng or random
        self.scale = 1.0
        self._paired = None

    def advance(self):
        if self._paired is None:
            delta = self.rng.uniform(-.08, .08)
            self.scale, self._paired = 1.0 + delta, 1.0 - delta
        else:
            self.scale, self._paired = self._paired, None

    def hold(self, gap):
        return min(.040, max(.008, gap * self.rng.uniform(.26, .34)))


class MuMuController:
    def __init__(self, controller: scrcpy.Client, settings: dict, default_offset: int = 2):
        self.default_offset = default_offset
        self._controller = controller
        self.coordinate = MuMuCoordinate(*settings['region'])
        self.timer = Event()
        self.kbs = {
            'up': settings['up'],
            'down': settings['down'],
            'left': settings['left'],
            'right': settings['right'],
            'feng': settings['wind'],
            'huo': settings['fire'],
            'lei': settings['thunder'],
            'dian': settings['electricity'],
        }

    def _get_real_pos(self, pos):
        """添加随机偏移的实际操作位置"""
        offset = self.default_offset
        return (round(pos[0] + random.randint(-offset, offset)),
                round(pos[1] + random.randint(-offset, offset)))

    def drag(self, start_pos, direction: Direction, distance=100):
        """从 start_pos 沿 direction 滑动 distance 像素，方向带 ±3° 随机抖动，步长固定 1 像素"""
        start_pos = self.coordinate.get_coordinate(*start_pos)
        (dx, dy) = direction.value
        angle = math.radians(random.uniform(-3, 3))
        move_x = distance * (dx * math.cos(angle) - dy * math.sin(angle))
        move_y = distance * (dx * math.sin(angle) + dy * math.cos(angle))
        end_pos = (round(start_pos[0] + move_x), round(start_pos[1] + move_y))
        move_step_length = 1
        self._controller.control.swipe(start_pos[0], start_pos[1], end_pos[0], end_pos[1], move_step_length)

    def click(self, target_pos):
        """在 target_pos 处按下并抬起（touch_id=1）"""
        target_pos = self.coordinate.get_coordinate(*target_pos)
        real = self._get_real_pos(target_pos)
        self._controller.control.touch(real[0], real[1], scrcpy.ACTION_DOWN, 1)
        self._controller.control.touch(real[0], real[1], scrcpy.ACTION_UP, 1)

    def reel_click(self, target_pos, hold, on_down):
        """收线轻点：有短暂按压，按下时就登记在途点击；异常仍抬起同一手指。"""
        pos = self.coordinate.get_coordinate(*target_pos)
        x, y = self._get_real_pos(pos)
        control = self._controller.control
        control.touch(x, y, scrcpy.ACTION_DOWN, 1)
        try:
            on_down(time.perf_counter())
            self.timer.wait(min(.040, max(.008, float(hold))))
        finally:
            control.touch(x, y, scrcpy.ACTION_UP, 1)

    def burst(self, target_pos, distance):
        """按住收线按钮再向上滑动，全程使用同一手指，异常时也确保抬起。"""
        x, y = self.coordinate.get_coordinate(*target_pos)
        end_y = max(0, round(y - distance))
        control = self._controller.control
        control.touch(x, y, scrcpy.ACTION_DOWN, 1)
        try:
            self.timer.wait(0.08)
            for step in range(1, 13):
                control.touch(x, round(y + (end_y - y) * step / 12), scrcpy.ACTION_MOVE, 1)
                self.timer.wait(0.015)
        finally:
            control.touch(x, end_y, scrcpy.ACTION_UP, 1)

    def mouse_click(self, target_pos):
        self.click(target_pos)

    def click_pixel(self, x, y, hold=0.0):
        """点击指定的像素坐标（不带随机偏移），用于模板匹配到的按钮"""
        self._controller.control.touch(x, y, scrcpy.ACTION_DOWN, 1)
        try:
            if hold > 0:
                self.timer.wait(min(.1, float(hold)))
        finally:
            self._controller.control.touch(x, y, scrcpy.ACTION_UP, 1)

    def lambda_click(self, target_pos):
        self.click(target_pos)

    def kill(self, res):
        """按识别到的斩杀按钮序列依次点击，每个间隔 0.2 秒"""
        for r in res:
            self.lambda_click(self.kbs[r])
            time.sleep(0.2)
