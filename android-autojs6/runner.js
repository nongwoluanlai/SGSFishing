// -*- coding: utf-8 -*-
// 手机端完整钓鱼主循环（双保险遛鱼识别 + 防爆线/低张力提速 + 爆发必触 + 8 模板斩杀 + 自定义锚点）

var CoordMapper = require('./coords.js').CoordMapper;
var hookMod = require('./hook.js');
var tensionMod = require('./tension.js');
var Vision = require('./vision.js').Vision;

function nowSec() { return java.lang.System.nanoTime() / 1e9; }

function FishingRunner(opts) {
    this.opts = opts || {};
    this.onState = opts.onState || function () {};
    this.onLog = opts.onLog || function (m) { console.log(m); };
    this.running = false;
    this.stats = { casts: 0, caught: 0, broke: 0, missed: 0, tension: 0, phase: '待机' };
    this.tuner = new tensionMod.AdaptiveCeiling(opts.ceiling || 0.86, opts.savedCeiling);
    this.ctl = new tensionMod.TensionController(this.tuner.ceiling);
    if (opts.savedModel) this.ctl.loadModel(opts.savedModel);
    this.hookLatency = Math.max(0.01, Math.min(0.35, 0.085 + (Number(opts.hookOffsetMs) || 0) / 1000.0));
}

FishingRunner.prototype.stop = function () {
    this.running = false;
};

FishingRunner.prototype._emit = function (phase, tension) {
    if (phase !== undefined) this.stats.phase = phase;
    if (tension !== undefined) this.stats.tension = tension;
    try { this.onState(this.stats); } catch (e) {}
};

FishingRunner.prototype._tap = function (pt) {
    var jx = Math.floor(Math.random() * 5) - 2;
    var jy = Math.floor(Math.random() * 5) - 2;
    press(pt[0] + jx, pt[1] + jy, 18);
};

FishingRunner.prototype._swipeUp = function (pt, dist) {
    swipe(pt[0], pt[1], pt[0] + (Math.floor(Math.random() * 9) - 4), Math.max(20, pt[1] - dist), 140);
};

/** 采集一帧：返回 { bgr: 800x450 Mat, tl: 超宽屏左缘 Mat|null }，调用方负责 release() */
FishingRunner.prototype._grabFrame = function (mapper, needTopLeft) {
    var img = images.captureScreen();
    if (!img) return null;
    var mat = img.getMat();
    var bgr = mapper.cropVirtual800(mat);
    var tl = (needTopLeft && mapper.extraX > 20) ? mapper.cropTopLeft450(mat) : null;
    return { bgr: bgr, tl: tl };
};

FishingRunner.prototype._releaseFrame = function (f) {
    if (!f) return;
    try { if (f.bgr) f.bgr.release(); } catch (e) {}
    try { if (f.tl) f.tl.release(); } catch (e) {}
};

