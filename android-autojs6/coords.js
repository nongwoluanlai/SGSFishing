// -*- coding: utf-8 -*-
// 全面屏 / 16:9 居中虚拟画布坐标换算 + 自定义拖动锚点支持（兼容 16:9~22:9、2670x1200 及折叠屏/平板）

var Imgproc = org.opencv.imgproc.Imgproc;
var Mat = org.opencv.core.Mat;
var Rect = org.opencv.core.Rect;
var Size = org.opencv.core.Size;

function CoordMapper(screenW, screenH, anchors) {
    this.w = Math.max(screenW, screenH);
    this.h = Math.min(screenW, screenH);
    var ratio = this.w / this.h;
    var targetRatio = 16.0 / 9.0;
    if (ratio >= targetRatio) {
        this.vh = this.h;
        this.vw = Math.round(this.h * targetRatio);
        this.vx0 = Math.round((this.w - this.vw) / 2);
        this.vy0 = 0;
    } else {
        this.vw = this.w;
        this.vh = Math.round(this.w / targetRatio);
        this.vx0 = 0;
        this.vy0 = Math.round((this.h - this.vh) / 2);
    }
    this.extraX = this.vx0;
    this.anchors = anchors || null; // { click:[x,y], leftPad:[x,y], rightPad:[x,y], swing:[x,y] }
}

CoordMapper.prototype.centerPt = function (rx, ry) {
    return [
        Math.round(this.vx0 + rx * this.vw),
        Math.round(this.vy0 + ry * this.vh)
    ];
};

CoordMapper.prototype.rightPt = function (rx, ry) {
    var shift = Math.round(this.extraX * 0.55);
    return [
        Math.min(this.w - 10, Math.round(this.vx0 + rx * this.vw + shift)),
        Math.round(this.vy0 + ry * this.vh)
    ];
};

CoordMapper.prototype.leftPt = function (rx, ry) {
    var shift = Math.round(this.extraX * 0.55);
    return [
        Math.max(10, Math.round(this.vx0 + rx * this.vw - shift)),
        Math.round(this.vy0 + ry * this.vh)
    ];
};

/** 抛竿/收线/提竿/爆发 主按钮坐标（优先使用用户自定义锚点） */
CoordMapper.prototype.getClickBtn = function () {
    if (this.anchors && this.anchors.click) return this.anchors.click;
    return this.rightPt(0.810, 0.785);
};

/** 开始钓鱼按钮坐标（与主按钮同位置） */
CoordMapper.prototype.getFishBtn = function () {
    if (this.anchors && this.anchors.click) return this.anchors.click;
    return this.rightPt(0.810, 0.785);
};

/** 摆竿滑动中心点（优先使用用户自定义锚点） */
CoordMapper.prototype.getSwingPt = function () {
    if (this.anchors && this.anchors.swing) return this.anchors.swing;
    return this.centerPt(0.50, 0.56);
};

/** 斩杀 8 键坐标（支持从自定义左右方向盘中心自动推算 4 键） */
CoordMapper.prototype.getKillBtn = function (name) {
    var radX = Math.round(this.vw * 0.072);
    var radY = Math.round(this.vh * 0.122);
    var lc = (this.anchors && this.anchors.leftPad) ? this.anchors.leftPad : this.leftPt(0.1854, 0.736);
    var rc = (this.anchors && this.anchors.rightPad) ? this.anchors.rightPad : this.rightPt(0.809, 0.736);
    switch (name) {
        case 'up':    return [lc[0], Math.max(10, lc[1] - radY)];
        case 'down':  return [lc[0], Math.min(this.h - 10, lc[1] + radY)];
        case 'left':  return [Math.max(10, lc[0] - radX), lc[1]];
        case 'right': return [Math.min(this.w - 10, lc[0] + radX), lc[1]];
        case 'feng':  return [rc[0], Math.max(10, rc[1] - radY)];
        case 'lei':   return [rc[0], Math.min(this.h - 10, rc[1] + radY)];
        case 'huo':   return [Math.max(10, rc[0] - radX), rc[1]];
        case 'dian':  return [Math.min(this.w - 10, rc[0] + radX), rc[1]];
    }
    return null;
};

/** 获取 800x450 虚拟画布下的张力条框与爆发条框（支持自定义张力框锚点） */
CoordMapper.prototype.getForceRect800 = function () {
    if (this.anchors && this.anchors.tensionBox && this.anchors.tensionBox.length === 4) {
        var b = this.anchors.tensionBox; // 真实屏幕像素 [x, y, w, h]
        var x800 = Math.max(0, Math.min(760, Math.round((b[0] - this.vx0) * 800.0 / this.vw)));
        var y450 = Math.max(0, Math.min(420, Math.round((b[1] - this.vy0) * 450.0 / this.vh)));
        var w800 = Math.max(40, Math.min(800 - x800, Math.round(b[2] * 800.0 / this.vw)));
        var h450 = Math.max(12, Math.min(450 - y450, Math.round(b[3] * 450.0 / this.vh)));
        return new Rect(x800, y450, w800, h450);
    }
    return new Rect(248, 27, 308, 33);
};

CoordMapper.prototype.getCyRect800 = function () {
    var fr = this.getForceRect800();
    if (this.anchors && this.anchors.tensionBox) {
        var x0 = Math.max(0, fr.x - 16);
        var y0 = Math.min(435, fr.y + fr.height + 3);
        var w = Math.min(800 - x0, fr.width + 28);
        return new Rect(x0, y0, w, Math.min(14, 450 - y0));
    }
    return new Rect(232, 63, 336, 12);
};

