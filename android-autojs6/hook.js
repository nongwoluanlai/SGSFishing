// -*- coding: utf-8 -*-
// 提竿时机识别（OpenCV C++ 原生向量化 + 2 帧定时预测开火）

var Core = org.opencv.core.Core;
var CvType = org.opencv.core.CvType;
var Imgproc = org.opencv.imgproc.Imgproc;
var Mat = org.opencv.core.Mat;
var Rect = org.opencv.core.Rect;
var Scalar = org.opencv.core.Scalar;

var SEARCH_X0 = 0.12, SEARCH_X1 = 0.52;
var SEARCH_Y0 = 0.18, SEARCH_Y1 = 0.85;

function findRuns(indices, gap, minLen) {
    var out = [], start = -1, prev = -1;
    for (var i = 0; i < indices.length; i++) {
        var r = indices[i];
        if (start < 0) { start = prev = r; continue; }
        if (r - prev > gap) {
            if (prev - start + 1 >= minLen) out.push([start, prev]);
            start = r;
        }
        prev = r;
    }
    if (start >= 0 && prev - start + 1 >= minLen) out.push([start, prev]);
    return out;
}

function reduceToIntArray(maskMat, dim) {
    // dim: 0 -> column sums (1 x cols), 1 -> row sums (rows x 1)
    var red = new Mat();
    Core.reduce(maskMat, red, dim, Core.REDUCE_SUM, CvType.CV_32S);
    var n = (dim === 0) ? red.cols() : red.rows();
    var buf = java.lang.reflect.Array.newInstance(java.lang.Integer.TYPE, n);
    red.get(0, 0, buf);
    red.release();
    // mask values are 0 or 255 -> divide by 255 to get pixel counts
    var out = new Array(n);
    for (var i = 0; i < n; i++) out[i] = Math.round(buf[i] / 255);
    return out;
}

/**
 * 在 800x450 BGR Mat 上自动定位提竿量条（支持自定义 searchRect 覆盖默认宽域区间）。
 * 返回 { pointer: Number|null, zones: [[t0,t1],[b0,b1]]|[], xSpan: [x0,x1]|null }
 */