FishingRunner.prototype.run = function (maxCasts) {
    runtime.images.initOpenCvIfNeeded();
    if (!images.requestScreenCapture({ orientation: 'landscape', async: false })) {
        this.onLog('获取截屏权限失败');
        return 'no_perm';
    }
    sleep(300);

    var first = images.captureScreen();
    if (!first) { this.onLog('无法获取画面'); return 'no_frame'; }
    var anchors = null;
    if (this.opts.getAnchors) {
        anchors = this.opts.getAnchors(Math.max(first.getWidth(), first.getHeight()), Math.min(first.getWidth(), first.getHeight()));
    }
    var mapper = new CoordMapper(first.getWidth(), first.getHeight(), anchors);
    var assetsDir = files.cwd() + '/assets';
    if (!files.exists(assetsDir)) assetsDir = files.cwd() + '/SGSFishing/assets';
    var vis = new Vision(assetsDir, mapper.getForceRect800(), mapper.getCyRect800(), mapper.getKillRect800());
    this._gaugeRect800 = mapper.getGaugeRect800();

    var fishBtn = mapper.getFishBtn();
    var clickBtn = mapper.getClickBtn();
    var dragDist = Math.round(mapper.vh * 0.28);

    this.running = true;
    this.onLog('启动成功：屏幕 ' + mapper.w + 'x' + mapper.h + (anchors ? '（已启用自定义锚点）' : '（自动适配）'));

    var noFish = 0;
    try {
        while (this.running) {
            if (maxCasts && this.stats.casts >= maxCasts) return 'max_casts';
            this.stats.casts += 1;
            this.ctl.reset(this.tuner.ceiling);
            vis.marker = null;
            this._emit('第 ' + this.stats.casts + ' 竿·准备', 0);
            this.onLog('—— 第 ' + this.stats.casts + ' 竿（上限 ' + this.tuner.ceiling.toFixed(2) + '）——');

            // 1. 开始钓鱼 / 再钓一次（如果已在遛鱼中直接跳去遛鱼，防卡死）
            var f0 = this._grabFrame(mapper, true);
            var alreadyFight = false;
            if (f0) {
                alreadyFight = vis.detectFinish(f0.bgr, f0.tl);
                if (!alreadyFight) {
                    var res0 = vis.detectResult(f0.bgr);
                    if (res0.center) {
                        this._tap(mapper.from800(res0.center[0], res0.center[1]));
                    } else {
                        this._tap(fishBtn);
                    }
                }
                this._releaseFrame(f0);
            } else {
                this._tap(fishBtn);
            }

            if (!alreadyFight) {
                sleep(1800);
                if (!this.running) break;

                // 2. 抛竿 + 2 帧定时提竿
                var how = this._castAndHook(mapper, vis, fishBtn, clickBtn, dragDist);
                if (how === 'no_bait' && this.opts.autoSwitchBait !== false) {
                    var fb = this._grabFrame(mapper, false);
                    if (fb) {
                        var ub = vis.firstBaitUseBtn(fb.bgr);
                        this._releaseFrame(fb);
                        if (ub) {
                            this._tap(mapper.from800(ub[0], ub[1]));
                            this.onLog('鱼饵用完，自动切换第一种鱼饵');
                            sleep(1500);
                            how = this._castAndHook(mapper, vis, fishBtn, clickBtn, dragDist);
                        }
                    }
                }
                if (how === 'no_bait') { this.onLog('鱼饵不足，已停止'); return 'no_bait'; }
                if (how === 'stopped' || !this.running) return 'stopped';
                this.onLog('提竿：' + how);

                // 3. 等待进入遛鱼（双保险识别：沙漏 OR 顶部张力条）
                var started = this._waitFightStart(mapper, vis);
                if (!started) {
                    var fPeek = this._grabFrame(mapper, false);
                    var pOut = fPeek ? vis.detectResult(fPeek.bgr).outcome : null;
                    this._releaseFrame(fPeek);
                    if (pOut === 'missed') {
                        this.stats.missed += 1;
                        noFish = 0;
                        this.onLog('提竿时机不对，脱钩了');
                        sleep(1800);
                        continue;
                    }
                    noFish += 1;
                    this.onLog('未检测到鱼上钩（连续 ' + noFish + ' 次）');
                    if (noFish > 1) return 'no_fish';
                    sleep(1800);
                    continue;
                }
            }

            // 4. 遛鱼
            var dur = this._fight(mapper, vis, clickBtn, dragDist);
            if (!this.running) return 'stopped';

            // 5. 斩杀
            this._killSequence(mapper, vis);

            // 6. 结算
            var outcome = this._waitResult(mapper, vis);
            if (outcome === 'caught') {
                this.stats.caught += 1;
                noFish = 0;
                var adj = this.tuner.onResult(true, this.ctl.max_force, this.ctl.overshoots);
                this.onLog('上鱼！峰值 ' + this.ctl.max_force.toFixed(2) + '，点击 ' + this.ctl.n_clicks + ' 次，用时 ' + dur.toFixed(1) + 's（' + adj.reason + '）');
            } else if (outcome === 'broke') {
                this.stats.broke += 1;
                var adjB = this.tuner.onResult(false, this.ctl.max_force, this.ctl.overshoots);
                this.onLog('断线（峰值 ' + this.ctl.max_force.toFixed(2) + '，' + adjB.reason + '）');
            } else {
                this.onLog('本竿结束：' + outcome);
            }
            if (this.opts.onSaveAdaptive) {
                var m = this.ctl.model();
                m.ceiling = this.tuner.ceiling;
                this.opts.onSaveAdaptive(m);
            }
            this._emit('等待下一竿', 0);
            sleep(1800);
        }
    } finally {
        vis.release();
    }
    return 'stopped';
};

