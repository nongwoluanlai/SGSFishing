# -*- coding: utf-8 -*-
"""结算框与弹窗识别。

一竿结束有三种结算：上鱼（鱼卡 + 最终价格）、鱼线断了、鱼脱钩了。三者都以「再钓一次」按钮收尾，
但按钮位置略有差异，所以用模板找到按钮再点它的中心，并按标题文字判定结果。
另外识别"鱼饵数量不足"弹窗（列出可换的鱼饵，每行一个「使用」按钮）。
模板按 800x448 画面截取；输入按高度归一化，兼容高分辨率和宽屏。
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
    'bait_exhausted': 'bait_exhausted.png',  # 「暂无鱼饵，可前往集市购买！」
}


class ResultDetector:
    AGAIN_THRESHOLD = 0.70
    TITLE_THRESHOLD = 0.60
    # 实机文字经缩放后的相关度约 0.64~0.72；失败标题样本低于 0.43。
    PRICE_THRESHOLD = 0.62
    BAIT_THRESHOLD = 0.70
    EXHAUSTED_THRESHOLD = 0.80

    def __init__(self, width, height):
        self.templates = {}
        for key, file in TEMPLATES.items():
            img = cv_imread(get_path('assets/' + file))
            # 原素材右侧带着价格数字，金额变化后整块模板的相关度会显著下降。
            self.templates[key] = img[:, :94].copy() if key == 'price' else img

    def _normalize(self, frame):
        if frame is None or frame.ndim != 3 or min(frame.shape[:2]) == 0:
            return None, 1.0
        scale = frame.shape[0] / BASE_H
        width = max(1, round(frame.shape[1] / scale))
        image = cv2.resize(frame, (width, BASE_H), interpolation=cv2.INTER_AREA) if scale != 1 else frame
        return image, scale

    def _match(self, frame, key):
        if any(a < b for a, b in zip(frame.shape[:2], self.templates[key].shape[:2])):
            return 0.0, (0, 0)
        res = cv2.matchTemplate(frame, self.templates[key], cv2.TM_CCOEFF_NORMED)
        _, score, _, loc = cv2.minMaxLoc(res)
        return score, loc

    def detect(self, frame):
        """返回 (outcome, 按钮中心坐标)；没有结算框时返回 (None, None)。

        outcome: 'caught' 上鱼 / 'broke' 断线 / 'missed' 脱钩 / 'ended' 有结算框但认不出是哪种
        """
        frame, scale = self._normalize(frame)
        if frame is None:
            return None, None
        score, loc = self._match(frame, 'again')
        if score < self.AGAIN_THRESHOLD:
            return None, None
        th, tw = self.templates['again'].shape[:2]
        center = (round((loc[0] + tw / 2) * scale), round((loc[1] + th / 2) * scale))
        price, price_loc = self._match(frame, 'price')
        # 价格标签必须在结算按钮上方；只有按钮不能当作上鱼，也不能当作失败。
        if price >= self.PRICE_THRESHOLD and price_loc[1] + self.templates['price'].shape[0] < loc[1]:
            return 'caught', center
        broke = self._match(frame, 'broke')[0]
        missed = self._match(frame, 'missed')[0]
        if max(broke, missed) >= self.TITLE_THRESHOLD:
            return ('broke' if broke >= missed else 'missed'), center
        return 'ended', center

    def bait_empty(self, frame):
        """是否弹出了"鱼饵数量不足"窗口"""
        frame, _ = self._normalize(frame)
        if frame is None:
            return False
        return self._match(frame, 'bait_empty')[0] >= self.BAIT_THRESHOLD

    def bait_exhausted(self, frame):
        """所有鱼饵耗尽的独立页面；明确区别于仍能换用其它鱼饵的不足提示。"""
        frame, _ = self._normalize(frame)
        return frame is not None and self._match(frame, 'bait_exhausted')[0] >= self.EXHAUSTED_THRESHOLD

    def bait_dialog(self, frame):
        """需要选饵的列表；不足提示文字可能已消失，仍可用按钮及其浅色条目背景确认。"""
        normalized, scale = self._normalize(frame)
        if normalized is None:
            return False
        if self._match(normalized, 'bait_exhausted')[0] >= self.EXHAUSTED_THRESHOLD:
            return True  # 空库存页也是弹窗，不能点外部按钮把它关掉或误记为换饵成功。
        if self._match(normalized, 'bait_empty')[0] >= self.BAIT_THRESHOLD:
            return True  # 保留原不足文字识别，包含列表暂时没有可用鱼饵的情况。
        th, tw = self.templates['bait_use'].shape[:2]
        for x, y in self.bait_use_buttons(frame):
            x, y = round(x / scale), round(y / scale)
            # 使用按钮左侧应为鱼饵条目的米色背景，避免只凭其它界面的同名按钮操作。
            row = normalized[max(0, y - th):y + th, max(0, x - 2 * tw):max(0, x - round(.6 * tw))]
            if row.size == 0:
                continue
            hsv = cv2.cvtColor(row, cv2.COLOR_BGR2HSV)
            beige = ((hsv[..., 0] >= 10) & (hsv[..., 0] <= 40)
                     & (hsv[..., 1] <= 100) & (hsv[..., 2] >= 140))
            if float(beige.mean()) >= .60:
                return True
        return False

    def bait_use_buttons(self, frame):
        """鱼饵窗口里所有「使用」按钮的中心坐标，按从上到下排列"""
        frame, scale = self._normalize(frame)
        if frame is None:
            return []
        tpl = self.templates['bait_use']
        if any(a < b for a, b in zip(frame.shape[:2], tpl.shape[:2])):
            return []
        res = cv2.matchTemplate(frame, tpl, cv2.TM_CCOEFF_NORMED)
        th, tw = tpl.shape[:2]
        candidates = np.argwhere(res >= self.BAIT_THRESHOLD)
        candidates = sorted(candidates.tolist(), key=lambda p: -res[p[0], p[1]])
        buttons = []
        for y, x in candidates:
            if all(abs(x - bx) > tw // 2 or abs(y - by) > th // 2 for bx, by in buttons):
                buttons.append((x, y))
        buttons.sort(key=lambda p: p[1])
        return [(round((x + tw / 2) * scale), round((y + th / 2) * scale)) for x, y in buttons]