function readGauge(bgr800, searchRect) {
    var h = bgr800.rows(), w = bgr800.cols();
    var sx0, sx1, sy0, sy1;
    if (searchRect) {
        sx0 = Math.max(0, Math.min(w - 2, searchRect.x));
        sy0 = Math.max(0, Math.min(h - 2, searchRect.y));
        sx1 = Math.max(sx0 + 10, Math.min(w, searchRect.x + searchRect.width));
        sy1 = Math.max(sy0 + 20, Math.min(h, searchRect.y + searchRect.height));
    } else {
        sx0 = Math.round(w * SEARCH_X0); sx1 = Math.round(w * SEARCH_X1);
        sy0 = Math.round(h * SEARCH_Y0); sy1 = Math.round(h * SEARCH_Y1);
    }
    var gw = sx1 - sx0, gh = sy1 - sy0;

    var roi = bgr800.submat(new Rect(sx0, sy0, gw, gh));
    var hsv = new Mat();
    Imgproc.cvtColor(roi, hsv, Imgproc.COLOR_BGR2HSV);
    roi.release();

    var green = new Mat(), red1 = new Mat(), red2 = new Mat(), red = new Mat();
    var gray = new Mat(), body = new Mat(), tmp = new Mat();
    try {
        Core.inRange(hsv, new Scalar(54, 65, 105), new Scalar(88, 255, 255), green);
        Core.inRange(hsv, new Scalar(0, 80, 105), new Scalar(14, 255, 255), red1);
        Core.inRange(hsv, new Scalar(168, 80, 105), new Scalar(180, 255, 255), red2);
        Core.bitwise_or(red1, red2, red);
        // 兼容新版游戏变暗的深棕灰轨道（实测 V≈99，下限放宽至 65）
        Core.inRange(hsv, new Scalar(6, 8, 65), new Scalar(40, 95, 215), gray);
        Core.bitwise_or(gray, green, tmp);
        Core.bitwise_or(tmp, red, body);

        var colG = reduceToIntArray(green, 0);
        var colR = reduceToIntArray(red, 0);
        var colBody = reduceToIntArray(body, 0);

        var minG = Math.max(4, Math.floor(0.026 * h));
        var minR = Math.max(3, Math.floor(0.015 * h));
        var minW = Math.max(3, Math.floor(0.006 * w));
        var maxW = Math.max(14, Math.floor(0.045 * w));
        var candCols = [];
        for (var x = 0; x < gw; x++) {
            if (colG[x] >= minG && colR[x] >= minR && colBody[x] / gh >= 0.42) {
                candCols.push(x);
            }
        }
        if (candCols.length < minW) return { pointer: null, zones: [], xSpan: null };

        var colRuns = findRuns(candCols, 2, minW);
        var vgap = Math.max(2, Math.floor(0.006 * h));
        var best = null;

        for (var ri = 0; ri < colRuns.length; ri++) {
            var c0 = colRuns[ri][0], c1 = colRuns[ri][1];
            var cw = c1 - c0 + 1;
            if (cw > maxW) continue;

            var rSub = red.submat(new Rect(c0, 0, cw, gh));
            var gSub = green.submat(new Rect(c0, 0, cw, gh));
            var rRowCnt = reduceToIntArray(rSub, 1);
            var gRowCnt = reduceToIntArray(gSub, 1);
            rSub.release(); gSub.release();

            var rIdx = [], gIdx = [];
            var rowNeed = cw * 0.42;
            for (var y = 0; y < gh; y++) {
                if (rRowCnt[y] >= rowNeed) rIdx.push(y);
                if (gRowCnt[y] >= rowNeed) gIdx.push(y);
            }
            var rRuns = findRuns(rIdx, vgap, Math.max(3, Math.floor(0.015 * h)));
            var gRuns = findRuns(gIdx, vgap, Math.max(3, Math.floor(0.013 * h)));
            if (!rRuns.length || !gRuns.length) continue;

            var rBest = rRuns[0];
            for (var k = 1; k < rRuns.length; k++) {
                if (rRuns[k][1] - rRuns[k][0] > rBest[1] - rBest[0]) rBest = rRuns[k];
            }
            var r0 = rBest[0], r1 = rBest[1];
            if (r1 - r0 + 1 > Math.floor(0.24 * h)) continue;

            var adjG = [];
            var adjTol = Math.floor(0.04 * h);
            var maxGLen = Math.floor(0.16 * h);
            for (var gi = 0; gi < gRuns.length; gi++) {
                var gg = gRuns[gi];
                if (gg[1] - gg[0] + 1 > maxGLen) continue;
                if (Math.abs(gg[1] - r0) <= adjTol || Math.abs(gg[0] - r1) <= adjTol) adjG.push(gg);
            }
            if (!adjG.length) continue;

            var topC = r0, botC = r1;
            for (var ai = 0; ai < adjG.length; ai++) {
                if (adjG[ai][0] < topC) topC = adjG[ai][0];
                if (adjG[ai][1] > botC) botC = adjG[ai][1];
            }
            if (botC - topC + 1 > Math.floor(0.35 * h)) continue;
            var aboveGray = 0.0, belowGray = 0.0;
            if (topC > Math.floor(0.06 * h)) {
                var ag = gray.submat(new Rect(c0, 0, cw, topC));
                aboveGray = Core.mean(ag).val[0] / 255.0;
                ag.release();
            }
            if (gh - botC > Math.floor(0.06 * h)) {
                var bg = gray.submat(new Rect(c0, Math.min(gh - 1, botC + 1), cw, Math.max(1, gh - botC - 1)));
                belowGray = Core.mean(bg).val[0] / 255.0;
                bg.release();
            }
            if (Math.max(aboveGray, belowGray) < 0.25 || (aboveGray + belowGray) < 0.38) continue;

            var bodySum = 0;
            for (var cx = c0; cx <= c1; cx++) bodySum += colBody[cx];
            var score = (bodySum / (cw * gh)) * cw;
            if (!best || score > best.score) {
                best = { score: score, c0: c0, c1: c1, adjG: adjG, r0: r0, r1: r1 };
            }
        }

        if (!best) return { pointer: null, zones: [], xSpan: null };

        var topGs = [], botGs = [];
        var nearTol = Math.floor(0.03 * h);
        for (var i = 0; i < best.adjG.length; i++) {
            var g = best.adjG[i];
            if (g[1] <= best.r0 + nearTol) topGs.push(g);
            if (g[0] >= best.r1 - nearTol) botGs.push(g);
        }
        var t0 = sy0 + (topGs.length ? topGs[0][0] : best.r0);
        var t1 = sy0 + (topGs.length ? topGs[topGs.length - 1][1] : best.r0);
        var b0 = sy0 + (botGs.length ? botGs[0][0] : best.r1);
        var b1 = sy0 + (botGs.length ? botGs[botGs.length - 1][1] : best.r1);

        // 指针定位（金黄色 H∈[12,34], S>=70, V>=180）
        var bcw = best.c1 - best.c0 + 1;
        var pHsv = hsv.submat(new Rect(best.c0, 0, bcw, gh));
        var pMask = new Mat();
        Core.inRange(pHsv, new Scalar(12, 70, 180), new Scalar(34, 255, 255), pMask);
        var pRowCnt = reduceToIntArray(pMask, 1);
        pMask.release(); pHsv.release();

        var need = Math.max(2, bcw * 0.45);
        var pIdx = [];
        for (var py = 0; py < gh; py++) {
            if (pRowCnt[py] >= need) pIdx.push(py);
        }
        var maxSpan = Math.max(7, Math.floor(0.030 * h));
        var pRuns = findRuns(pIdx, 2, 1);
        var pointer = null, bestSpan = null;
        for (var pi = 0; pi < pRuns.length; pi++) {
            var pr = pRuns[pi];
            if (pr[1] - pr[0] <= maxSpan) {
                if (!bestSpan || (pr[1] - pr[0]) >= (bestSpan[1] - bestSpan[0])) bestSpan = pr;
            }
        }
        if (bestSpan) pointer = sy0 + 0.5 * (bestSpan[0] + bestSpan[1]);

        return {
            pointer: pointer,
            zones: [[t0, t1], [b0, b1]],
            xSpan: [sx0 + best.c0, sx0 + best.c1]
        };
    } finally {
        hsv.release(); green.release(); red1.release(); red2.release();
        red.release(); gray.release(); body.release(); tmp.release();
    }
}