FishingRunner.prototype._castAndHook = function (mapper, vis, fishBtn, clickBtn, dragDist) {
    this._emit('抛竿', 0);
    this._swipeUp(fishBtn, dragDist);
    var tCast = nowSec();
    this._emit('等待咬钩', 0);

    var tracker = new hookMod.HookTracker(this.hookLatency);
    var lastBait = 0;
    var timeout = Math.max(Number(this.opts.delayS) || 6, 12);

    while (this.running) {
        if (tracker.fireAt !== null) {
            var rem = tracker.fireAt - nowSec();
            if (rem <= 0.115) {
                if (rem > 0.004) sleep(Math.round((rem - 0.002) * 1000));
                while (this.running && nowSec() < tracker.fireAt) sleep(2);
                if (!this.running) return 'stopped';
                this._emit('提竿', 0);
                this._tap(clickBtn);
                return '指针命中红心（定时完美刺鱼）';
            }
        }

        var tFrame = nowSec();
        var fr = this._grabFrame(mapper, true);
        if (!fr) { sleep(10); continue; }
        // 优先检测提竿量条：量条存在时绝不误判为“已进入遛鱼”
        var g = hookMod.readGauge(fr.bgr, this._gaugeRect800);
        if (!g.zones.length) {
            var isFight = vis.detectFinish(fr.bgr, fr.tl);
            if (isFight) { this._releaseFrame(fr); return '已进入遛鱼'; }
        }
        var now = nowSec();
        if (now - lastBait > 0.5 && !g.zones.length) {
            lastBait = now;
            if (vis.baitEmpty(fr.bgr)) { this._releaseFrame(fr); return 'no_bait'; }
        }
        this._releaseFrame(fr);

        var dec = tracker.feed(0.5 * (tFrame + now), g.pointer, g.zones, 450);
        if (dec) {
            this._emit('提竿', 0);
            this._tap(clickBtn);
            var map = {
                perfect: '指针命中红心（完美刺鱼）', top: '指针进入绿区（上）',
                bottom: '指针进入绿区（下）', gauge_timer: '已识别量条，按时序提竿',
                gone: '错过窗口，补点', late: '接近超时，补点'
            };
            return map[dec] || dec;
        }
        if (now - tCast > timeout) {
            this._tap(clickBtn);
            return '没识别到量条，按备用延时提竿';
        }
    }
    return 'stopped';
};

FishingRunner.prototype._waitFightStart = function (mapper, vis) {
    var start = nowSec();
    while (this.running && nowSec() - start < 5.5) {
        var fr = this._grabFrame(mapper, true);
        if (!fr) { sleep(30); continue; }
        var ok = vis.detectFinish(fr.bgr, fr.tl);
        var res = ok ? null : vis.detectResult(fr.bgr).outcome;
        this._releaseFrame(fr);
        if (ok) return true;
        if (res) return false;
        sleep(30);
    }
    return false;
};

