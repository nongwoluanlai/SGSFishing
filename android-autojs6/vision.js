// -*- coding: utf-8 -*-
// 遛鱼状态 / 张力条 / 爆发点 / 摆竿 / 斩杀按钮 / 结算与换饵识别（OpenCV 原生加速 + 超宽屏双保险）

var Core = org.opencv.core.Core;
var CvType = org.opencv.core.CvType;
var Imgcodecs = org.opencv.imgcodecs.Imgcodecs;
var Imgproc = org.opencv.imgproc.Imgproc;
var Mat = org.opencv.core.Mat;
var Point = org.opencv.core.Point;
var Rect = org.opencv.core.Rect;
var Scalar = org.opencv.core.Scalar;
var Size = org.opencv.core.Size;

var BUTTON_FILES = ['u.png', 'd.png', 'l.png', 'r.png', 'feng.png', 'huo.png', 'lei.png', 'dian.png'];
var BUTTON_NAMES = ['up', 'down', 'left', 'right', 'feng', 'huo', 'lei', 'dian'];

function loadTpl(path, flags, size) {
    var m = Imgcodecs.imread(path, flags);
    if (m.empty()) throw new Error('无法读取模板图: ' + path);
    if (size) {
        var r = new Mat();
        Imgproc.resize(m, r, size, 0, 0, Imgproc.INTER_LINEAR);
        m.release();
        return r;
    }
    return m;
}

function matchOne(img, tpl, thresh) {
    if (img.rows() < tpl.rows() || img.cols() < tpl.cols()) return { ok: false, val: 0, x: 0, y: 0 };
    var res = new Mat();
    Imgproc.matchTemplate(img, tpl, res, Imgproc.TM_CCOEFF_NORMED);
    var mm = Core.minMaxLoc(res);
    res.release();
    if (mm.maxVal >= thresh) {
        return { ok: true, val: mm.maxVal, x: Math.round(mm.maxLoc.x), y: Math.round(mm.maxLoc.y) };
    }
    return { ok: false, val: mm.maxVal, x: 0, y: 0 };
}

function Vision(assetsDir, forceRect, cyRect, killRect) {
    this.dir = assetsDir.replace(/\/$/, '') + '/';
    this.FILL_V = 190;
    this.marker = null;
    this.swingRect = null;

    // 800x450 虚拟画布下的标准区域（支持由自定义张力框 / 终结框覆盖）
    this.forceRect = forceRect || new Rect(248, 27, 308, 33);   // [0.31..0.695, 0.06..0.133]
    this.cyRect = cyRect || new Rect(232, 63, 336, 12);         // [0.29..0.71, 0.14..0.1667]
    this.killRect = killRect || new Rect(100, 38, 600, 108);

    this.tplFinish = loadTpl(this.dir + 'finish.png', Imgcodecs.IMREAD_COLOR, new Size(40, 40));
    this.tplSwing = loadTpl(this.dir + 'swing.png', Imgcodecs.IMREAD_GRAYSCALE, new Size(80, 30));
    this.tplBtns = {};
    for (var i = 0; i < BUTTON_NAMES.length; i++) {
        this.tplBtns[BUTTON_NAMES[i]] = loadTpl(this.dir + BUTTON_FILES[i], Imgcodecs.IMREAD_GRAYSCALE, new Size(40, 40));
    }

    this.tplAgain = loadTpl(this.dir + 'again.png', Imgcodecs.IMREAD_GRAYSCALE, null);
    this.tplPrice = loadTpl(this.dir + 'result_price.png', Imgcodecs.IMREAD_GRAYSCALE, null);
    this.tplBroke = loadTpl(this.dir + 'result_broke.png', Imgcodecs.IMREAD_GRAYSCALE, null);
    this.tplMissed = loadTpl(this.dir + 'result_missed.png', Imgcodecs.IMREAD_GRAYSCALE, null);
    this.tplBaitEmpty = loadTpl(this.dir + 'bait_empty.png', Imgcodecs.IMREAD_GRAYSCALE, null);
    this.tplBaitUse = loadTpl(this.dir + 'bait_use.png', Imgcodecs.IMREAD_GRAYSCALE, null);
}