/** 2 帧估速 + 精确未来时刻预约开火（极度适合手机 10~15fps 截屏场景） */
function HookTracker(latencySec) {
    this.latency = (latencySec !== undefined) ? latencySec : 0.085;
    this.reset();
}

HookTracker.prototype.reset = function () {
    this.track = [];
    this.seen = false;
    this.gaugeFirstT = null;
    this.fixedZones = null;
    this.missing = 0;
    this.lastSpeed = null;
    this.fireAt = null;
    this.fireReason = '';
};

HookTracker.prototype.due = function (nowSec) {
    if (this.fireAt !== null && nowSec >= this.fireAt) {
        var r = this.fireReason || 'perfect';
        this.fireAt = null;
        return r;
    }
    return '';
};

HookTracker.prototype._estimateSpeed = function (scale) {
    var n = this.track.length;
    if (n < 2) return this.lastSpeed === null ? 250.0 * scale : this.lastSpeed;
    if (n >= 3) {
        var dyPrev = this.track[n - 2][1] - this.track[n - 3][1];
        var dyLast = this.track[n - 1][1] - this.track[n - 2][1];
        if (dyPrev * dyLast < 0 && Math.abs(dyLast) >= 3.0 * scale) {
            this.track = this.track.slice(-2);
            n = 2;
        }
    }
    var dt = this.track[n - 1][0] - this.track[0][0];
    var dy = this.track[n - 1][1] - this.track[0][1];
    if (dt >= 0.025 && Math.abs(dy) >= 2.5 * scale) {
        var raw = dy / dt;
        var sign = raw >= 0 ? 1.0 : -1.0;
        var spd = sign * Math.min(Math.max(Math.abs(raw), 150.0 * scale), 360.0 * scale);
        if (this.lastSpeed !== null && this.lastSpeed * spd > 0) {
            spd = 0.45 * this.lastSpeed + 0.55 * spd;
        }
        this.lastSpeed = spd;
        return spd;
    }
    return this.lastSpeed === null ? 250.0 * scale : this.lastSpeed;
};