FishingRunner.prototype._fight = function (mapper, vis, clickBtn, dragDist) {
    this._emit('遛鱼', 0);
    this.ctl.reset(this.tuner.ceiling);
    var start = nowSec(), lastSwing = start, lastBurst = -1e9, endedSince = null;
    var self = this;

    // 异步采集识别线程：与高频点击解耦，彻底消除 90ms 截屏对收线连点频率的阻塞（点击频率可提升 2~3 倍）
    var st = { active: true, seq: 0, ts: start, fishing: true, force: 0, cy: 0, swingPt: null, inKill: false, earlyRes: null };
    var capThread = threads.start(function () {
        var count = 0;
        while (self.running && st.active) {
            try {
                var fr = self._grabFrame(mapper, true);
                if (!fr) { sleep(15); continue; }
                count += 1;
                var fishing = vis.detectFinish(fr.bgr, fr.tl);
                var force = fishing ? vis.detectForce(fr.bgr) : 0;
                var cy = fishing ? vis.detectCiyu(fr.bgr) : 0;
                var swingPt = (fishing && count % 2 === 0) ? vis.detectSwing(fr.bgr) : null;
                var inKill = (!fishing) ? vis.detectKill(fr.bgr) : false;
                var earlyRes = (!fishing && !inKill) ? vis.detectResult(fr.bgr).outcome : null;
                self._releaseFrame(fr);

                st.fishing = fishing;
                st.force = force;
                st.cy = cy;
                st.swingPt = swingPt;
                st.inKill = inKill;
                st.earlyRes = earlyRes;
                st.ts = nowSec();
                st.seq += 1;
            } catch (e) {
                sleep(20);
            }
        }
    });

    var lastSeq = 0;
    try {
        while (this.running && nowSec() - start < 120) {
            var t = nowSec();
            if (st.seq !== lastSeq) {
                lastSeq = st.seq;
                if (st.fishing || st.swingPt) {
                    endedSince = null;
                    this.ctl.onFrame(st.ts, st.force);
                    this._emit('遛鱼', st.force);
                } else {
                    if (st.inKill || st.earlyRes) return t - start;
                    if (endedSince === null) endedSince = t;
                    if (t - endedSince > 1.2) return t - start;
                }
            }

            if (st.fishing || st.swingPt) {
                // 爆发（终结）：与张力竖针彻底解耦！只要下方橙色爆发能量条满 (>=0.97) 立即上滑触发爆发
                if (st.cy >= 0.97 && t - lastBurst > 1.5) {
                    lastBurst = t;
                    this._swipeUp(clickBtn, Math.round(mapper.vh * 0.30));
                    this.onLog('爆发/终结！（能量 ' + Math.round(st.cy * 100) + '%，张力 ' + st.force.toFixed(2) + '）');
                    sleep(140);
                    continue;
                }

                if (st.swingPt && t - lastSwing > 1.6) {
                    lastSwing = t;
                    var sp = mapper.from800(st.swingPt[0], st.swingPt[1]);
                    swipe(sp[0], sp[1], Math.max(20, sp[0] - dragDist), sp[1], 95);
                    swipe(sp[0], sp[1], Math.min(mapper.w - 20, sp[0] + dragDist), sp[1], 95);
                    this.onLog('左右摆竿！');
                    continue;
                }

                if (this.ctl.allow(t)) {
                    this._tap(clickBtn);
                    this.ctl.onClick(nowSec());
                    continue;
                }
            }
            sleep(8);
        }
    } finally {
        st.active = false;
        try { capThread.join(400); } catch (e) {}
    }
    return nowSec() - start;
};

FishingRunner.prototype._killSequence = function (mapper, vis) {
    var start = nowSec();
    while (this.running && nowSec() - start < 3.5) {
        var fr = this._grabFrame(mapper, false);
        if (!fr) { sleep(40); continue; }
        var seq = vis.matchKill(fr.bgr, 0.58);
        if (seq.length >= 3) {
            this._emit('斩杀', 0);
            this._releaseFrame(fr);
            sleep(150);
            var fr2 = this._grabFrame(mapper, false);
            if (fr2) {
                var seq2 = vis.matchKill(fr2.bgr, 0.56);
                if (seq2.length >= seq.length) seq = seq2;
                if (this.opts.onKillFrame) {
                    try { this.opts.onKillFrame(fr2.bgr, seq); } catch (e) {}
                }
                this._releaseFrame(fr2);
            }
            this.onLog('斩杀序列(' + seq.length + ')：' + seq.join(' '));
            for (var i = 0; i < seq.length && this.running; i++) {
                var pt = mapper.getKillBtn(seq[i]);
                if (pt) {
                    this._tap(pt);
                    sleep(150);
                }
            }
            return;
        }
        var res = vis.detectResult(fr.bgr);
        this._releaseFrame(fr);
        if (res.outcome) return;
        sleep(60);
    }
};

FishingRunner.prototype._waitResult = function (mapper, vis) {
    this._emit('结算', 0);
    var start = nowSec();
    while (this.running && nowSec() - start < 10.0) {
        var fr = this._grabFrame(mapper, false);
        if (!fr) { sleep(120); continue; }
        var r = vis.detectResult(fr.bgr);
        this._releaseFrame(fr);
        if (r.outcome) return r.outcome;
        sleep(150);
    }
    return null;
};

module.exports = { FishingRunner: FishingRunner };
