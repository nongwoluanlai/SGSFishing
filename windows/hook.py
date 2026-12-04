# -*- coding: utf-8 -*-
"""提竿时机识别：连续观测、帧龄补偿与可取消的短时预约。

咬钩后画面偏左区域出现一条竖向量条，金橙色指针在量条内上下匀速移动：
- 中间红橙段为「完美刺鱼（鱼初始体力 -20%）」；
- 上下两段绿色为「精彩刺鱼（鱼初始体力 -10%）」；
- 整段「绿-红-绿」为连续有效命中区，灰色轨道为脱钩/差区。

改进要点：
1. 在宽横向区间 [0.12w, 0.52w] 内自动定位量条，并返回精确 X 坐标供界面精准叠加；
2. 兼容不同显卡/渲染器（Vulkan/DX/OpenGL）、Limited RGB、H.264 压缩与高分屏；
3. 从实测运动估速，把识别和调度耗时计入落点预测；
4. 双向跟踪，漏检、折返或观测过期时取消预约；预测目标不等于游戏确认的刺鱼效果。
"""
import cv2
import numpy as np

# 宽域搜索范围（相对画面尺寸）
SEARCH_X0, SEARCH_X1 = 0.12, 0.52
SEARCH_Y0, SEARCH_Y1 = 0.18, 0.85


def _runs(rows, gap=2, min_len=4):
    """把行号合并成连续段 [(起, 止), ...]"""
    out, start, prev = [], None, None
    for r in rows:
        if start is None:
            start = prev = r
            continue
        if r - prev > gap:
            if prev - start + 1 >= min_len:
                out.append((start, prev))
            start = r
        prev = r
    if start is not None and prev - start + 1 >= min_len:
        out.append((start, prev))
    return out


