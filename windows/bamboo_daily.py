"""闲趣百市每日任务。模板中心用帧坐标，棋盘和控制器使用相对坐标。"""
import threading
from time import perf_counter

import cv2
import numpy as np

from control import Direction, MuMuController
from cv_utils import cv_imread, get_path

BASE_W, BASE_H = 800, 450
BAMBOO_TEMPLATES = {k: f'bamboo/{k}.png' for k in (
    'hub_title', 'entry_cake', 'entry_match3', 'btn_reward', 'btn_back', 'reward_popup_title',
    'btn_claim', 'cake_normal_mode', 'cake_continue', 'cake_catch_btn', 'cake_game_over',
    'match3_title', 'match3_prev', 'match3_level1', 'match3_victory',
    *(f'digit_{i}' for i in range(10)))}
BOARD_RECT = (.330, .053, .723, .751)
CELLS = [(r, c) for r in range(7) for c in range(7) if r not in (0, 6) or c not in (0, 6)]
TASKS = (('cake', '节节糕升'), ('match3', '主公爱消除'), ('claim_reward', '每日领奖'))
BACK = (.93, 0, 1, .15)
CATCH = (.79, .66, .99, .99)


def match3_cell_rel(r, c):
    x, y, right, bottom = BOARD_RECT
    return x + (c + .5) * (right - x) / 7, y + (r + .5) * (bottom - y) / 7


def _lines(board, r, c):
    hits = set()
    for dr, dc in ((1, 0), (0, 1)):
        line = [(r, c)]
        for sign in (-1, 1):
            i, j = r + sign * dr, c + sign * dc
            while 0 <= i < 7 and 0 <= j < 7 and board[i][j] == board[r][c]:
                line.append((i, j))
                i, j = i + sign * dr, j + sign * dc
        if len(line) >= 3:
            hits.update(line)
    return hits


def has_match3_lines(board):
    return any(_lines(board, r, c) for r, c in CELLS if board[r][c])


def find_best_match3_move(board):
    """异色交换改变端点颜色，故只计穿过端点的线，交叉格只计一次。"""
    board = [row[:] for row in board]
    best, move = (), None
    for r, c in CELLS:
        for i, j in ((r + 1, c), (r, c + 1)):
            if i >= 7 or j >= 7 or not board[i][j] or board[i][j] == board[r][c]:
                continue
            board[r][c], board[i][j] = board[i][j], board[r][c]
            hits = _lines(board, r, c) | _lines(board, i, j)
            score = sum(board[y][x] == 'B' for y, x in hits), len(hits), r + i
            if hits and score > best:
                best, move = score, ((r, c), (i, j))
            board[r][c], board[i][j] = board[i][j], board[r][c]
    return move


