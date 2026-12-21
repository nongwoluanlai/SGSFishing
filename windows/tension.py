# -*- coding: utf-8 -*-
"""张力控制器：决定何时点击「收线」，保证响应快且张力不会冲到断线。

思路（结合原版快速响应 + 预测式安全上限）：
- 原版在张力超过目标值时点击间隔变成 0.001s，越超调越狂点必然断线；V1.1.0 每竿开局做 3 次孤立探针、
  g_hi=2×g 且默认上限从 0.62 起步，导致点击过慢、张力长期停在 0.5 左右难以攒爆发。
- 现改为：
  1. 仅首竿未标定时用最多 4 次轻点（≤0.55s）快速标定增益与延迟，之后及后续竿次直接全速响应；
  2. 比例 + 前馈保持速率（远低于上限时接近原版 0.018s 间隔快点，接近上限时平滑减速）；
  3. 预测张力 + 安全上界兜底：仅当 (最新一帧按比例衰减外推 + 在途点击 × g_hi + 再点一次) ≤ 上限时才点，
     超限时立即停手；
  4. 按真实游戏物理（dx/dt = -d·x）用滑动窗口在线回归增益 g 与衰减 d。
"""
import collections
import time

G_MIN, G_MAX = 0.002, 0.20
D_MIN, D_MAX = 0.0, 0.60
L_MIN, L_MAX = 0.05, 0.45
DISTURB_HOLD = 0.5     # 外部扰动之后这段时间内的数据不用于学习


