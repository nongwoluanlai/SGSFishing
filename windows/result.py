# -*- coding: utf-8 -*-
"""结算框与弹窗识别。

一竿结束有三种结算：上鱼（鱼卡 + 最终价格）、鱼线断了、鱼脱钩了。三者都以「再钓一次」按钮收尾，
但按钮位置略有差异，所以用模板找到按钮再点它的中心，并按标题文字判定结果。
另外识别"鱼饵数量不足"弹窗（列出可换的鱼饵，每行一个「使用」按钮）。
模板按 800x448 画面截取，其它分辨率按比例缩放。
"""
import cv2
import numpy as np

from cv_utils import cv_imread, get_path

BASE_W, BASE_H = 800, 448
TEMPLATES = {
    'again': 'again.png',            # 「再钓一次」按钮
    'price': 'result_price.png',     # 上鱼结算里的「最终价格：」
    'broke': 'result_broke.png',     # 「鱼线断了！」
    'missed': 'result_missed.png',   # 「鱼脱钩了！」
    'bait_empty': 'bait_empty.png',  # 「当前使用的鱼饵数量不足…」
    'bait_use': 'bait_use.png',      # 鱼饵弹窗里的「使用」按钮
}


class ResultDetector:
    AGAIN_THRESHOLD = 0.70
    PRICE_THRESHOLD = 0.62
    TITLE_THRESHOLD = 0.60
    BAIT_THRESHOLD = 0.70
    # assets/result_price.png 末尾误裁入了示例价格数字「13」(x>=106)，仅保留「最终价格：」部分
    PRICE_TEXT_WIDTH = 96

    def __init__(self, width, height):
        self.templates = {}
        self.gray_templates = {}
        for key, file in TEMPLATES.items():
            img = cv_imread(get_path('assets/' + file))
            if key == 'price' and img.shape[1] > self.PRICE_TEXT_WIDTH:
                img = img[:, :self.PRICE_TEXT_WIDTH]
            h, w = img.shape[:2]
            size = (max(1, round(w * width / BASE_W)), max(1, round(h * height / BASE_H)))
            tpl = cv2.resize(img, size, interpolation=cv2.INTER_LINEAR)
            self.templates[key] = tpl
            if key in ('price', 'broke', 'missed'):
                self.gray_templates[key] = cv2.cvtColor(tpl, cv2.COLOR_BGR2GRAY)

    def _match(self, frame, key):
        res = cv2.matchTemplate(frame, self.templates[key], cv2.TM_CCOEFF_NORMED)
        _, score, _, loc = cv2.minMaxLoc(res)
        return score, loc

    def _match_gray(self, gray, key):
        res = cv2.matchTemplate(gray, self.gray_templates[key], cv2.TM_CCOEFF_NORMED)
        _, score, _, loc = cv2.minMaxLoc(res)
        return score, loc

    def detect(self, frame):
        """返回 (outcome, 按钮中心坐标)；没有结算框时返回 (None, None)。

        outcome: 'caught' 上鱼 / 'broke' 断线 / 'missed' 脱钩 / 'ended' 有结算框但认不出是哪种
        """
        if frame is None or frame.shape[0] < self.templates['again'].shape[0]:
            return None, None
        score, loc = self._match(frame, 'again')
        if score < self.AGAIN_THRESHOLD:
            return None, None
        th, tw = self.templates['again'].shape[:2]
        center = (loc[0] + tw // 2, loc[1] + th // 2)
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) if frame.ndim == 3 else frame
        price = self._match_gray(gray, 'price')[0]
        broke = self._match_gray(gray, 'broke')[0]
        missed = self._match_gray(gray, 'missed')[0]
        if price >= self.PRICE_THRESHOLD and price >= max(broke, missed):
            return 'caught', center
        if max(broke, missed) >= self.TITLE_THRESHOLD:
            return ('broke' if broke >= missed else 'missed'), center
        return 'ended', center

    def bait_empty(self, frame):
        """是否弹出了"鱼饵数量不足"窗口"""
        if frame is None:
            return False
        return self._match(frame, 'bait_empty')[0] >= self.BAIT_THRESHOLD

    def bait_use_buttons(self, frame):
        """鱼饵窗口里所有「使用」按钮的中心坐标，按从上到下排列"""
        if frame is None:
            return []
        tpl = self.templates['bait_use']
        res = cv2.matchTemplate(frame, tpl, cv2.TM_CCOEFF_NORMED)
        th, tw = tpl.shape[:2]
        candidates = np.argwhere(res >= self.BAIT_THRESHOLD)
        candidates = sorted(candidates.tolist(), key=lambda p: -res[p[0], p[1]])
        buttons = []
        for y, x in candidates:
            if all(abs(x - bx) > tw // 2 or abs(y - by) > th // 2 for bx, by in buttons):
                buttons.append((x, y))
        buttons.sort(key=lambda p: p[1])
        return [(x + tw // 2, y + th // 2) for x, y in buttons]