HookTracker.prototype.feed = function (tFrame, pointer, zones, height) {
    if (zones && zones.length >= 2 && this.gaugeFirstT === null) this.gaugeFirstT = tFrame;
    if (zones && zones.length >= 2) {
        if (!this.fixedZones || (pointer !== null && (pointer < zones[0][0] - 8 || pointer > zones[1][1] + 8))) {
            this.fixedZones = zones;
        }
    }
    if (pointer === null) {
        if (this.seen && this.track.length >= 2) {
            this.missing += 1;
            if (!zones || !zones.length || this.missing >= 4) {
                this.fireAt = null;
                return 'gone';
            }
            return '';
        }
        if (this.gaugeFirstT !== null && zones && zones.length && tFrame - this.gaugeFirstT >= 0.60) {
            return 'gauge_timer';
        }
        return '';
    }

    this.seen = true;
    this.missing = 0;
    var useZones = this.fixedZones || zones;
    if (!useZones || useZones.length < 2) return '';

    if (!this.track.length || pointer !== this.track[this.track.length - 1][1] || tFrame - this.track[this.track.length - 1][0] >= 0.015) {
        this.track.push([tFrame, pointer]);
        if (this.track.length > 6) this.track = this.track.slice(-6);
    }

    var scale = height / 448.0;
    var speed = this._estimateSpeed(scale);
    var yPred = pointer + speed * this.latency;
    var top0 = useZones[0][0], top1 = useZones[0][1];
    var bot0 = useZones[1][0], bot1 = useZones[1][1];
    var band0 = top0, band1 = bot1;
    var bull0 = bot0 > top1 ? top1 : band0;
    var bull1 = bot0 > top1 ? bot0 : band1;
    var bullseye = 0.5 * (bull0 + bull1);
    var tol = Math.max(6.0 * scale, 0.35 * (bull1 - bull0));

    this.fireAt = null;
    if (this.track.length >= 2 && this.lastSpeed !== null) {
        var eta = (bullseye - pointer) / speed - this.latency;
        if (eta > 0.0 && eta <= 0.50) {
            this.fireAt = tFrame + eta;
            this.fireReason = 'perfect';
        }
    }

    if (speed > 0) {
        if (yPred >= bullseye - tol && yPred <= band1 - 2) {
            this.fireAt = null;
            if (yPred >= bull0 - 2 && yPred <= bull1 + 2) return 'perfect';
            return yPred < bull0 ? 'top' : 'bottom';
        }
        if (this.gaugeFirstT !== null && tFrame - this.gaugeFirstT > 3.5 && yPred > band1) {
            this.fireAt = null;
            return 'late';
        }
    } else {
        if (yPred >= band0 + 2 && yPred <= bullseye + tol) {
            this.fireAt = null;
            if (yPred >= bull0 - 2 && yPred <= bull1 + 2) return 'perfect';
            return yPred < bull0 ? 'top' : 'bottom';
        }
        if (this.gaugeFirstT !== null && tFrame - this.gaugeFirstT > 3.5 && yPred < band0) {
            this.fireAt = null;
            return 'late';
        }
    }
    return '';
};

module.exports = { readGauge: readGauge, HookTracker: HookTracker };
