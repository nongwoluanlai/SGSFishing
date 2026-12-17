// -*- coding: utf-8 -*-
// 预测式张力控制器 + 跨竿自适应上限（针对手机 ~10fps 场景优化：防爆线硬护栏 + 防增益漂低 + 低张力提速）

function clamp(v, lo, hi) { return v < lo ? lo : (v > hi ? hi : v); }

function TensionController(ceiling) {
    this.g = 0.032;
    this.d = 0.14;
    this.L = 0.18;
    this.L_mean = 0.18;
    this.g_hi = 0.04;
    this.n_gain = 0;
    this.n_lat = 0;
    this.reset(ceiling !== undefined ? ceiling : 0.90);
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
    if (saved.L) { this.L = clamp(Number(saved.L), 0.06, 0.24); this.n_lat = Math.max(this.n_lat, 1); }
    if (saved.L_mean) this.L_mean = clamp(Number(saved.L_mean), 0.06, 0.24);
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
    // 仅在逼近目标张力且单帧骤升 > 0.12 时短暂冷静 0.14s，避免在较低张力区被误停手
    if (this.frames.length && (force - this._prev_f) > 0.12 && force >= Math.min(this.ceiling - 0.02, 0.92)) {
        this._surge_until = Math.max(this._surge_until, t + 0.14);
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
            // 限制 L 上限 0.24s，避免首帧抖动把在途点击算多导致实际张力长期偏低
            var lat = clamp(t - pt, 0.06, 0.24);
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
    // 围绕用户设定的 ceiling 上下微幅波动，仅在超过 ceiling+0.01 或逼近断线点 0.99 时硬停手
    if (curF >= this.ceiling + 0.01 || curF >= 0.99) return false;
    if (t < this._surge_until) return false;
    var minGap = (curF < this.ceiling - 0.12) ? 0.035 : ((this.n_clicks < 2 && this.n_lat === 0) ? 0.09 : 0.05);
    if (t - this._last_click < minGap) return false;
    var pred = this.predict(t);
    // 中心化判据：pred + 0.5*g <= ceiling，使实际张力以用户设定值为中心波动，不再整体偏低
    return (pred + 0.5 * this.g) <= this.ceiling;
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

function AdaptiveCeiling(nominal) {
    // 严格锁定用户设定的目标张力（0.80 ~ 0.99，默认 0.90），不再自动下调漂低
    this.nominal = clamp(Number(nominal || 0.90), 0.80, 0.99);
    this.ceiling = this.nominal;
}

AdaptiveCeiling.prototype.onResult = function (caught, maxForce, overshoots) {
    this.ceiling = this.nominal;
    return {
        ceiling: this.ceiling,
        changed: false,
        reason: '保持目标张力 ' + this.ceiling.toFixed(2)
    };
};

module.exports = { TensionController: TensionController, AdaptiveCeiling: AdaptiveCeiling };