Vision.prototype._barFill = function (bgr800, rect) {
    var roi = bgr800.submat(rect);
    var hsv = new Mat();
    Imgproc.cvtColor(roi, hsv, Imgproc.COLOR_BGR2HSV);
    roi.release();
    var h = hsv.rows(), w = hsv.cols();
    var y0 = Math.floor(h * 0.25), y1 = Math.max(y0 + 1, Math.floor(h * 0.8));
    var mid = hsv.submat(new Rect(0, y0, w, y1 - y0));
    var mask = new Mat();
    Core.inRange(mid, new Scalar(0, 0, this.FILL_V), new Scalar(180, 255, 255), mask);
    var red = new Mat();
    Core.reduce(mask, red, 0, Core.REDUCE_SUM, CvType.CV_32S);
    var buf = java.lang.reflect.Array.newInstance(java.lang.Integer.TYPE, w);
    red.get(0, 0, buf);
    hsv.release(); mid.release(); mask.release(); red.release();

    var mh = y1 - y0;
    var need = mh * 255 * 0.45;
    var rightmost = -1;
    for (var x = w - 1; x >= 0; x--) {
        if (buf[x] >= need) { rightmost = x; break; }
    }
    return rightmost >= 0 ? (rightmost + 1) / w : 0.0;
};

Vision.prototype._findMarker = function (bgr800) {
    var roi = bgr800.submat(this.forceRect);
    var hsv = new Mat();
    Imgproc.cvtColor(roi, hsv, Imgproc.COLOR_BGR2HSV);
    roi.release();
    var chans = new java.util.ArrayList();
    Core.split(hsv, chans);
    var vMat = chans.get(2);
    var red = new Mat();
    Core.reduce(vMat, red, 0, Core.REDUCE_AVG, CvType.CV_32F);
    var w = vMat.cols();
    var col = java.lang.reflect.Array.newInstance(java.lang.Float.TYPE, w);
    red.get(0, 0, col);
    hsv.release(); red.release();
    for (var i = 0; i < chans.size(); i++) chans.get(i).release();

    for (var x = 2; x < w - 4; x++) {
        if (col[x] < 125 && col[x + 1] - col[x] > 40 && col[x + 2] > 130 && col[x + 3] > 130) {
            return (x + 2) / w;
        }
    }
    return null;
};

/**
 * 顶部张力条存在检测（100% 居中，不受超宽屏左缘裁切影响，且能免疫悬浮窗/背景树枝误判）：
 * 必须同时满足：
 * 1) 绿/黄/橙彩色填充占比 >= 3.5%（H∈[8,76]，天然排除悬浮窗青色按钮 H≈85）；
 * 2) 深色轨道/边框占比 >= 18%；
 * 3) (填充 | 暗轨) 的横向跨度 >= 75%（真实张力条贯通整个 308px 框，悬浮窗仅占一小段）。
 */
Vision.prototype.hasTensionBar = function (bgr800) {
    var roi = bgr800.submat(this.forceRect);
    var hsv = new Mat();
    Imgproc.cvtColor(roi, hsv, Imgproc.COLOR_BGR2HSV);
    roi.release();
    var h = hsv.rows(), w = hsv.cols(), total = h * w;
    var fillMask = new Mat(), darkMask = new Mat(), bodyMask = new Mat(), colSum = new Mat();
    Core.inRange(hsv, new Scalar(8, 100, 190), new Scalar(76, 255, 255), fillMask);
    Core.inRange(hsv, new Scalar(0, 0, 25), new Scalar(180, 140, 125), darkMask);
    Core.bitwise_or(fillMask, darkMask, bodyMask);
    var fillR = Core.countNonZero(fillMask) / total;
    var darkR = Core.countNonZero(darkMask) / total;
    Core.reduce(bodyMask, colSum, 0, Core.REDUCE_SUM, CvType.CV_32S);
    var buf = java.lang.reflect.Array.newInstance(java.lang.Integer.TYPE, w);
    colSum.get(0, 0, buf);
    hsv.release(); fillMask.release(); darkMask.release(); bodyMask.release(); colSum.release();

    var need = h * 255 * 0.40;
    var spanCols = 0;
    for (var x = 0; x < w; x++) {
        if (buf[x] >= need) spanCols++;
    }
    var spanRatio = spanCols / w;
    return fillR >= 0.035 && darkR >= 0.18 && spanRatio >= 0.75;
};