/** 800x450 虚拟画布张力框 -> 真实屏幕像素 [x, y, w, h]（供锚点校准初始化） */
CoordMapper.prototype.getTensionBoxScreen = function () {
    if (this.anchors && this.anchors.tensionBox && this.anchors.tensionBox.length === 4) {
        return this.anchors.tensionBox;
    }
    var p0 = this.from800(248, 27);
    var p1 = this.from800(248 + 308, 27 + 33);
    return [p0[0], p0[1], Math.max(60, p1[0] - p0[0]), Math.max(24, p1[1] - p0[1])];
};

/** 自定义刺鱼量条识别框（800x450 虚拟画布 Rect 或 null 表示使用默认宽域搜索） */
CoordMapper.prototype.getGaugeRect800 = function () {
    if (this.anchors && this.anchors.gaugeBox && this.anchors.gaugeBox.length === 4) {
        var b = this.anchors.gaugeBox; // 真实屏幕像素 [x, y, w, h]
        var x800 = Math.max(0, Math.min(720, Math.round((b[0] - this.vx0) * 800.0 / this.vw) - 18));
        var y450 = Math.max(0, Math.min(360, Math.round((b[1] - this.vy0) * 450.0 / this.vh) - 10));
        var w800 = Math.max(60, Math.min(800 - x800, Math.round(b[2] * 800.0 / this.vw) + 36));
        var h450 = Math.max(120, Math.min(450 - y450, Math.round(b[3] * 450.0 / this.vh) + 20));
        return new Rect(x800, y450, w800, h450);
    }
    return null;
};

/** 刺鱼量条框 -> 真实屏幕像素 [x, y, w, h]（初始化在竖向量条默认位置周围） */
CoordMapper.prototype.getGaugeBoxScreen = function () {
    if (this.anchors && this.anchors.gaugeBox && this.anchors.gaugeBox.length === 4) {
        return this.anchors.gaugeBox;
    }
    var p0 = this.from800(226, 80);
    var p1 = this.from800(296, 368);
    return [p0[0], p0[1], Math.max(50, p1[0] - p0[0]), Math.max(120, p1[1] - p0[1])];
};

/** 自定义终结/斩杀文本图标识别框（800x450 虚拟画布 Rect） */
CoordMapper.prototype.getKillRect800 = function () {
    if (this.anchors && this.anchors.killBox && this.anchors.killBox.length === 4) {
        var b = this.anchors.killBox;
        var x800 = Math.max(0, Math.min(700, Math.round((b[0] - this.vx0) * 800.0 / this.vw)));
        var y450 = Math.max(0, Math.min(380, Math.round((b[1] - this.vy0) * 450.0 / this.vh)));
        var w800 = Math.max(100, Math.min(800 - x800, Math.round(b[2] * 800.0 / this.vw)));
        var h450 = Math.max(48, Math.min(450 - y450, Math.round(b[3] * 450.0 / this.vh)));
        return new Rect(x800, y450, w800, h450);
    }
    return new Rect(100, 38, 600, 108);
};

/** 终结/斩杀文本识别框 -> 真实屏幕像素 [x, y, w, h] */
CoordMapper.prototype.getKillBoxScreen = function () {
    if (this.anchors && this.anchors.killBox && this.anchors.killBox.length === 4) {
        return this.anchors.killBox;
    }
    var p0 = this.from800(100, 38);
    var p1 = this.from800(700, 146);
    return [p0[0], p0[1], Math.max(120, p1[0] - p0[0]), Math.max(48, p1[1] - p0[1])];
};

CoordMapper.prototype.from800 = function (x800, y450) {
    return [
        Math.round(this.vx0 + (x800 / 800.0) * this.vw),
        Math.round(this.vy0 + (y450 / 450.0) * this.vh)
    ];
};

/** 裁出居中 16:9 虚拟画布并缩放到 800x450 BGR Mat */
CoordMapper.prototype.cropVirtual800 = function (rgbaMat) {
    var mw = rgbaMat.cols();
    var mh = rgbaMat.rows();
    var x0 = Math.max(0, Math.min(mw - 1, this.vx0));
    var y0 = Math.max(0, Math.min(mh - 1, this.vy0));
    var cw = Math.min(this.vw, mw - x0);
    var ch = Math.min(this.vh, mh - y0);
    var sub = rgbaMat.submat(new Rect(x0, y0, cw, ch));
    var resized = new Mat();
    Imgproc.resize(sub, resized, new Size(800, 450), 0, 0, Imgproc.INTER_LINEAR);
    sub.release();
    var bgr = new Mat();
    Imgproc.cvtColor(resized, bgr, Imgproc.COLOR_RGBA2BGR);
    resized.release();
    return bgr;
};

/** 裁出屏幕左上角区域并按高度等比缩放到 h=450（兼容 2670x1200 等超宽屏左缘沙漏不被裁掉） */
CoordMapper.prototype.cropTopLeft450 = function (rgbaMat) {
    var mw = rgbaMat.cols();
    var mh = rgbaMat.rows();
    var cropW = Math.min(mw, Math.round(mh * 0.65));
    var cropH = Math.min(mh, Math.round(mh * 0.34));
    var sub = rgbaMat.submat(new Rect(0, 0, cropW, cropH));
    var scale = 450.0 / mh;
    var outW = Math.max(50, Math.round(cropW * scale));
    var outH = Math.max(50, Math.round(cropH * scale));
    var resized = new Mat();
    Imgproc.resize(sub, resized, new Size(outW, outH), 0, 0, Imgproc.INTER_LINEAR);
    sub.release();
    var bgr = new Mat();
    Imgproc.cvtColor(resized, bgr, Imgproc.COLOR_RGBA2BGR);
    resized.release();
    return bgr;
};

module.exports = { CoordMapper: CoordMapper };
