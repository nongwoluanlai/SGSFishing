import collections
import threading
import time

import cv2
import numpy as np

from coordinate import MuMuCoordinate
from cv_utils import cv_imread, get_path
from hook import read_gauge_detail

BUTTON_IMAGES = ('u.png', 'd.png', 'l.png', 'r.png', 'feng.png', 'huo.png', 'lei.png', 'dian.png')
BUTTON_NAMES = ('up', 'down', 'left', 'right', 'feng', 'huo', 'lei', 'dian')


def check_image(image, ck_img, t):
    """模板匹配，返回 (是否匹配, x, y)，未匹配时坐标为 (0, 0)"""
    res = cv2.matchTemplate(image, ck_img, cv2.TM_CCOEFF_NORMED)
    loc = np.where(res > t)
    if len(loc[0]) > 0:
        return True, loc[1][0], loc[0][0]
    return False, 0, 0


class MatchBTN:
    """斩杀界面的 8 个方向按钮（上下左右 / 风火雷电）多峰 NMS 模板匹配器"""

    def __init__(self, settings):
        images = {name: cv2.cvtColor(cv_imread(get_path('assets/' + file)), cv2.COLOR_BGR2GRAY)
                  for name, file in zip(BUTTON_NAMES, BUTTON_IMAGES)}
        self.up = images['up']
        self.down = images['down']
        self.left = images['left']
        self.right = images['right']
        self.feng = images['feng']
        self.huo = images['huo']
        self.lei = images['lei']
        self.dian = images['dian']
        self.btn_dict = images
        self.conf = float(settings['detect_conf'])
        region = settings['region']
        self.kill_btn_size = (max(12, region[0] // 20), max(12, region[0] // 20))
        self.resize(self.kill_btn_size)

    def crop(self, image, center, width, height):
        (cx, cy) = center
        half_w = int(width // 2)
        half_h = int(height // 2)
        x1 = max(0, int(cx) - half_w)
        y1 = max(0, int(cy) - half_h)
        x2 = min(image.shape[1], int(cx) + half_w)
        y2 = min(image.shape[0], int(cy) + half_h)
        return image[y1:y2, x1:x2]

    def match_roi(self, roi_gray, conf=None, max_per_btn=8):
        """在斩杀区灰度图上执行 8 模板多峰 NMS 匹配，返回按 x 从左到右排列的按钮名列表。

        相比旧版霍夫圆 + 裁图方案：无需霍夫圆参数调优、不阻塞识别线程，且在任意按钮组合下均可稳定识别。
        """
        if roi_gray is None or roi_gray.size == 0:
            return []
        thresh = float(self.conf if conf is None else conf)
        tw, th = self.kill_btn_size
        suppress_x = max(8, int(round(tw * 0.45)))
        suppress_y = max(8, int(round(th * 0.45)))
        nms_dx = max(12, int(round(tw * 0.70)))
        nms_dy = max(12, int(round(th * 0.70)))

        hits = []
        rh, rw = roi_gray.shape[:2]
        for name, tpl in self.btn_dict.items():
            if rh < tpl.shape[0] or rw < tpl.shape[1]:
                continue
            res = cv2.matchTemplate(roi_gray, tpl, cv2.TM_CCOEFF_NORMED)
            res_h, res_w = res.shape[:2]
            for _ in range(max_per_btn):
                _, max_val, _, max_loc = cv2.minMaxLoc(res)
                if max_val < thresh:
                    break
                mx, my = int(max_loc[0]), int(max_loc[1])
                hits.append((float(max_val), mx, my, name))
                x0 = max(0, mx - suppress_x)
                y0 = max(0, my - suppress_y)
                x1 = min(res_w, mx + suppress_x + 1)
                y1 = min(res_h, my + suppress_y + 1)
                res[y0:y1, x0:x1] = -1.0

        hits.sort(key=lambda item: -item[0])
        kept = []
        for score, mx, my, name in hits:
            if all(abs(mx - kx) >= nms_dx or abs(my - ky) >= nms_dy for _, kx, ky, _ in kept):
                kept.append((score, mx, my, name))
        kept.sort(key=lambda item: item[1])
        return [name for _, _, _, name in kept]

    def match(self, image, region):
        """兼容旧接口：对指定圆心列表逐个匹配按钮"""
        result = []
        coords = np.uint16(np.around(region))
        coords = sorted(coords, key=lambda x: x[0])
        for coord in coords:
            center = (coord[0], coord[1])
            size = round(coord[2] * 3)
            cropped = self.crop(image, center, size, size)
            scores = {}
            for name, btn in self.btn_dict.items():
                if cropped.shape[0] < btn.shape[0] or cropped.shape[1] < btn.shape[1]:
                    continue
                res = cv2.matchTemplate(cropped, btn, cv2.TM_CCOEFF_NORMED)
                matches = np.where(res > self.conf)
                if len(matches[0]) > 0:
                    scores[name] = np.max(res)
            if scores:
                result.append(max(scores, key=scores.get))
        return result

    def resize(self, size):
        for name, btn in self.btn_dict.items():
            self.btn_dict[name] = cv2.resize(btn, size, interpolation=cv2.INTER_LINEAR)

    def down_conf(self):
        """兼容旧接口"""
        if self.conf >= 0.5:
            self.conf -= 0.02
        else:
            self.conf = 0.8


class Fish:
    """画面识别与钓鱼状态维护（后台线程逐帧处理采集到的画面）"""

    def __init__(self, settings):
        self.region = None
        self._init = True
        self.kill_br = None
        self.kill_tl = None
        self._is_swing = False
        self.swing_coord = None
        self.swing_check = True
        self.swing_size = None
        self.kill_size = None
        self.fish_size = None
        self.cy_br = None
        self.cy_tl = None
        self.force_tl = None
        self.force_br = None
        self.running = True
        self.image_lock = threading.Lock()
        self.image = None
        self.frame_version = 0
        self.capture_time = 0.0        # 最新一帧到达采集回调的时刻（perf_counter）
        self._frame_time = 0.0         # 最新已处理帧对应的采集时刻（perf_counter）
        self._processed_version = 0    # 已处理完的帧号
        self._hook_pointer = None      # 提竿时机量条上的指针纵坐标，None 表示没出现量条
        self._hook_zones = []
        self._hook_x = None            # 量条实际横向范围 (x0, x1)
        self._marker = None            # 张力条上竖针（爆发点）的相对位置 0~1
        self._frame_event = threading.Event()
        self._recent_hook_frames = collections.deque(maxlen=4)
        self._last_hook_snap = 0.0
        self.lock = threading.Lock()
        self.thread_lock = threading.Lock()
        self.sets = settings
        self.coordinate = None
        self.kill_match = None
        self.finish_image = None
        self.swing_image = None
        self.kill_image = None
        self.swing_bright = None
        self._start_kill = False
        self._start_fish = False
        self._last_fish_t = 0.0
        self._kill_res = []
        self._force = 0.0
        self._cy_progress = 0.0
        self.kill_event = threading.Event()
        self.process_thread = threading.Thread(target=self.process_frame, daemon=True)
        self.process_thread.start()

    @property
    def force(self):
        with self.lock:
            return self._force

    @property
    def cy_progress(self):
        with self.lock:
            return self._cy_progress

    @property
    def kill_res(self):
        with self.lock:
            return list(self._kill_res) if self._kill_res else []

    @property
    def start_fish(self):
        with self.lock:
            return self._start_fish

    @property
    def start_kill(self):
        with self.lock:
            return self._start_kill

    @property
    def hook_pointer(self):
        with self.lock:
            return self._hook_pointer

    @hook_pointer.setter
    def hook_pointer(self, value):
        with self.lock:
            self._hook_pointer = value

    @property
    def hook_zones(self):
        with self.lock:
            return list(self._hook_zones)

    @hook_zones.setter
    def hook_zones(self, value):
        with self.lock:
            self._hook_zones = list(value) if value else []

    @property
    def hook_x(self):
        with self.lock:
            return self._hook_x

    @hook_x.setter
    def hook_x(self, value):
        with self.lock:
            self._hook_x = value

    @property
    def marker(self):
        with self.lock:
            return self._marker

    @marker.setter
    def marker(self, value):
        with self.lock:
            self._marker = value

    @property
    def is_swing(self):
        with self.lock:
            return self._is_swing

    @is_swing.setter
    def is_swing(self, value):
        with self.lock:
            self._is_swing = bool(value)

    @property
    def frame_time(self):
        with self.lock:
            return self._frame_time

    @property
    def processed_version(self):
        with self.lock:
            return self._processed_version

    def snapshot(self):
        """原子读取当前视觉状态快照，消除跨线程半更新竞态"""
        with self.lock:
            return {
                'version': self._processed_version,
                'frame_time': self._frame_time,
                'start_fish': self._start_fish,
                'start_kill': self._start_kill,
                'force': self._force,
                'cy_progress': self._cy_progress,
                'marker': self._marker,
                'is_swing': self._is_swing,
                'hook_pointer': self._hook_pointer,
                'hook_zones': list(self._hook_zones),
                'hook_x': self._hook_x,
                'kill_res': list(self._kill_res) if self._kill_res else [],
            }

    def check_image(self, image, ck_img, t):
        return check_image(image, ck_img, t)

    def init_params(self):
        """首帧到达后，根据实际分辨率计算各识别区域的像素坐标并缩放模板图"""
        self.fish_size = (self.region[0] // 20, self.region[0] // 20)
        self.kill_size = (self.region[0] // 20, self.region[0] // 20)
        self.swing_size = (self.region[0] // 10, self.region[1] // 15)
        self.force_tl = self.coordinate.get_coordinate(*self.sets['process_tl'])
        self.force_br = self.coordinate.get_coordinate(*self.sets['process_br'])
        self.cy_tl = self.coordinate.get_coordinate(*self.sets['cy_tl'])
        self.cy_br = self.coordinate.get_coordinate(*self.sets['cy_br'])
        self.kill_tl = self.coordinate.get_coordinate(*self.sets['kill_tl'])
        self.kill_br = self.coordinate.get_coordinate(*self.sets['kill_br'])
        self.finish_image = cv2.resize(cv_imread(get_path('assets/finish.png')), self.fish_size,
                                       interpolation=cv2.INTER_LINEAR)
        self.swing_image = cv2.resize(cv2.cvtColor(cv_imread(get_path('assets/swing.png')), cv2.COLOR_BGR2GRAY),
                                      self.swing_size, interpolation=cv2.INTER_LINEAR)
        self.kill_image = cv2.resize(cv_imread(get_path('assets/u.png')), self.kill_size,
                                     interpolation=cv2.INTER_LINEAR)
        self.swing_bright = np.mean(cv2.cvtColor(cv2.resize(cv_imread(get_path('assets/swing.png')), self.swing_size,
                                                              interpolation=cv2.INTER_LINEAR),
                                                 cv2.COLOR_BGR2HSV)[:, :, 2])

    FILL_V = 195           # 填充部分的最低亮度：绿/黄/橙填充都在 212 以上，竖针针身不超过 190，空白轨道约 98
    DEFAULT_MARKER = 0.80  # 没检测到竖针时的爆发点位置

    def _bar_fill(self, image, tl, br):
        """进度条填充比例（0~1）：逐列看亮度，超过 FILL_V 的列算填充，取最右侧填充列的位置。

        填充是从左往右连续的，所以"最右填充列"就是当前值。
        """
        roi = image[tl[1]:br[1], tl[0]:br[0]]
        val = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)[:, :, 2] if roi.ndim == 3 else roi
        # 只看条的中间高度：上下描边亮度低，按整列算会把填充判成不亮
        h = val.shape[0]
        val = val[int(h * 0.25):max(int(h * 0.25) + 1, int(h * 0.8))]
        lit = (val >= self.FILL_V).mean(axis=0) >= 0.5
        idx = np.where(lit)[0]
        return (idx.max() + 1) / val.shape[1] if len(idx) else 0.0

    def _find_marker(self, image, tl, br):
        """找张力条上的竖针（爆发点）：一列明显偏暗、右侧几列偏亮。返回相对位置 0~1 或 None"""
        roi = image[tl[1]:br[1], tl[0]:br[0]]
        if roi.ndim != 3:
            return None
        col = np.median(cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)[:, :, 2], axis=0)
        for x in range(2, len(col) - 4):
            if col[x] < 125 and col[x + 1] - col[x] > 40 and col[x + 2] > 130 and col[x + 3] > 130:
                return (x + 2) / len(col)
        return None

    def detect_force(self, image):
        """鱼线张力（0~1），同时更新爆发点位置 self.marker"""
        if self.marker is None:
            mk = self._find_marker(image, self.force_tl, self.force_br)
            if mk is not None:
                self.marker = mk
        return self._bar_fill(image, self.force_tl, self.force_br)

    def detect_ciyu(self, image):
        """刺鱼（爆发）进度（0~1）：彩色帧使用橙黄色 HSV 掩码抗白光闪烁，灰度帧回退亮度法"""
        roi = image[self.cy_tl[1]:self.cy_br[1], self.cy_tl[0]:self.cy_br[0]]
        if roi.size == 0:
            return 0.0
        if roi.ndim != 3:
            return self._bar_fill(image, self.cy_tl, self.cy_br)
        hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
        h = hsv.shape[0]
        mid = hsv[int(h * 0.20):max(int(h * 0.20) + 1, int(h * 0.85))]
        mask = cv2.inRange(mid, (5, 85, 170), (38, 255, 255))
        lit = (mask > 0).mean(axis=0) >= 0.40
        idx = np.where(lit)[0]
        return float((idx.max() + 1) / mid.shape[1]) if len(idx) else 0.0

    def detect_finish(self, image):
        """是否处于遛鱼中：左上角出现沙漏图标。

        提竿时机量条顶端的图标也是同一个沙漏素材，但它在画面中间偏左（x≈0.33 宽），
        所以只搜索左上角区域（提速 ~20 倍且天然排除量条沙漏）。
        """
        h, w = image.shape[:2]
        roi = image[:max(self.fish_size[1] + 2, int(h * 0.30)), :max(self.fish_size[0] + 2, int(w * 0.26))]
        found, x, y = self.check_image(roi, self.finish_image, 0.75)
        return bool(found and x < w * 0.22)

    def _kill_roi_gray(self, image):
        """裁出斩杀区灰度图（适当外扩边距，防止 8 键斩杀左右两端的按钮被裁切）"""
        h, w = image.shape[:2]
        x0 = max(0, self.kill_tl[0] - 24)
        y0 = max(0, self.kill_tl[1] - 16)
        x1 = min(w, self.kill_br[0] + 24)
        y1 = min(h, self.kill_br[1] + 16)
        roi = image[y0:y1, x0:x1]
        if roi.ndim == 3:
            return cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
        return roi

    def detect_kill(self, image):
        """是否进入斩杀（方向按钮）界面：用 8 模板多峰 NMS 检测是否出现 ≥3 个按钮"""
        seq = self.match_kill(image, conf=max(0.58, self.kill_match.conf - 0.05))
        return len(seq) >= 3

    def detect_swing(self, image):
        """摆动提示是否点亮（黄色）"""
        tl = self.swing_coord[0]
        br = self.swing_coord[1]
        roi = image[tl[1]:br[1], tl[0]:br[0]]
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        if self.check_image(gray, self.swing_image, 0.75)[0]:
            hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
            mask = cv2.inRange(hsv, (15, 70, 110), (35, 255, 255))
            return cv2.countNonZero(mask) / mask.size > 0.1
        return False

    def debug_frame(self, image):
        if self.sets['debug']:
            try:
                cv2.rectangle(image, self.force_tl, self.force_br, (255, 0, 0), 2)
                mk = self.marker
                if mk is not None:
                    mx = int(self.force_tl[0] + mk * (self.force_br[0] - self.force_tl[0]))
                    cv2.line(image, (mx, self.force_tl[1]), (mx, self.force_br[1]), (0, 0, 255), 2)
                cv2.putText(image, f'force {self.force:.2f}  cy {self.cy_progress:.2f}', self.force_tl,
                            cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 255, 255), 2)
                cv2.imshow('debug', image)
                cv2.waitKey(1)
            except Exception as e:
                print(str(e))

    def init_frame(self, region):
        """首帧：记录分辨率（宽, 高），初始化坐标换算、按钮模板与各识别区域"""
        if self._init:
            self._init = False
            self.sets['region'] = (region[1], region[0])
            self.region = (region[1], region[0])
            self.coordinate = MuMuCoordinate(region[1], region[0])
            self.kill_match = MatchBTN(self.sets)
            self.init_params()

    def update_frame(self, frame):
        """采集后端帧回调（零延迟唤醒识别线程）"""
        if frame is None:
            return
        now = time.perf_counter()
        with self.image_lock:
            try:
                self.image = frame
                self.capture_time = now
                self.frame_version += 1
                self.init_frame(frame.shape[:2])
            except AttributeError as e:
                print(f'Frame processing error: {e}')
            except Exception as e:
                print(f'Unexpected error in update_frame: {e}')
        self._frame_event.set()

    def process_frame(self):
        """逐帧处理线程：事件唤醒零抖动 + 按阶段按需计算降 CPU + 原子更新状态"""
        count = 0
        last_version = -1
        while self.running:
            try:
                with self.image_lock:
                    image = self.image
                    version = self.frame_version
                    cap_t = self.capture_time
                if image is None or version == last_version:
                    self._frame_event.wait(timeout=0.05)
                    self._frame_event.clear()
                    continue
                last_version = version
                count += 1

                with self.lock:
                    cur_fish = self._start_fish
                    cur_kill = self._start_kill
                    cur_force = self._force
                    cur_cy = self._cy_progress
                    cur_swing = self._is_swing
                    cur_kill_res = self._kill_res
                    cur_ptr = self._hook_pointer
                    cur_zones = self._hook_zones
                    cur_hx = self._hook_x

                kill_seq = None
                now_p = time.perf_counter()
                if count % 2 == 1:
                    cur_fish = self.detect_finish(image)
                    if cur_fish:
                        self._last_fish_t = now_p
                    # 遛鱼中及遛鱼结束后 6 秒内持续检测斩杀（沙漏消失后斩杀过渡动画约 1.5~3s）
                    if cur_fish or self._start_fish or cur_kill or (now_p - self._last_fish_t < 6.0):
                        kill_seq = self.match_kill(image)
                        cur_kill = len(kill_seq) >= 3
                        cur_kill_res = kill_seq if cur_kill else []
                    else:
                        cur_kill = False
                        cur_kill_res = []

                swing_updated = False
                if cur_fish:
                    cur_force = self.detect_force(image)
                    cur_cy = self.detect_ciyu(image)
                    cur_ptr, cur_zones, cur_hx = None, [], None
                    if self.swing_check:
                        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
                        self.locate_swing(gray)
                    if not self.swing_check and count % 5 == 0:
                        cur_swing = self.detect_swing(image)
                        swing_updated = True
                        cur_fish = cur_fish or cur_swing
                else:
                    cur_swing = False
                    swing_updated = True
                    cur_ptr, cur_zones, cur_hx = read_gauge_detail(image)
                    if cur_zones and cap_t - self._last_hook_snap >= 0.15:
                        self._last_hook_snap = cap_t
                        self._recent_hook_frames.append((cap_t, image.copy()))

                if cur_kill and kill_seq is None:
                    kill_seq = self.match_kill(image)
                    if len(kill_seq) >= 3:
                        cur_kill_res = kill_seq

                ft = cap_t if cap_t > 0 else time.perf_counter()
                with self.lock:
                    self._start_fish = cur_fish
                    self._start_kill = cur_kill
                    self._force = cur_force
                    self._cy_progress = cur_cy
                    if swing_updated:
                        self._is_swing = cur_swing
                    self._kill_res = cur_kill_res
                    self._hook_pointer = cur_ptr
                    self._hook_zones = cur_zones
                    self._hook_x = cur_hx
                    self._frame_time = ft
                    self._processed_version = version

                self.debug_frame(image)
                if count > 60:
                    count = 0
            except Exception as e:
                print(f'Unexpected error in process_frame: {e}')
                continue

    def locate_swing(self, image):
        """首次找到摆动提示图标后记录其区域，并换算成相对坐标写入 settings['swing_p']"""
        if self.swing_check:
            res = self.check_image(image, self.swing_image, 0.75)
            if res[0]:
                self.swing_check = False
                self.swing_coord = ((int(res[1]), int(res[2])),
                                    (int(res[1] + self.swing_size[0]), int(res[2] + self.swing_size[1])))
                self.sets['swing_p'] = (round(int(res[1] + self.swing_size[0] // 2) / self.region[0], 4),
                                        round(int(res[2] + self.swing_size[1] // 2) / self.region[1], 4))
                print(self.swing_coord, self.region[0])

    def match_kill(self, image, conf=None):
        """8 模板多峰 NMS 斩杀序列识别：单帧直接返回按 x 排序的按钮序列，不再阻塞线程"""
        if image is None or self.kill_match is None or self.kill_tl is None:
            return []
        roi_gray = self._kill_roi_gray(image)
        base_conf = float(self.kill_match.conf if conf is None else conf)
        res = self.kill_match.match_roi(roi_gray, conf=base_conf)
        # 2K 缩放画面模板边缘略柔化：若未凑够 3 键，温和放宽一次再检
        if len(res) < 3 and base_conf > 0.54:
            res2 = self.kill_match.match_roi(roi_gray, conf=max(0.54, base_conf - 0.08))
            if len(res2) >= len(res):
                res = res2
        return res

    def down_conf(self):
        self.kill_match.down_conf()

    def start(self):
        with self.thread_lock:
            if self.process_thread is None or not self.process_thread.is_alive():
                self.running = True
                self.process_thread = threading.Thread(target=self.process_frame, daemon=True)
                self.process_thread.start()

    def stop(self):
        with self.thread_lock:
            if self.process_thread:
                self.running = False
                self._frame_event.set()
                self.process_thread.join(timeout=1)
                if self.process_thread.is_alive():
                    print('监控线程未能在超时时间内停止')
                self.process_thread = None
                if self.sets['debug']:
                    cv2.destroyAllWindows()

    def __del__(self):
        self.running = False
        self._frame_event.set()
        if self.process_thread is not None:
            self.process_thread.join(timeout=1)
        cv2.destroyAllWindows()