Vision.prototype.detectForce = function (bgr800) {
    if (this.marker === null) this.marker = this._findMarker(bgr800);
    return this._barFill(bgr800, this.forceRect);
};

Vision.prototype.detectCiyu = function (bgr800) {
    // 爆发能量条为醒目橙黄色（H∈[5,38], S>=85, V>=170），用彩色掩码抗白光闪烁更稳
    var roi = bgr800.submat(this.cyRect);
    var hsv = new Mat();
    Imgproc.cvtColor(roi, hsv, Imgproc.COLOR_BGR2HSV);
    roi.release();
    var h = hsv.rows(), w = hsv.cols();
    var y0 = Math.floor(h * 0.2), y1 = Math.max(y0 + 1, Math.floor(h * 0.85));
    var mid = hsv.submat(new Rect(0, y0, w, y1 - y0));
    var mask = new Mat();
    Core.inRange(mid, new Scalar(5, 85, 170), new Scalar(38, 255, 255), mask);
    var red = new Mat();
    Core.reduce(mask, red, 0, Core.REDUCE_SUM, CvType.CV_32S);
    var buf = java.lang.reflect.Array.newInstance(java.lang.Integer.TYPE, w);
    red.get(0, 0, buf);
    hsv.release(); mid.release(); mask.release(); red.release();

    var mh = y1 - y0;
    var need = mh * 255 * 0.4;
    var rightmost = -1;
    for (var x = w - 1; x >= 0; x--) {
        if (buf[x] >= need) { rightmost = x; break; }
    }
    return rightmost >= 0 ? (rightmost + 1) / w : 0.0;
};

/**
 * 遛鱼中双保险判定：
 * 1) 虚拟画布左上角或超宽屏左缘检测到沙漏（finish.png）；
 * 2) 或顶部居中张力条特征存在（彻底解决 2670x1200 超宽屏漏判“未检测到鱼上钩”与提前结算）。
 */
Vision.prototype.detectFinish = function (bgr800, topLeft450) {
    var roi = bgr800.submat(new Rect(0, 0, 210, 140));
    var r = matchOne(roi, this.tplFinish, 0.66);
    roi.release();
    if (r.ok && r.x < 180) return true;

    if (topLeft450) {
        var r2 = matchOne(topLeft450, this.tplFinish, 0.66);
        if (r2.ok) return true;
    }
    return this.hasTensionBar(bgr800);
};

Vision.prototype.matchKill = function (bgr800, conf) {
    var thresh = conf || 0.60;
    var roi = bgr800.submat(this.killRect);
    var gray = new Mat();
    Imgproc.cvtColor(roi, gray, Imgproc.COLOR_BGR2GRAY);
    roi.release();

    var hits = [];
    for (var k = 0; k < BUTTON_NAMES.length; k++) {
        var nm = BUTTON_NAMES[k];
        var tpl = this.tplBtns[nm];
        if (gray.rows() < tpl.rows() || gray.cols() < tpl.cols()) continue;
        var res = new Mat();
        Imgproc.matchTemplate(gray, tpl, res, Imgproc.TM_CCOEFF_NORMED);
        for (var n = 0; n < 8; n++) {
            var mm = Core.minMaxLoc(res);
            if (mm.maxVal < thresh) break;
            var mx = Math.round(mm.maxLoc.x), my = Math.round(mm.maxLoc.y);
            hits.push({ name: nm, score: mm.maxVal, x: mx, y: my });
            var x0 = Math.max(0, mx - 18), y0 = Math.max(0, my - 18);
            var x1 = Math.min(res.cols() - 1, mx + 18), y1 = Math.min(res.rows() - 1, my + 18);
            Imgproc.rectangle(res, new Point(x0, y0), new Point(x1, y1), new Scalar(-1), -1);
        }
        res.release();
    }
    gray.release();

    hits.sort(function (a, b) { return b.score - a.score; });
    var kept = [];
    for (var i = 0; i < hits.length; i++) {
        var h = hits[i], dup = false;
        for (var j = 0; j < kept.length; j++) {
            if (Math.abs(h.x - kept[j].x) < 28 && Math.abs(h.y - kept[j].y) < 28) {
                dup = true; break;
            }
        }
        if (!dup) kept.push(h);
    }
    kept.sort(function (a, b) { return a.x - b.x; });
    var out = [];
    for (var m = 0; m < kept.length; m++) out.push(kept[m].name);
    return out;
};