class TensionController:
    CALIB_CLICKS = 4         # 首竿未标定时，最多先点几下观察画面响应
    CALIB_GAP = 0.06         # 首竿标定阶段点击间隔
    CALIB_TIMEOUT = 0.55     # 标定最长耗时（秒）

    def __init__(self, ceiling=0.82, min_interval=0.018, centered=False):
        self.min_interval = min_interval
        self.centered = bool(centered)
        # 模型参数（按 MuMu 实测先验初始化，跨多竿保留并在线更新）
        self.g = 0.020       # 每次点击增加的张力（实测约 0.018~0.022）
        self.d = 0.18        # 比例衰减系数 dx/dt = -d*x（实测约 0.15~0.22/s）
        self.L = 0.18        # 点击发出到画面可见的总延迟（秒），含游戏刷新步进
        self.L_mean = 0.16   # 同一延迟的无偏估计，用于提竿时机的预测
        self._sync_g_hi()
        self.n_gain = 0
        self.n_decay = 0
        self.n_lat = 0
        self.reset(ceiling)

    def _sync_g_hi(self):
        self.g_hi = min(max(1.25 * self.g, self.g + 0.005, 0.010), G_MAX)

    def load_model(self, adaptive):
        """从配置恢复跨会话学到的模型参数，并同步安全上界"""
        for key in ('g', 'd', 'L', 'L_mean'):
            if key in adaptive:
                setattr(self, key, float(adaptive[key]))
        # 过滤旧版低帧率时可能写入配置的异常大增益/延迟（真实游戏单次增益约 0.015~0.035，延迟 ≤0.26s）
        self.g = min(max(float(self.g), G_MIN), 0.045)
        self.d = min(max(float(self.d), D_MIN), D_MAX)
        self.L = min(max(float(self.L), L_MIN), 0.26)
        self.L_mean = min(max(float(self.L_mean), L_MIN), 0.26)
        self._sync_g_hi()
        if 'g' in adaptive:
            self.n_gain = max(self.n_gain, 1)
        if 'L' in adaptive:
            self.n_lat = max(self.n_lat, 1)
        if self.n_gain > 0 and self.n_lat > 0:
            self.calib_done = True

    def reset(self, ceiling):
        """每一竿开始时调用；已学到的 g / d / L 保留"""
        self.ceiling = float(ceiling)
        self.frames = collections.deque(maxlen=110)     # (帧到达时刻, 张力)
        self.clicks = collections.deque(maxlen=400)     # 点击发出时刻
        self.last_click = -1e9
        self.first_click = None
        self.first_force = None
        self.min_force = None
        self.calib_done = (self.n_gain > 0 and self.n_lat > 0)
        self.t_start = time.perf_counter()
        self.max_force = 0.0
        self.disturb_t = -1e9          # 最近一次外部扰动的时刻
        self._surge_until = -1e9       # 单帧骤升短暂冷静截止时刻
        self.was_above = False
        self.overshoots = 0
        self.n_clicks = 0

    def warm(self):
        """是否还在首竿快速标定阶段（≤0.55s）"""
        return not self.calib_done

    # ---------- 学习 ----------
    def _learn_gain(self, sample, weight):
        sample = min(max(float(sample), G_MIN), G_MAX)
        a = 0.30 * weight
        self.g = float((1 - a) * self.g + a * sample)
        self._sync_g_hi()
        self.n_gain += 1

    def _learn_decay(self, rate):
        rate = min(max(float(rate), D_MIN), D_MAX)
        self.d = float(0.80 * self.d + 0.20 * rate)
        self.n_decay += 1

    def _learn_latency(self, sample):
        sample = min(max(float(sample), L_MIN), L_MAX)
        if self.n_lat == 0:
            self.L = sample
            self.L_mean = sample
        else:
            # 延迟偏大只是更保守，偏小会漏算在途点击：所以上升快、下降慢
            self.L = float((0.5 * self.L + 0.5 * sample) if sample > self.L else (0.8 * self.L + 0.2 * sample))
            self.L_mean = float(0.6 * self.L_mean + 0.4 * sample)
        self.L = min(max(self.L, L_MIN), L_MAX)
        self.L_mean = min(max(self.L_mean, L_MIN), L_MAX)
        self.n_lat += 1

    def _clicks_in(self, t0, t1):
        return sum(1 for c in self.clicks if t0 < c <= t1)

    def _learn_decay_window(self):
        """用 ≥0.5s 的无点击窗口估算比例衰减，避免游戏离散步进刷新把单帧衰减放大数倍"""
        if len(self.frames) < 12:
            return
        t2, f2 = self.frames[-1]
        if t2 < self.disturb_t + DISTURB_HOLD:
            return
        cutoff = max(t2 - 1.5, self.disturb_t + DISTURB_HOLD)
        win = [fr for fr in self.frames if fr[0] >= cutoff]
        if len(win) < 10:
            return
        # 找窗口内最早的一帧，使该帧到当前之间完全没有点击生效
        t1 = f1 = None
        idx1 = 0
        for i, (ti, fi) in enumerate(win[:-6]):
            if t2 - ti < 0.50:
                break
            if self._clicks_in(ti - self.L, t2 - self.L) == 0:
                t1, f1, idx1 = ti, fi, i
                break
        if t1 is None or f1 < 0.15 or f2 >= f1 - 0.015:
            return
        dt = t2 - t1
        sub = win[idx1:]
        avg_f = sum(fr[1] for fr in sub) / len(sub)
        if avg_f > 0.12:
            self._learn_decay(((f1 - f2) / dt) / avg_f)

    def _regress(self):
        """用最近 ~2.0s 窗口回归 g：F末 - F首 = g·N - d·avg(F)·ΔT（平滑掉游戏 ~0.6s 的刷新阶梯）"""
        if len(self.frames) < 15:
            return
        t2, f2 = self.frames[-1]
        cutoff = max(t2 - 2.2, self.disturb_t + DISTURB_HOLD)
        win = [fr for fr in self.frames if fr[0] >= cutoff]
        if len(win) < 12:
            return
        t1, f1 = win[0]
        dt = t2 - t1
        if dt < 0.90:
            return
        n = self._clicks_in(t1 - self.L, t2 - self.L)
        if n < 3 and not (n >= 1 and dt >= 1.4 and f2 > f1 + 0.03):
            return
        avg_f = sum(fr[1] for fr in win) / len(win)
        gain = (f2 - f1 + self.d * avg_f * dt) / n
        if gain > 0.001:
            self._learn_gain(gain, 0.35 if n >= 6 else 0.25)

    # ---------- 事件 ----------
    def on_frame(self, t, force):
        """每处理完一帧调用一次"""
        force = float(force)
        # 收鱼过场动画时张力条消失，露出明亮天空会单帧跳到 1.00：不计入真实峰值与学习
        if self.frames and force >= 0.99 and self.frames[-1][1] < 0.90:
            self.disturb_t = t
            return
        # 逼近上限时发生单帧骤升（如鱼突然发力外拉）：短暂冷静 0.14s，防止叠加点击冲破断线
        if self.frames and (force - self.frames[-1][1]) > 0.12 and force >= min(self.ceiling - 0.04, 0.90):
            self._surge_until = max(self._surge_until, t + 0.14)
        self.frames.append((t, force))
        if force > self.max_force:
            self.max_force = force

        # 首竿快速标定（≤0.55s）：看到首次明显上升即算出延迟与单次增益，立刻进入全速控制
        if not self.calib_done and self.first_click is not None:
            if self.min_force is None or force < self.min_force:
                self.min_force = force
            dt0 = t - self.first_click
            frame_dt = (t - self.frames[-2][0]) if len(self.frames) >= 2 else 0.033
            if force >= self.min_force + 0.008:
                if self.min_force >= self.first_force - 0.003 and dt0 <= 0.65:
                    # 仅在帧率很低（frame_dt > 0.08s）时扣除半帧采样量化误差，避免把帧间隔算进延迟
                    lat_est = dt0 - 0.5 * frame_dt if frame_dt > 0.08 else dt0
                    self._learn_latency(lat_est)
                n_landed = max(1, self._clicks_in(self.first_click - 1e-6, t - self.L + 0.03))
                est_g = min(max((force - self.min_force) / n_landed, G_MIN), G_MAX)
                self.g = float(0.5 * self.g + 0.5 * est_g) if frame_dt > 0.08 else float(est_g)
                self._sync_g_hi()
                self.n_gain += 1
                self.calib_done = True
            elif dt0 > self.CALIB_TIMEOUT:
                self.calib_done = True

        if len(self.frames) >= 2:
            (t1, f1), (t2, f2) = self.frames[-2], self.frames[-1]
            dt = t2 - t1
            if 0 < dt <= 0.4:
                n = self._clicks_in(t1 - self.L, t2 - self.L)
                if n == 0 and abs(f2 - f1) > 0.08:
                    self.disturb_t = t2          # 无点击却剧烈跳变：外部扰动（如鱼突拉）
                elif f2 - f1 < -0.10:
                    self.disturb_t = t2          # 张力骤降：外部扰动

        above = force > self.ceiling + 0.03
        if above and not self.was_above:
            self.overshoots += 1
            # 轻度修正延迟窗口，不把 g_hi 滚雪球式抬高导致张力拉不上去
            if t >= self.disturb_t + DISTURB_HOLD and self._clicks_in(t - 0.5, t) >= 2:
                self.L = min(self.L + 0.02, L_MAX)
        self.was_above = above
        self._learn_decay_window()
        self._regress()

    def predict(self, now):
        """估计此刻真实张力：最新读数按比例衰减外推，再加上还没反映到画面里的在途点击"""
        if not self.frames:
            return self.ceiling + 1.0
        t_f, x = self.frames[-1]
        age = max(0.0, now - t_f)
        if age > 0.45:            # 画面停更时不点击
            return self.ceiling + 1.0
        pending = self._clicks_in(t_f - (self.L + 0.02), now)
        return max(0.0, x - self.d * x * age) + self.g_hi * pending

    def allow(self, now):
        """现在是否可以点击一次"""
        if not self.frames:
            return False
        if now < self._surge_until:
            return False
        if not self.calib_done:
            if self.first_click is not None and self.n_clicks >= self.CALIB_CLICKS:
                return False
            if now - self.last_click < self.CALIB_GAP:
                return False
            if self.frames[-1][1] + 0.12 > self.ceiling:
                return False
            return True
        if self.frames[-1][1] >= 0.96:
            return False
        pred = self.predict(now)
        margin = (0.5 * self.g) if self.centered else self.g_hi
        if pred + margin > self.ceiling:
            return False
        # 比例 + 前馈保持速率：低于上限时快点拉升，接近上限时平滑稳住
        err = max(0.0, self.ceiling - pred)
        hold_rate = (self.d * self.ceiling) / max(self.g, 0.005)
        rate = 65.0 * err + hold_rate
        gap = max(self.min_interval, min(0.15, 1.0 / max(rate, 2.0)))
        if now - self.last_click < gap:
            return False
        return True

    def on_click(self, now):
        """发出一次点击后调用"""
        self.clicks.append(now)
        self.last_click = now
        self.n_clicks += 1
        if self.first_click is None and self.frames:
            self.first_click = now
            self.first_force = self.frames[-1][1]
            self.min_force = self.first_force

    def model(self):
        return {'g': round(float(self.g), 4), 'd': round(float(self.d), 4),
                'L': round(float(self.L), 3), 'L_mean': round(float(self.L_mean), 3)}