def read_gauge_detail(frame):
    """自动定位并读取提竿量条。

    返回 (pointer_y 或 None, [(上绿顶, 上绿底), (下绿顶, 下绿底)], (x0, x1) 或 None)。
    未检测到量条时返回 (None, [], None)。
    """
    if frame is None or frame.ndim != 3:
        return None, [], None
    orig_h, orig_w = frame.shape[:2]
    scale = 1.0
    work = frame
    if orig_w > 960:
        scale = 800.0 / orig_w
        work = cv2.resize(frame, (800, max(1, int(round(orig_h * scale)))), interpolation=cv2.INTER_AREA)

    h, w = work.shape[:2]
    sx0, sx1 = int(round(w * SEARCH_X0)), int(round(w * SEARCH_X1))
    sy0, sy1 = int(round(h * SEARCH_Y0)), int(round(h * SEARCH_Y1))
    roi = work[sy0:sy1, sx0:sx1]
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    hue, sat, val = hsv[..., 0], hsv[..., 1], hsv[..., 2]

    # 放宽色偏/亮度容差，兼容 Vulkan/DX/OpenGL 渲染器、HDR/Limited RGB 与 H.264 压缩
    green = (hue >= 50) & (hue <= 98) & (sat >= 55) & (val >= 105)
    red = ((hue <= 14) | (hue >= 168)) & (sat >= 80) & (val >= 105)
    gray = (hue >= 6) & (hue <= 42) & (sat >= 8) & (sat <= 95) & (val >= 95) & (val <= 215)

    gh = sy1 - sy0
    min_g = max(4, int(0.026 * h))
    min_r = max(3, int(0.015 * h))
    col_g = green.sum(axis=0)
    col_r = red.sum(axis=0)
    col_body = (gray | green | red).mean(axis=0)

    min_w = max(3, int(0.006 * w))
    max_w = max(14, int(0.045 * w))
    cand_cols = np.where((col_g >= min_g) & (col_r >= min_r) & (col_body >= 0.42))[0]
    if len(cand_cols) < min_w:
        return None, [], None

    best = None
    vgap = max(2, int(0.006 * h))
    for c0, c1 in _runs(cand_cols.tolist(), gap=2, min_len=min_w):
        cw = c1 - c0 + 1
        if cw > max_w:
            continue
        sub_r = red[:, c0:c1 + 1].mean(axis=1) >= 0.42
        sub_g = green[:, c0:c1 + 1].mean(axis=1) >= 0.42
        r_runs = _runs(np.where(sub_r)[0].tolist(), gap=vgap, min_len=max(3, int(0.015 * h)))
        g_runs = _runs(np.where(sub_g)[0].tolist(), gap=vgap, min_len=max(3, int(0.013 * h)))
        if not r_runs or not g_runs:
            continue
        r_best = max(r_runs, key=lambda x: x[1] - x[0])
        r0, r1 = r_best
        if r1 - r0 + 1 > int(0.24 * h):
            continue
        adj_g = [g for g in g_runs if abs(g[1] - r0) <= int(0.04 * h) or abs(g[0] - r1) <= int(0.04 * h)]
        if not adj_g:
            continue
        top_c = min(r0, min(g[0] for g in adj_g))
        bot_c = max(r1, max(g[1] for g in adj_g))
        above_gray = gray[:max(1, top_c), c0:c1 + 1].mean() if top_c > int(0.06 * h) else 0.0
        below_gray = gray[min(gh - 1, bot_c + 1):, c0:c1 + 1].mean() if gh - bot_c > int(0.06 * h) else 0.0
        if max(above_gray, below_gray) < 0.25 or (above_gray + below_gray) < 0.38:
            continue
        score = float(col_body[c0:c1 + 1].mean()) * cw
        if best is None or score > best[0]:
            best = (score, c0, c1, adj_g, r_best)

    if best is None:
        return None, [], None

    _, c0, c1, adj_g, (r0, r1) = best
    top_gs = [g for g in adj_g if g[1] <= r0 + int(0.03 * h)]
    bot_gs = [g for g in adj_g if g[0] >= r1 - int(0.03 * h)]
    t0 = sy0 + (min(g[0] for g in top_gs) if top_gs else r0)
    t1 = sy0 + (max(g[1] for g in top_gs) if top_gs else r0)
    b0 = sy0 + (min(g[0] for g in bot_gs) if bot_gs else r1)
    b1 = sy0 + (max(g[1] for g in bot_gs) if bot_gs else r1)

    cw = c1 - c0 + 1
    p_hue = hue[:, c0:c1 + 1]
    p_sat = sat[:, c0:c1 + 1]
    p_val = val[:, c0:c1 + 1]
    # 金黄色指针：与红心区分离，放宽 V≥180 / S≥70 兼容低码率与暗色屏
    core = (p_hue >= 12) & (p_hue <= 34) & (p_sat >= 70) & (p_val >= 180)
    need = max(2, cw * 0.45)
    prows = np.where(core.sum(axis=1) >= need)[0]
    pointer = None
    max_span = max(7, int(0.030 * h))
    pruns = [r for r in _runs(prows.tolist(), gap=2, min_len=1) if r[1] - r[0] <= max_span]
    if pruns:
        pr = max(pruns, key=lambda r: float(p_val[r[0]:r[1] + 1].mean()))
        pointer = (sy0 + 0.5 * (pr[0] + pr[1])) / scale

    inv = 1.0 / scale
    zones = [(int(round(t0 * inv)), int(round(t1 * inv))), (int(round(b0 * inv)), int(round(b1 * inv)))]
    x_span = (int(round((sx0 + c0) * inv)), int(round((sx0 + c1) * inv)))
    return pointer, zones, x_span


def read_gauge(frame):
    """兼容旧接口：返回 (pointer_y 或 None, [(上绿顶, 上绿底), (下绿顶, 下绿底)])"""
    ptr, zones, _ = read_gauge_detail(frame)
    return ptr, zones