Vision.prototype.detectKill = function (bgr800) {
    return this.matchKill(bgr800, 0.60).length >= 3;
};

Vision.prototype.detectSwing = function (bgr800) {
    if (!this.swingRect) {
        var gray = new Mat();
        Imgproc.cvtColor(bgr800, gray, Imgproc.COLOR_BGR2GRAY);
        var m = matchOne(gray, this.tplSwing, 0.65);
        gray.release();
        if (m.ok) {
            this.swingRect = new Rect(m.x, m.y, 80, 30);
        } else {
            return null;
        }
    }
    var roi = bgr800.submat(this.swingRect);
    var hsv = new Mat(), mask = new Mat();
    Imgproc.cvtColor(roi, hsv, Imgproc.COLOR_BGR2HSV);
    Core.inRange(hsv, new Scalar(15, 70, 110), new Scalar(35, 255, 255), mask);
    var ratio = Core.countNonZero(mask) / (roi.rows() * roi.cols());
    roi.release(); hsv.release(); mask.release();
    if (ratio > 0.08) {
        return [this.swingRect.x + 40, this.swingRect.y + 15];
    }
    return null;
};

Vision.prototype.detectResult = function (bgr800) {
    var gray = new Mat();
    Imgproc.cvtColor(bgr800, gray, Imgproc.COLOR_BGR2GRAY);
    var bot = gray.submat(new Rect(0, 290, 800, 160));
    var ag = matchOne(bot, this.tplAgain, 0.70);
    bot.release();
    if (!ag.ok) { gray.release(); return { outcome: null, center: null }; }
    var cx = ag.x + Math.round(this.tplAgain.cols() / 2);
    var cy = 290 + ag.y + Math.round(this.tplAgain.rows() / 2);

    var outcome = 'ended';
    if (matchOne(gray, this.tplPrice, 0.70).ok) outcome = 'caught';
    else if (matchOne(gray, this.tplBroke, 0.70).ok) outcome = 'broke';
    else if (matchOne(gray, this.tplMissed, 0.70).ok) outcome = 'missed';
    gray.release();
    return { outcome: outcome, center: [cx, cy] };
};

Vision.prototype.baitEmpty = function (bgr800) {
    var gray = new Mat();
    Imgproc.cvtColor(bgr800, gray, Imgproc.COLOR_BGR2GRAY);
    var ok = matchOne(gray, this.tplBaitEmpty, 0.70).ok;
    gray.release();
    return ok;
};

Vision.prototype.firstBaitUseBtn = function (bgr800) {
    var gray = new Mat();
    Imgproc.cvtColor(bgr800, gray, Imgproc.COLOR_BGR2GRAY);
    var m = matchOne(gray, this.tplBaitUse, 0.70);
    gray.release();
    if (!m.ok) return null;
    return [m.x + Math.round(this.tplBaitUse.cols() / 2), m.y + Math.round(this.tplBaitUse.rows() / 2)];
};

Vision.prototype.release = function () {
    var list = [this.tplFinish, this.tplSwing, this.tplAgain,
        this.tplPrice, this.tplBroke, this.tplMissed, this.tplBaitEmpty, this.tplBaitUse];
    for (var i = 0; i < list.length; i++) { try { list[i].release(); } catch (e) {} }
    for (var k in this.tplBtns) { try { this.tplBtns[k].release(); } catch (e) {} }
};

module.exports = { Vision: Vision };