class AdaptiveCeiling:
    """按每竿结果自动微调张力上限。

    - 原版跟踪值为 0.90、断线点约 0.95、爆发竖针约 0.80；
    - 默认从 0.80 起步（既能迅速拉高张力并攒爆发，又留有约 0.15 安全余量）；
    - 上鱼顺利：逐步上调到用户设定值（最高 0.88）；
    - 断线（实测张力冲到 0.92 以上或超调过多）：下调求稳。
    """

    FLOOR = 0.55
    START = 0.84
    MAX_CEILING = 0.88

    def __init__(self, nominal, ceiling=None):
        self.nominal = min(max(self.FLOOR + 0.05, float(nominal)), self.MAX_CEILING)
        self.ceiling = min(max(float(ceiling if ceiling is not None else self.START), self.FLOOR), self.nominal)

    def on_result(self, caught, max_force, overshoots):
        """返回 (新上限, 调整说明)；caught: 这一竿是否上鱼"""
        old = self.ceiling
        if caught:
            if max_force <= self.ceiling + 0.03:
                self.ceiling = min(self.nominal, self.ceiling + 0.03)
                why = '上鱼顺利，张力上限 +0.03'
            else:
                why = '上鱼，但张力曾冲高，张力上限保持不变'
        elif max_force >= 0.92 or overshoots >= 3:
            self.ceiling = max(self.FLOOR, self.ceiling - 0.07)
            why = '张力过大断线，张力上限 -0.07'
        elif max_force < self.ceiling - 0.15:
            self.ceiling = min(self.nominal, self.ceiling + 0.03)
            why = '未上鱼且张力偏低，张力上限 +0.03'
        else:
            self.ceiling = max(self.FLOOR, self.ceiling - 0.04)
            why = '未上鱼，张力上限 -0.04 求稳'
        return self.ceiling, (f'{why}：{old:.2f} → {self.ceiling:.2f}' if abs(old - self.ceiling) > 1e-9 else why)