class HookTracker:
    """跟踪量条指针，瞄准中间红心区（完美刺鱼 -20%）并支持 2 帧定时开火。

    用法：
    - 每来一帧调用 feed(t_frame, pointer, zones, height)：
      返回非空字符串表示立刻提竿；返回 '' 时可检查 due(now) 实现低帧率下的毫秒级定时开火。
    """

    def __init__(self, latency=0.095):
        self.latency = float(latency)
        self.reset()

    MAX_FRAME_AGE = 0.20

    def reset(self):
        self.track = []          # (帧时刻, 指针 y)
        self.seen = False
        self.gauge_first_t = None
        self.fixed_zones = None  # 锁定指针未遮挡彩区时的干净绿红区坐标
        self.missing = 0
        self.last_speed = None
        self.fire_at = None      # 预测的精准开火时刻（perf_counter）
        self.fire_reason = ''
        self.last_frame_t = None
        self.fire_deadline = None
        self.fired = False

    def due(self, now):
        """低帧率定时触发：到达预测开火时刻即返回决策字符串，否则返回 ''"""
        if self.fired or self.last_frame_t is None:
            return ''
        if now - self.last_frame_t > self.MAX_FRAME_AGE or (self.fire_deadline is not None and now > self.fire_deadline):
            self.fire_at = None
            return ''
        if self.fire_at is not None and now >= self.fire_at:
            reason = self.fire_reason or 'perfect'
            self.fire_at = None
            self.fired = True
            return reason
        return ''

    def _estimate_speed(self, scale):
        """2 帧起估速，多帧平滑；自动识别下行与触底折返上行"""
        n = len(self.track)
        if n < 2:
            return None
        # 检测是否刚发生折返（最近两步反向）
        if n >= 3:
            dy_prev = self.track[-2][1] - self.track[-3][1]
            dy_last = self.track[-1][1] - self.track[-2][1]
            if dy_prev * dy_last < 0 and abs(dy_last) >= 3.0 * scale:
                self.track = self.track[-2:]
                n = 2
        dt = self.track[-1][0] - self.track[0][0]
        dy = self.track[-1][1] - self.track[0][1]
        if dt >= 0.025 and abs(dy) >= 2.5 * scale:
            raw = dy / dt
            if abs(raw) > 1200.0 * scale:
                self.track = self.track[-1:]
                self.last_speed = None
                return None
            # 不再把慢指针强行当作 150px/s，也不把快指针截成 360px/s。
            spd = raw
            self.last_speed = spd
            return spd
        return None

    def feed(self, t_frame, pointer, zones, height, now=None):
        now = t_frame if now is None else now
        if self.fired or (self.last_frame_t is not None and t_frame <= self.last_frame_t):
            return ''
        self.last_frame_t = t_frame
        self.fire_at = self.fire_deadline = None
        if now - t_frame > self.MAX_FRAME_AGE:
            self.track = []
            self.last_speed = None
            return ''
        scale = height / 448.0
        if zones and self.gauge_first_t is None:
            self.gauge_first_t = t_frame
        if zones and len(zones) >= 2:
            if self.fixed_zones is None or (pointer is not None and (pointer < zones[0][0] - 8 * scale or pointer > zones[1][1] + 8 * scale)):
                if self.fixed_zones is not None and abs(zones[0][0] - self.fixed_zones[0][0]) > 12 * scale:
                    self.track = []
                    self.last_speed = None
                self.fixed_zones = zones
        if pointer is None or not zones:
            self.missing += 1
            # 漏检不等于到达命中区：取消预约，等待新的有效观测。
            if self.missing >= 3:
                self.track = []
                self.last_speed = None
            return ''

        self.seen = True
        self.missing = 0
        use_zones = self.fixed_zones or zones
        if not use_zones or len(use_zones) < 2:
            return ''

        if not self.track or abs(pointer - self.track[-1][1]) >= 2 * scale:
            self.track.append((t_frame, pointer))
            self.track = self.track[-6:]
        elif t_frame - self.track[-1][0] > self.MAX_FRAME_AGE:
            self.track = [(t_frame, pointer)]
            self.last_speed = None

        speed = self._estimate_speed(scale)
        if speed is None:
            return ''

        # 帧已经在识别/调度中花费的时间与输入延迟都要补偿。
        y_pred = pointer + speed * (self.latency + max(0.0, now - t_frame))
        (top0, top1), (bot0, bot1) = use_zones[0], use_zones[1]
        band0, band1 = top0, bot1
        bull0, bull1 = (top1, bot0) if bot0 > top1 else (band0, band1)
        bullseye = 0.5 * (bull0 + bull1)
        tol = max(6.0 * scale, 0.35 * (bull1 - bull0))

        # 精确预约到达红心的未来开火时刻（仅在已有 ≥2 帧实测速度且正朝向红心移动时预约）
        if len(self.track) >= 2 and self.last_speed is not None:
            eta = (bullseye - pointer) / speed - self.latency
            if now < t_frame + eta <= now + self.MAX_FRAME_AGE:
                self.fire_at = t_frame + eta
                self.fire_deadline = self.fire_at + min(0.035, (bull1 - bull0) / (2 * abs(speed)))
                self.fire_reason = 'perfect'

        if speed > 0:
            if bullseye - tol <= y_pred <= band1 - 2:
                self.fire_at = None
                self.fired = True
                if bull0 - 2 <= y_pred <= bull1 + 2:
                    return 'perfect'
                return 'top' if y_pred < bull0 else 'bottom'
        else:
            if band0 + 2 <= y_pred <= bullseye + tol:
                self.fire_at = None
                self.fired = True
                if bull0 - 2 <= y_pred <= bull1 + 2:
                    return 'perfect'
                return 'top' if y_pred < bull0 else 'bottom'
        return ''
