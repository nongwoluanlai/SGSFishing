// -*- coding: utf-8 -*-
// 预测式张力控制器 + 跨竿自适应上限（针对手机 ~10fps 场景优化：防爆线硬护栏 + 防增益漂低 + 低张力提速）

function clamp(v, lo, hi) { return v < lo ? lo : (v > hi ? hi : v); }

function TensionController(ceiling) {
    this.g = 0.032;
    this.d = 0.14;
    this.L = 0.22;
    this.L_mean = 0.22;
    this.g_hi = 0.04;
    this.n_gain = 0;
    this.n_lat = 0;
    this.reset(ceiling !== undefined ? ceiling : 0.86);
}

TensionController.prototype.reset = function (ceiling) {
    if (ceiling !== undefined) this.ceiling = ceiling;
    this.frames = [];
    this.clicks = [];
    this.pending = [];
    this.probe = null;
    this.max_force = 0.0;
    this.overshoots = 0;
    this.n_clicks = 0;
    this._over = false;
    this._last_click = -1e9;
    this._prev_f = 0.0;
    this._surge_until = -1e9;
};

TensionController.prototype.loadModel = function (saved) {
    if (!saved) return;
    if (saved.g) { this.g = clamp(Number(saved.g), 0.015, 0.16); this.g_hi = Math.max(this.g, 0.03); this.n_gain = Math.max(this.n_gain, 1); }
    if (saved.d) this.d = clamp(Number(saved.d), 0.03, 0.7);
    if (saved.L) { this.L = clamp(Number(saved.L), 0.06, 0.32); this.n_lat = Math.max(this.n_lat, 1); }
    if (saved.L_mean) this.L_mean = clamp(Number(saved.L_mean), 0.06, 0.32);
};

TensionController.prototype.model = function () {
    return {
        g: Math.round(this.g * 10000) / 10000,
        d: Math.round(this.d * 1000) / 1000,
        L: Math.round(this.L * 1000) / 1000,
        L_mean: Math.round(this.L_mean * 1000) / 1000
    };
};

TensionController.prototype.onFrame = function (t, force) {
    // 仅在较高张力 (>=0.78) 且单帧骤升 > 0.10 时短暂冷静 0.18s，避免过度保守
    if (this.frames.length && (force - this._prev_f) > 0.10 && force >= 0.78) {
        this._surge_until = Math.max(this._surge_until, t + 0.18);
    }

    if (force < 0.99 || this._prev_f >= 0.70) {
        if (force > this.max_force) this.max_force = force;
        if (force > this.ceiling + 0.05) {
            if (!this._over) { this.overshoots += 1; this._over = true; }
        } else if (force < this.ceiling - 0.03) {
            this._over = false;
        }
    }
    this._prev_f = force;
    this.frames.push([t, force]);
    if (this.frames.length > 16) this.frames.shift();

    if (this.probe) {
        var pt = this.probe[0], pf = this.probe[1];
        if (force > pf + 0.015) {
            // 手机截屏约 90ms/帧，限制 L 上限 0.32s，避免首帧抖动把在途点击算多导致大鱼张力卡在 0.6
            var lat = clamp(t - pt, 0.06, 0.32);
            this.L = this.n_lat === 0 ? lat : (0.7 * this.L + 0.3 * lat);
            this.L_mean = this.n_lat === 0 ? lat : (0.75 * this.L_mean + 0.25 * lat);
            this.n_lat += 1;
            this.probe = null;
        } else if (t - pt > 0.5) {
            this.probe = null;
        }
    }

    if (this.frames.length >= 4) {
        var f0 = this.frames[this.frames.length - 4];
        var f1 = this.frames[this.frames.length - 1];
        var dt = f1[0] - f0[0];
        var lastClick = this.clicks.length ? this.clicks[this.clicks.length - 1] : -1e9;
        if (dt > 0.08 && t - lastClick > this.L + 0.12 && f0[1] > 0.25 && f1[1] < f0[1] - 0.005) {
            var rate = clamp((f0[1] - f1[1]) / (dt * Math.max(f0[1], 0.2)), 0.03, 0.7);
            this.d = 0.85 * this.d + 0.15 * rate;
        }
    }

    if (this.frames.length >= 2) {
        var prev = this.frames[this.frames.length - 2];
        var df = force - prev[1];
        var dtf = t - prev[0];
        if (df > 0.008 && dtf > 0 && dtf < 0.28) {
            var cutoff = t - this.L_mean;
            var recent = 0;
            for (var i = 0; i < this.clicks.length; i++) {
                if (this.clicks[i] >= cutoff - dtf && this.clicks[i] <= cutoff + 0.05) recent++;
            }
            if (recent > 0) {
                // 下限 0.015，彻底杜绝 g 漂低引发的“莫名其妙狂点断线”
                var est = clamp((df + this.d * prev[1] * dtf) / recent, 0.015, 0.16);
                if (est <= this.g_hi * 2.2) {
                    this.g = this.n_gain === 0 ? est : (0.75 * this.g + 0.25 * est);
                    this.g_hi = Math.max(this.g, 0.96 * this.g_hi);
                    this.n_gain += 1;
                }
            }
        }
    }

    var keep = [];
    for (var j = 0; j < this.pending.length; j++) {
        if (t - this.pending[j] < this.L + 0.04) keep.push(this.pending[j]);
    }
    this.pending = keep;
};