class BambooVision:
    match3_cell_rel = staticmethod(match3_cell_rel)
    has_match3_lines = staticmethod(has_match3_lines)
    find_best_match3_move = staticmethod(find_best_match3_move)

    def __init__(self, width, height):
        self.w, self.h = width, height
        self.scale = width * height / (BASE_W * BASE_H)
        self.templates = {}
        for key, name in BAMBOO_TEMPLATES.items():
            path = get_path('assets/' + name)
            img = cv_imread(path)
            if img is None:
                raise FileNotFoundError(path)
            h, w = img.shape[:2]
            size = max(1, round(w * width / BASE_W)), max(1, round(h * height / BASE_H))
            self.templates[key] = cv2.resize(img, size)
        self.digits = [cv2.cvtColor(self.templates[f'digit_{i}'], cv2.COLOR_BGR2GRAY) for i in range(10)]
        # 只在单格内计算一次采样环，避免逐格分配整帧浮点数组。
        cell_w = width * (BOARD_RECT[2]-BOARD_RECT[0])/7
        cell_h = height * (BOARD_RECT[3]-BOARD_RECT[1])/7
        dy, dx = round(cell_h/2), round(cell_w/2)
        yy, xx = np.ogrid[-dy:dy+1, -dx:dx+1]
        radius = (xx/cell_w)**2 + (yy/cell_h)**2
        rows, cols = np.where((radius > .19**2) & (radius < .35**2))
        self.rings = []
        for r, c in CELLS:
            x, y = match3_cell_rel(r, c)
            self.rings.append((np.clip(rows - dy + round(y*height), 0, height - 1),
                               np.clip(cols - dx + round(x*width), 0, width - 1)))

    def _rect(self, rect):
        l, t, r, b = rect
        return round(l * self.w), round(t * self.h), round(r * self.w), round(b * self.h)

    def _roi(self, frame, rect):
        l, t, r, b = self._rect(rect)
        return frame[t:b, l:r]

    def _scores(self, frame, key, roi):
        x, y, r, b = self._rect(roi or (0, 0, 1, 1))
        tpl = self.templates[key]
        h, w = tpl.shape[:2]
        return cv2.matchTemplate(frame[y:b, x:r], tpl, cv2.TM_CCOEFF_NORMED), x + w // 2, y + h // 2

    def match(self, frame, key, roi_rel=None, threshold=.77):
        scores, x, y = self._scores(frame, key, roi_rel)
        _, score, _, (i, j) = cv2.minMaxLoc(scores)
        return score, (x + i, y + j) if score >= threshold else None

    def find_all(self, frame, key, roi_rel=None, threshold=.77):
        scores, x, y = self._scores(frame, key, roi_rel)
        h, w = self.templates[key].shape[:2]
        points = []
        while True:
            _, score, _, (i, j) = cv2.minMaxLoc(scores)
            if score < threshold:
                return sorted(points, key=lambda p: (p[1], p[0]))
            points.append((x + i, y + j))
            scores[max(0, j-h//2):j+h//2+1, max(0, i-w//2):i+w//2+1] = -1

    def is_reward_popup(self, f):
        return self.match(f, 'reward_popup_title', (.48, .10, .86, .25))[1] is not None

    def is_hub(self, f):
        return not self.is_reward_popup(f) and self.match(f, 'hub_title', (0, 0, .25, .14), .68)[1] is not None

    def is_cake_over(self, f):
        return self.match(f, 'cake_game_over', (.24, .18, .76, .5))[1] is not None

    def is_cake_playing(self, f):
        return not self.is_cake_over(f) and self.match(f, 'cake_catch_btn', CATCH)[1] is not None

    def is_match3_victory(self, f):
        return self.match(f, 'match3_victory', (.33, .26, .67, .5))[1] is not None

    def is_match3_select(self, f):
        return not self.is_reward_popup(f) and self.match(f, 'match3_title', (0, 0, .25, .14), .62)[1] is not None

    def find_reward_button(self, f):
        return self.match(f, 'btn_reward', (.42, 0, .69, .12), .65)[1]

    def has_reward_red_dot(self, frame, btn_center):
        x, y = btn_center
        roi = self._roi(frame, (x/self.w+.018, max(0, y/self.h-.045), x/self.w+.045, y/self.h))
        h, s, v = cv2.split(cv2.cvtColor(roi, cv2.COLOR_BGR2HSV))
        return np.count_nonzero(((h <= 10) | (h >= 170)) & (s >= 120) & (v >= 150)) >= 8*self.scale

    def read_cake_score(self, frame):
        roi = self._roi(frame, (.095, .480, .185, .528))
        gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
        white = cv2.inRange(roi, (135, 160, 175), (255, 255, 255))
        candidates = []
        for n, tpl in enumerate(self.digits):
            h, w = tpl.shape
            scores = cv2.matchTemplate(gray, tpl, cv2.TM_CCOEFF_NORMED)
            for y, x in np.argwhere(scores >= .68):
                if cv2.countNonZero(white[y:y+h, x:x+w]) >= 3*self.scale:
                    candidates.append((scores[y, x], x + w/2, str(n)))
        digits = []
        for _, x, n in sorted(candidates, reverse=True):
            if all(abs(x - prev) > .008*self.w for prev, _ in digits):
                digits.append((x, n))
        if 1 <= len(digits) <= 4:
            return int(''.join(n for _, n in sorted(digits)))
        return None

    def detect_cake_hook(self, frame):
        rect = (.24, .035, .76, .220)
        h, s, v = cv2.split(cv2.cvtColor(self._roi(frame, rect), cv2.COLOR_BGR2HSV))
        purple = (h >= 115) & (h <= 165) & (s >= 65) & (v >= 95)
        teal = (h >= 72) & (h <= 105) & (s >= 95) & (v >= 80) & (v <= 220)
        white = (s < 32) & (v > 210)
        # 屏蔽左右标题和吊绳的零散像素，按连续列定位物品。
        mask = white | purple | teal | ((s > 105) & (v < 215))
        mask[:, :round(.06*self.w)] = False  # 左侧固定标题与奶油颜色接近
        cols = (mask.sum(axis=0) >= .014*self.h).astype('uint8')[None, :]
        cols = cv2.morphologyEx(cols, cv2.MORPH_CLOSE, np.ones((1, round(.016*self.w)), 'uint8'))
        runs = np.flatnonzero(np.diff(np.r_[0, cols[0], 0])).reshape(-1, 2)
        if not len(runs):
            return 'unknown', 0., 0.
        l, r = max(runs.tolist(), key=lambda p: p[1]-p[0])
        p, t, w = (np.count_nonzero(a[:, l:r])/self.scale for a in (purple, teal, white))
        kind = 'unknown'
        if r-l < .038*self.w:
            return 'unknown', 0., 0.
        if p >= 180:
            kind = 'bad'
        elif t >= 160 and w < 55:
            kind = 'bomb'
        elif w >= 110 and p < 50 and t < 160:
            kind = 'good'
        return kind, (self._rect(rect)[0] + (l+r)/2)/self.w, (r-l)/self.w

    def detect_cake_tower_x(self, frame):
        rect = (.25, .36, .75, .88)
        roi = self._roi(frame, rect)
        h, s, v = cv2.split(cv2.cvtColor(roi, cv2.COLOR_BGR2HSV))
        # 奶油层上沿，要求下方有彩色夹层，排除云层和空台。
        cream = (s < 42) & (v > 195)
        color = (s > 105) & ((h < 10) | (h > 30) | (v > 210))
        for y in np.flatnonzero(cream.sum(axis=1) > .05*self.w):
            if y > .44*self.h:
                break
            xs = np.flatnonzero(cream[y:y+round(.025*self.h)].sum(axis=0) > .008*self.h)
            for segment in np.split(xs, np.flatnonzero(np.diff(xs) > .018*self.w)+1):
                if len(segment) < .05*self.w:
                    continue
                l, r = segment[0], segment[-1]
                if color[y:y+round(.095*self.h), l:r].sum() > 160*self.scale:
                    left, right = (self._rect(rect)[0] + np.array([l, r]))/self.w
                    return (left+right)/2, left, right
        return .50, .38, .62

    def read_match3_board(self, frame):
        hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
        board = [[None]*7 for _ in range(7)]
        for (r, c), ring in zip(CELLS, self.rings):
            h, s, v = hsv[ring].T
            hues = h[(s > 100) & (v > 90)]
            if len(hues) < len(h)*.35:
                return None
            hue = np.median(hues)
            if 135 < hue < 165:
                return None
            board[r][c] = 'R' if hue >= 165 else 'ROYGB'[np.searchsorted([10, 19, 34, 80], hue)]
        return board


class BambooDailyRunner:
    def __init__(self, settings, client, frame_source, log=print):
        self.settings, self.source, self.log = settings, frame_source, log
        self.work = MuMuController(client, settings)
        self.vision = BambooVision(*settings['region'])
        self._stop_event = threading.Event()
        self._click_lock = threading.RLock()
        self.running = True
        self.phase = ('hub', '等待闲趣百市')
        self.steps = [dict(key=k, label=name, detail='', status='pending' if settings['bamboo_'+k] else 'skipped')
                      for k, name in TASKS]
        self.version = -1
        self.frame_time = perf_counter()

    def snapshot(self):
        return {'phase': list(self.phase), 'steps': [s.copy() for s in self.steps]}

    def stop(self):
        with self._click_lock:
            self.running = False
            self._stop_event.set()

    def _check(self):
        if not self.running or self._stop_event.is_set():
            raise InterruptedError

    def _sleep(self, seconds):
        self._check()
        self._stop_event.wait(seconds)
        self._check()

    def _frame(self):
        while True:
            self._check()
            f, version, stamp = self.source.snapshot_frame()
            fresh = f is not None and version != self.version
            if perf_counter() - (stamp if fresh else self.frame_time) > 5:
                raise TimeoutError('画面断流超过 5 秒')
            if fresh:
                if f.shape[1] != self.vision.w or f.shape[0] != self.vision.h:
                    detail = '模拟器画面分辨率已变化，请重新连接'
                    self.phase = ('end', detail)
                    self.log(detail)
                    raise RuntimeError(detail)
                self.version, self.frame_time = version, stamp
                return f
            self._sleep(.015)

    def _wait(self, predicate, text, seconds=6):
        deadline = perf_counter() + seconds
        while perf_counter() < deadline:
            f = self._frame()
            if predicate(f):
                return f
            self._sleep(.07)
        raise TimeoutError(text)

    def _click(self, point):
        x, y = point
        if y < .15*self.vision.h and .75*self.vision.w < x < .93*self.vision.w:
            raise ValueError('禁止点击购买区')
        with self._click_lock:
            self._check()
            self.work.click_pixel(round(x), round(y))

    def _swipe_up(self, rel_x=0.50, rel_y=0.72, rel_dist=0.32):
        # 从两列卡片之间起滑，避开「前往」按钮。
        with self._click_lock:
            self._check()
            self.work.drag((rel_x, rel_y), Direction.UP, round(rel_dist * self.vision.h))

    def _button(self, frame, key, roi, threshold=.77):
        point = self.vision.match(frame, key, roi, threshold)[1]
        if not point:
            raise TimeoutError(f'未找到按钮 {key}')
        self._click(point)
        self._sleep(.35)

    def _back(self, f):
        self._button(f, 'btn_back', BACK, .53)

    def _hub(self):
        self.phase = ('hub', '等待闲趣百市')
        return self._wait(self.vision.is_hub, '请停在闲趣百市并关闭弹窗')

    def _claim_rewards(self, f):
        v = self.vision
        reward = v.find_reward_button(f)
        if not reward:
            raise TimeoutError('未找到顶部领奖按钮')
        self.phase = ('claim_reward', '领取每日奖励')
        self.steps[2].update(status='running', detail='')
        self._click(reward)
        f = self._wait(v.is_reward_popup, '未打开领奖弹窗')
        area = (.13, .22, .84, .82)
        claimed_count = 0
        had_rewards = False
        for swipes in range(4):
            points = v.find_all(f, 'btn_claim', area)
            while points and claimed_count < 8:
                had_rewards = True
                self._click(points[0])
                claimed_count += 1
                self._sleep(.45)
                f = self._wait(v.is_reward_popup, '领奖弹窗已消失')
                points = v.find_all(f, 'btn_claim', area)
            if points:
                self.log('领取已达 8 次，仍有未领取奖励')
                break
            if swipes == 3:
                break
            before = v._roi(f, area)
            self._swipe_up()
            self._sleep(.55)
            f = self._wait(v.is_reward_popup, '领奖弹窗已消失')
            diff = cv2.absdiff(v._roi(f, area), before).mean()
            if diff < 2.0:
                break
        self._back(f)
        self._wait(lambda frame: not v.is_reward_popup(frame), '领奖弹窗未关闭')
        if points:
            self.steps[2].update(status='failed', detail='仍有未领取奖励')
        else:
            self.steps[2].update(status='done', detail='领取完毕' if had_rewards else '暂无可领奖励')

    def _cake(self, hub):
        v = self.vision
        self.phase = ('cake', '进入节节糕升普通模式')
        self._button(hub, 'entry_cake', (.48, .09, .63, .42))
        for key, roi in (('cake_normal_mode', (.52, .62, .77, .84)), ('cake_continue', (.37, .68, .63, .9))):
            f = self._wait(lambda frame: v.match(frame, key, roi)[1], '进入普通模式超时，可能次数不足')
            self._button(f, key, roi)
        f = self._wait(lambda frame: v.is_cake_over(frame) or v.is_cake_playing(frame), '未进入游戏，可能次数不足')
        start = progress = perf_counter()
        previous = released = None
        fast = False
        streak = 0
        high = -1
        while not v.is_cake_over(f):
            now = perf_counter()
            if now-start > 110 or now-progress > 25:
                raise TimeoutError('节节糕升超时或长时间无进展')
            catch = v.match(f, 'cake_catch_btn', CATCH)[1]
            if not catch:
                streak = 0
                f = self._frame()
                continue
            score = v.read_cake_score(f)
            if score is not None and high < score <= 3000:
                high, progress = score, now
            streak = streak+1 if score is not None and 300 <= score <= 3000 else 0
            if not fast and streak >= 2:
                fast = True
                self.log('节节糕升已达 300 分，切入加速结算')
            self.phase = ('cake', '加速结算' if fast else f'叠蛋糕 · {max(high, 0)} / 300 分')
            kind, x, width = v.detect_cake_hook(f)
            if kind == 'unknown':
                previous = None
                if released and now-released[0] > .25:
                    released = None
                f = self._frame()
                continue
            vx = 0
            if previous and previous[0] == kind and self.frame_time > previous[2]:
                vx = (x-previous[1])/(self.frame_time-previous[2])
            previous = kind, x, self.frame_time
            if released and now-released[0] >= .65 and (kind != released[1] or abs(x-released[2]) > .08):
                released = None
            if released is None:
                center, left, right = v.detect_cake_tower_x(f)
                outside = x < left-width*.65 or x > right+width*.65
                if fast or kind in ('bad', 'bomb'):
                    # 靠边时物品会被识别区裁切，转向前在安全外侧释放。
                    drop = outside and (x < .30 or x > .70 or (x-center)*vx <= 0)
                else:
                    drop = abs(x + vx*.08 - center) <= .025
                if drop:
                    self._click(catch)
                    if fast:
                        progress = now
                    released = now, kind, x
            f = self._frame()
        self._back(f)
        return fast

    def _select_level(self, f):
        v = self.vision
        area = (.17, .22, .30, .42)
        prev = (.06, .35, .16, .58)
        for page in range(11):
            arrow = v.match(f, 'match3_prev', prev)[1]
            level = v.match(f, 'match3_level1', area, .90)[1]
            if level and not arrow:
                self._click(level)
                self._sleep(.55)
                return
            if not arrow or page == 10:
                break
            before = v._roi(f, area)
            self._click(arrow)
            self._sleep(.4)
            last = None
            deadline = perf_counter()+4
            while perf_counter() < deadline:
                f = self._frame()
                current = v._roi(f, area)
                if (last is not None and v.is_match3_select(f)
                        and cv2.absdiff(current, before).mean() > 1
                        and cv2.absdiff(current, last).mean() < 3):
                    break
                last = current
                self._sleep(.10)
            else:
                raise TimeoutError('翻页后未确认新关卡')
        raise TimeoutError('未找到第 1 关')

    def _match3(self, hub):
        v = self.vision
        self.phase = ('match3', '寻找第 1 关')
        self._button(hub, 'entry_match3', (.23, .51, .39, .85))
        self._select_level(self._wait(v.is_match3_select, '未进入选关页'))
        start = progress = perf_counter()
        previous = played = None
        moves = 0
        entered = False
        while perf_counter()-start < 150 and perf_counter()-progress < 15:
            f = self._frame()
            if v.is_match3_victory(f):
                self._back(f)
                f = self._wait(v.is_match3_select, '胜利后未回到选关页')
                self._back(f)
                return True
            if v.is_match3_select(f):
                if entered:
                    self._back(f)
                    return False
                self._sleep(.1)
                continue
            board = v.read_match3_board(f)
            if not board or has_match3_lines(board):
                previous = None
                self._sleep(.08)
                continue
            entered = True
            if board == played and perf_counter() - progress > 1.8:
                played = None
            if board != previous or board == played:
                previous = board
                self._sleep(.08)
                continue
            if moves >= 40:
                break
            move = find_best_match3_move(board)
            if not move:
                self._sleep(.2)
                continue
            moves += 1
            self.phase = ('match3', f'第 1 关 · 第 {moves} 步')
            for idx, cell in enumerate(move):
                x, y = match3_cell_rel(*cell)
                self._click((x*v.w, y*v.h))
                self._sleep(.55 if idx else .10)
            previous, played = None, board
            progress = perf_counter()
        raise TimeoutError('消除超时、无解或达到 40 步')

    def _recover(self):
        """只从已知页面返回，绝不在未知弹窗或大厅盲点返回。"""
        v = self.vision
        for _ in range(3):
            f = self._frame()
            if v.is_hub(f):
                return
            if not (v.is_reward_popup(f) or v.is_match3_victory(f) or v.is_match3_select(f)
                    or v.is_cake_over(f) or v.is_cake_playing(f)
                    or v.match(f, 'cake_normal_mode', (.52, .62, .77, .84))[1]
                    or v.match(f, 'cake_continue', (.37, .68, .63, .9))[1]):
                board = v.read_match3_board(f)
                if not board or has_match3_lines(board):
                    break
            self._back(f)
            self._sleep(.5)

    def run(self):
        try:
            hub = self._hub()
            for step, play in zip(self.steps, (self._cake, self._match3)):
                if step['status'] == 'skipped':
                    continue
                step.update(status='running')
                try:
                    success = play(hub)
                    if success:
                        step.update(status='done')
                    else:
                        step.update(status='failed', detail='未确认达标')
                        self.log(step['label']+'未确认达标')
                except TimeoutError as exc:
                    if perf_counter() - self.frame_time > 5:
                        raise
                    self.log(str(exc))
                    step.update(status='failed', detail=str(exc))
                    self._recover()
                hub = self._hub()
            if self.settings['bamboo_claim_reward']:
                btn = self.vision.find_reward_button(hub)
                if not btn:
                    raise TimeoutError('未确认大厅领奖按钮')
                if self.vision.has_reward_red_dot(hub, btn) or any(s['status'] == 'done' for s in self.steps[:2]):
                    self._claim_rewards(hub)
                else:
                    self.steps[2].update(status='done', detail='暂无可领奖励')
            self._check()
        except (TimeoutError, InterruptedError) as exc:
            stopped = self._stop_event.is_set() or not self.running
            detail = '已停止' if stopped else str(exc)
            self.log(detail)
            for step in self.steps:
                if step['status'] in ('pending', 'running'):
                    step.update(status='skipped' if stopped else 'failed', detail=detail)
            self.phase = ('end', detail)
            return 'stopped' if stopped else 'bamboo_partial'
        finally:
            self.running = False
        partial = any(s['status'] == 'failed' for s in self.steps)
        self.phase = ('end', '部分未完成，详见日志' if partial else '竹筹每日任务已完成')
        return 'bamboo_partial' if partial else 'bamboo_done'