TensionController.prototype.predict = function (t) {
    if (!this.frames.length) return 0.0;
    var last = this.frames[this.frames.length - 1];
    var dt = Math.max(0.0, t - last[0]);
    var decayed = last[1] * Math.exp(-this.d * dt);
    var inFlight = 0;
    for (var i = 0; i < this.pending.length; i++) {
        if (t - this.pending[i] <= this.L) inFlight++;
    }
    return decayed + inFlight * this.g;
};

TensionController.prototype.allow = function (t) {
    if (!this.frames.length) return false;
    var curF = this.frames[this.frames.length - 1][1];
    // 断线点在 1.00：紧贴用户 ceiling 运行，仅在逼近 ceiling-0.015 或 0.95 时硬停手
    if (curF >= this.ceiling - 0.015 || curF >= 0.95) return false;
    if (t < this._surge_until) return false;
    var minGap = (curF < 0.72) ? 0.038 : ((this.n_clicks < 2 && this.n_lat === 0) ? 0.10 : 0.055);
    if (t - this._last_click < minGap) return false;
    var pred = this.predict(t);
    var margin = Math.max(0.012, 0.35 * this.g);
    return (pred + this.g) <= (this.ceiling - margin);
};

TensionController.prototype.onClick = function (t) {
    this._last_click = t;
    this.n_clicks += 1;
    this.clicks.push(t);
    if (this.clicks.length > 40) this.clicks.shift();
    this.pending.push(t);
    if (this.n_clicks === 1 && this.frames.length) {
        this.probe = [t, this.frames[this.frames.length - 1][1]];
    }
};

function AdaptiveCeiling(nominal, savedCeiling) {
    this.nominal = clamp(Number(nominal || 0.90), 0.55, 0.96);
    this.ceiling = savedCeiling !== undefined && savedCeiling !== null
        ? clamp(Number(savedCeiling), 0.55, this.nominal)
        : Math.min(0.90, this.nominal);
}

AdaptiveCeiling.prototype.onResult = function (caught, maxForce, overshoots) {
    var prev = this.ceiling;
    var reason = '';
    if (!caught) {
        this.ceiling = clamp(this.ceiling - 0.06, 0.55, this.nominal);
        reason = '断线，上限 -0.06';
    } else if (overshoots > 0 || maxForce > this.ceiling + 0.05) {
        this.ceiling = clamp(this.ceiling - 0.02, 0.55, this.nominal);
        reason = '过冲求稳，上限 -0.02';
    } else {
        this.ceiling = clamp(this.ceiling + 0.02, 0.55, this.nominal);
        reason = '上鱼顺利，上限 +0.02';
    }
    return { ceiling: this.ceiling, changed: Math.abs(this.ceiling - prev) > 1e-6, reason: reason };
};

module.exports = { TensionController: TensionController, AdaptiveCeiling: AdaptiveCeiling };
