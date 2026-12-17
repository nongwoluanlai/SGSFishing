// -*- coding: utf-8 -*-
// 三国杀钓鱼助手-乱来版 (AutoJS6 手机端 V1.1.8)
// 悬浮控制条：一键开始/停止、实时张力与上鱼统计、可视化自定义拖动锚点校准、参数设置。

auto.waitFor();

var CoordMapper = require('./coords.js').CoordMapper;
var FishingRunner = require('./runner.js').FishingRunner;
var store = storages.create('sgs_fishing_nwll');

var _initCeiling = Number(store.get('ceiling', 0.90));
if (isNaN(_initCeiling)) _initCeiling = 0.90;
_initCeiling = Math.max(0.80, Math.min(0.99, Math.round(_initCeiling * 100) / 100));

var cfg = {
    ceiling: _initCeiling,
    hookOffsetMs: store.get('hookOffsetMs', 0),
    autoSwitchBait: store.get('autoSwitchBait', true),
    showAnchors: store.get('showAnchors', true),
    adaptive: store.get('adaptive', null)
};

function saveCfg() {
    store.put('ceiling', cfg.ceiling);
    store.put('hookOffsetMs', cfg.hookOffsetMs);
    store.put('autoSwitchBait', cfg.autoSwitchBait);
    store.put('showAnchors', cfg.showAnchors);
    if (cfg.adaptive) store.put('adaptive', cfg.adaptive);
}

function anchorKey(w, h) {
    return 'anchors_' + Math.max(w, h) + 'x' + Math.min(w, h);
}

function loadAnchors(w, h) {
    return store.get(anchorKey(w, h), null);
}

function saveAnchors(w, h, data) {
    if (data) store.put(anchorKey(w, h), data);
    else store.remove(anchorKey(w, h));
}

var runner = null;
var workThread = null;
var calibWins = [];
var persistWins = [];

var win = floaty.window(
    <vertical bg="#DD0F172A" padding="6 5" w="wrap_content" h="wrap_content">
        <horizontal gravity="center_vertical" padding="0 0 0 4">
            <text id="drag" text="≡ 乱来版" textColor="#2DD4BF" textSize="11sp" textStyle="bold" padding="2 1" singleLine="true" />
            <text id="status" text="待机" textColor="#E2E8F0" textSize="11sp" padding="6 1" singleLine="true" />
            <text id="stat" text="0.00 | 0/0" textColor="#94A3B8" textSize="10sp" padding="4 1" singleLine="true" />
        </horizontal>
        <horizontal gravity="center_vertical">
            <text id="btnToggle" text="开始" textSize="11sp" textStyle="bold" textColor="#0F172A" bg="#2DD4BF" gravity="center" padding="10 4" margin="0 0 4 0" singleLine="true" />
            <text id="btnAnchor" text="锚点" textSize="11sp" textColor="#E2E8F0" bg="#1E3A5F" gravity="center" padding="10 4" margin="0 0 4 0" singleLine="true" />
            <text id="btnCfg" text="设置" textSize="11sp" textColor="#E2E8F0" bg="#334155" gravity="center" padding="10 4" margin="0 0 4 0" singleLine="true" />
            <text id="btnExit" text="退出" textSize="11sp" textColor="#FCA5A5" bg="#334155" gravity="center" padding="10 4" singleLine="true" />
        </horizontal>
    </vertical>
);

win.setSize(-2, -2);
// 默认放在横屏左上角（「阿超钓鱼」标题下方，不遮挡沙漏、张力条与按钮）
var _initW = Math.max(device.width, device.height);
var _initH = Math.min(device.width, device.height);
win.setPosition(Math.round(_initW * 0.04), Math.round(_initH * 0.16));
win.exitOnClose();

function makeDraggable(fw, handleView) {
    var dx = 0, dy = 0, wx = 0, wy = 0;
    handleView.setOnTouchListener(function (view, event) {
        switch (event.getAction()) {
            case event.ACTION_DOWN:
                dx = event.getRawX(); dy = event.getRawY();
                wx = fw.getX(); wy = fw.getY();
                return true;
            case event.ACTION_MOVE:
                fw.setPosition(Math.round(wx + (event.getRawX() - dx)), Math.round(wy + (event.getRawY() - dy)));
                return true;
        }
        return true;
    });
}
makeDraggable(win, win.drag);

// ---------- 可视化自定义拖动锚点校准 ----------
function closeCalib() {
    ui.run(function () {
        for (var i = 0; i < calibWins.length; i++) {
            try { calibWins[i].close(); } catch (e) {}
        }
        calibWins = [];
    });
}

function hidePersistentAnchors() {
    ui.run(function () {
        for (var i = 0; i < persistWins.length; i++) {
            try { persistWins[i].close(); } catch (e) {}
        }
        persistWins = [];
    });
}

/** 构造识别框 Drawable（fillColor=0x00000000 为纯镂空，带透明度为半透明填充态） */
function makeBoxBg(fillColorInt, strokeHex, strokePx, radiusPx) {
    var gd = new android.graphics.drawable.GradientDrawable();
    gd.setColor(fillColorInt);
    gd.setStroke(strokePx || 3, colors.parseColor(strokeHex));
    if (radiusPx) gd.setCornerRadius(radiusPx);
    return gd;
}

/** 持久展示已手动保存的锚点与识别框（纯穿透不可拖动，运行中不影响点击与识别） */
function showPersistentAnchors() {
    hidePersistentAnchors();
    if (!cfg.showAnchors) return;
    var sw = Math.max(device.width, device.height);
    var sh = Math.min(device.width, device.height);
    var saved = loadAnchors(sw, sh);
    if (!saved) return;
    var density = context.getResources().getDisplayMetrics().density || 3.0;
    var strokePx = Math.max(2, Math.round(1.5 * density));
    var mapper = new CoordMapper(sw, sh, saved);

    ui.run(function () {
        // 1. 展示 3 个识别框的镂空描边（与校准态同为 rawWindow + 精确像素 setSize，1:1 完全重合）
        var boxes = [
            { rect: mapper.getKillBoxScreen(),    color: '#A78BFA' },
            { rect: mapper.getGaugeBoxScreen(),   color: '#F97316' },
            { rect: mapper.getTensionBoxScreen(), color: '#2DD4BF' }
        ];
        for (var i = 0; i < boxes.length; i++) {
            var b = boxes[i].rect;
            if (!b || b.length !== 4) continue;
            var fw = floaty.rawWindow(<frame id="box" w="*" h="*" />);
            fw.setSize(b[2], b[3]);
            fw.setTouchable(false);
            fw.box.setBackground(makeBoxBg(0x00000000, boxes[i].color, strokePx, 4));
            setScreenPos(fw, fw.box, b[0], b[1]);
            persistWins.push(fw);
        }

        // 2. 展示已保存的 3 个点击锚点（小巧镂空准星 + 标签，点击穿透不可拖动）
        var pts = [
            { key: 'click',    label: '抛竿/收线', color: '#2DD4BF' },
            { key: 'leftPad',  label: '箭头',      color: '#FBBF24' },
            { key: 'rightPad', label: '风火',      color: '#A78BFA' }
        ];
        var pw = Math.round(52 * density), ph = Math.round(32 * density);
        for (var j = 0; j < pts.length; j++) {
            var pt = saved[pts[j].key];
            if (!pt || pt.length !== 2) continue;
            var pwWin = floaty.rawWindow(
                <vertical id="pin" gravity="center" w="52dp" h="32dp">
                    <text text="⊕" textColor={pts[j].color} textSize="14sp" textStyle="bold" gravity="center" />
                    <text text={pts[j].label} textColor={pts[j].color} textSize="8sp" gravity="center" />
                </vertical>
            );
            pwWin.setTouchable(false);
            setScreenPos(pwWin, pwWin.pin, Math.max(0, pt[0] - Math.round(pw / 2)), Math.max(0, pt[1] - Math.round(ph / 2)));
            persistWins.push(pwWin);
        }
    });
}

/** 读取悬浮窗根视图在真实物理屏幕上的坐标（自动消除横屏挖孔/状态栏偏移） */
function getScreenRect(fw, view, fallbackW, fallbackH) {
    var loc = java.lang.reflect.Array.newInstance(java.lang.Integer.TYPE, 2);
    view.getLocationOnScreen(loc);
    var w = view.getWidth() || fw.getWidth() || fallbackW;
    var h = view.getHeight() || fw.getHeight() || fallbackH;
    return [loc[0], loc[1], w, h];
}

/** 将悬浮窗放置到指定的真实物理屏幕坐标 (sx, sy)，自动补偿挖孔/状态栏偏移 */
function setScreenPos(fw, view, sx, sy) {
    fw.setPosition(sx, sy);
    view.post(function () {
        try {
            var loc = java.lang.reflect.Array.newInstance(java.lang.Integer.TYPE, 2);
            view.getLocationOnScreen(loc);
            var dx = loc[0] - sx;
            var dy = loc[1] - sy;
            if (Math.abs(dx) > 2 || Math.abs(dy) > 2) {
                fw.setPosition(Math.round(fw.getX() - dx), Math.round(fw.getY() - dy));
            }
        } catch (e) {}
    });
}

function openAnchorCalib() {
    if (calibWins.length > 0) { closeCalib(); showPersistentAnchors(); return; }
    if (workThread && workThread.isAlive()) {
        toast('运行中不可拖动锚点，请先停止钓鱼');
        return;
    }
    hidePersistentAnchors();
    var sw = Math.max(device.width, device.height);
    var sh = Math.min(device.width, device.height);
    var saved = loadAnchors(sw, sh);
    var mapper = new CoordMapper(sw, sh, saved);
    var density = context.getResources().getDisplayMetrics().density || 3.0;

    var pinW = Math.round(76 * density);
    var pinH = Math.round(44 * density);

    var defs = [
        { key: 'click',    label: '抛竿/收线', color: '#2DD4BF', pt: mapper.getClickBtn() },
        { key: 'leftPad',  label: '箭头中心',  color: '#FBBF24', pt: (saved && saved.leftPad) ? saved.leftPad : mapper.leftPt(0.1854, 0.736) },
        { key: 'rightPad', label: '风火中心',  color: '#A78BFA', pt: (saved && saved.rightPad) ? saved.rightPad : mapper.rightPt(0.809, 0.736) }
    ];

    var tBox = mapper.getTensionBoxScreen(); // [x, y, w, h]
    var gBox = mapper.getGaugeBoxScreen();   // [x, y, w, h]
    var kBox = mapper.getKillBoxScreen();    // [x, y, w, h]
    var handles = {};
    var boxWin = null, gaugeWin = null, killWin = null;
    var boxInit = null, gaugeInit = null, killInit = null;

    var strokePx = Math.max(2, Math.round(1.5 * density));

    ui.run(function () {
        // 1. 可拖动终结/斩杀文本识别框（rawWindow + 精确像素 setSize，与镂空态 1:1 像素级重合）
        killWin = floaty.rawWindow(
            <frame id="box" w="*" h="*">
                <text text="终结文字识别框（有偏移再拖）" textColor="#EDE9FE" textSize="10sp" textStyle="bold" gravity="bottom|center_horizontal" padding="0 0 0 4" w="*" h="*" />
            </frame>
        );
        killWin.setSize(kBox[2], kBox[3]);
        killWin.box.setBackground(makeBoxBg(0x38A78BFA, '#A78BFA', strokePx, 4));
        setScreenPos(killWin, killWin.box, kBox[0], kBox[1]);
        killWin.box.postDelayed(function () {
            try { killInit = getScreenRect(killWin, killWin.box, kBox[2], kBox[3]); } catch (e) {}
        }, 140);
        makeDraggable(killWin, killWin.box);
        calibWins.push(killWin);

        // 2. 可拖动刺鱼量条识别框（左侧竖向）
        gaugeWin = floaty.rawWindow(
            <frame id="box" w="*" h="*">
                <text text={'刺鱼\n量条框'} textColor="#FFF7ED" textSize="10sp" textStyle="bold" gravity="center" w="*" h="*" />
            </frame>
        );
        gaugeWin.setSize(gBox[2], gBox[3]);
        gaugeWin.box.setBackground(makeBoxBg(0x44F97316, '#F97316', strokePx, 4));
        setScreenPos(gaugeWin, gaugeWin.box, gBox[0], gBox[1]);
        gaugeWin.box.postDelayed(function () {
            try { gaugeInit = getScreenRect(gaugeWin, gaugeWin.box, gBox[2], gBox[3]); } catch (e) {}
        }, 140);
        makeDraggable(gaugeWin, gaugeWin.box);
        calibWins.push(gaugeWin);

        // 3. 可拖动张力条框（顶层，位于终结框上方）
        boxWin = floaty.rawWindow(
            <frame id="box" w="*" h="*">
                <text text="张力条框（有偏移再拖）" textColor="#FFFFFF" textSize="10sp" textStyle="bold" gravity="center" w="*" h="*" />
            </frame>
        );
        boxWin.setSize(tBox[2], tBox[3]);
        boxWin.box.setBackground(makeBoxBg(0x552DD4BF, '#2DD4BF', strokePx, 4));
        setScreenPos(boxWin, boxWin.box, tBox[0], tBox[1]);
        boxWin.box.postDelayed(function () {
            try { boxInit = getScreenRect(boxWin, boxWin.box, tBox[2], tBox[3]); } catch (e) {}
        }, 140);
        makeDraggable(boxWin, boxWin.box);
        calibWins.push(boxWin);

        // 4. 3 个核心可拖动十字锚点（严格按真实屏幕坐标初始化，零挖孔偏移）
        for (var i = 0; i < defs.length; i++) {
            (function (d) {
                var w = floaty.window(
                    <vertical id="pin" bg="#BB0F172A" gravity="center" w="76dp" h="44dp">
                        <text text="⊕" textColor={d.color} textSize="16sp" textStyle="bold" gravity="center" />
                        <text text={d.label} textColor={d.color} textSize="9sp" gravity="center" />
                    </vertical>
                );
                setScreenPos(w, w.pin, Math.max(0, d.pt[0] - Math.round(pinW / 2)), Math.max(0, d.pt[1] - Math.round(pinH / 2)));
                makeDraggable(w, w.pin);
                handles[d.key] = { fw: w, view: w.pin };
                calibWins.push(w);
            })(defs[i]);
        }

        // 5. 底部居中双行确认栏
        var bar = floaty.window(
            <vertical bg="#EE0F172A" padding="8 6" gravity="center_horizontal" w="wrap_content" h="wrap_content">
                <text text="拖动⊕与识别框微调后点保存" textColor="#CBD5E1" textSize="10sp" padding="0 0 0 5" singleLine="true" />
                <horizontal gravity="center">
                    <text id="bSave" text="保存" textSize="11sp" textStyle="bold" textColor="#0F172A" bg="#2DD4BF" gravity="center" padding="12 4" margin="0 0 5 0" singleLine="true" />
                    <text id="bReset" text="恢复自动" textSize="11sp" textColor="#FDE68A" bg="#334155" gravity="center" padding="10 4" margin="0 0 5 0" singleLine="true" />
                    <text id="bCancel" text="取消" textSize="11sp" textColor="#CBD5E1" bg="#334155" gravity="center" padding="12 4" singleLine="true" />
                </horizontal>
            </vertical>
        );
        bar.setSize(-2, -2);
        setScreenPos(bar, bar.bSave.getParent().getParent(), Math.round(sw * 0.36), Math.round(sh * 0.78));
        calibWins.push(bar);

        function wasMoved(cur, init) {
            return init && (Math.abs(cur[0] - init[0]) > 12 || Math.abs(cur[1] - init[1]) > 12);
        }

        bar.bSave.click(function () {
            var out = {};
            for (var k in handles) {
                var r = getScreenRect(handles[k].fw, handles[k].view, pinW, pinH);
                out[k] = [r[0] + Math.round(r[2] / 2), r[1] + Math.round(r[3] / 2)];
            }
            if (boxWin) {
                var br = getScreenRect(boxWin, boxWin.box, tBox[2], tBox[3]);
                if (wasMoved(br, boxInit) || (saved && saved.tensionBox)) out.tensionBox = br;
            }
            if (gaugeWin) {
                var gr = getScreenRect(gaugeWin, gaugeWin.box, gBox[2], gBox[3]);
                if (wasMoved(gr, gaugeInit) || (saved && saved.gaugeBox)) out.gaugeBox = gr;
            }
            if (killWin) {
                var kr = getScreenRect(killWin, killWin.box, kBox[2], kBox[3]);
                if (wasMoved(kr, killInit) || (saved && saved.killBox)) out.killBox = kr;
            }
            saveAnchors(sw, sh, out);
            closeCalib();
            showPersistentAnchors();
            toast('已保存 ' + sw + 'x' + sh + ' 自定义锚点（已开启持久显示）');
        });
        bar.bReset.click(function () {
            saveAnchors(sw, sh, null);
            closeCalib();
            hidePersistentAnchors();
            toast('已恢复自动适配坐标');
        });
        bar.bCancel.click(function () {
            closeCalib();
            showPersistentAnchors();
        });
    });
}

function setRunningUI(on) {
    ui.run(function () {
        win.btnToggle.setText(on ? '停止' : '开始');
        win.btnToggle.setBackgroundColor(colors.parseColor(on ? '#F87171' : '#2DD4BF'));
    });
}

function startFishing() {
    if (workThread && workThread.isAlive()) return;
    closeCalib();
    // 运行期间临时隐藏持久锚点层（Android 12+ 同应用悬浮窗会拦截无障碍 press 点击），结束时自动恢复展示
    hidePersistentAnchors();
    setRunningUI(true);
    workThread = threads.start(function () {
        try {
            runner = new FishingRunner({
                ceiling: cfg.ceiling,
                savedCeiling: cfg.ceiling,
                savedModel: cfg.adaptive,
                hookOffsetMs: cfg.hookOffsetMs,
                autoSwitchBait: cfg.autoSwitchBait,
                getAnchors: loadAnchors,
                onState: function (st) {
                    ui.run(function () {
                        win.status.setText(st.phase || '运行中');
                        win.stat.setText((st.tension || 0).toFixed(2) + ' | ' + st.caught + '/' + st.casts);
                    });
                },
                onLog: function (msg) {
                    console.log('[SGS] ' + msg);
                },
                onSaveAdaptive: function (m) {
                    cfg.adaptive = m;
                    saveCfg();
                }
            });
            var reason = runner.run();
            toast('钓鱼结束：' + reason);
        } catch (e) {
            console.error(e);
            toast('出错：' + e);
        } finally {
            runner = null;
            setRunningUI(false);
            ui.run(function () { win.status.setText('待机'); });
            showPersistentAnchors();
        }
    });
}

function stopFishing() {
    if (runner) runner.stop();
    if (workThread && workThread.isAlive()) {
        threads.start(function () {
            sleep(300);
            if (workThread && workThread.isAlive()) workThread.interrupt();
        });
    }
    setRunningUI(false);
}

win.btnToggle.click(function () {
    if (workThread && workThread.isAlive()) stopFishing();
    else startFishing();
});

win.btnAnchor.click(function () {
    openAnchorCalib();
});

win.btnCfg.click(function () {
    threads.start(function () {
        var sw = Math.max(device.width, device.height);
        var sh = Math.min(device.width, device.height);
        var hasAnc = !!loadAnchors(sw, sh);
        var idx = dialogs.select('乱来版设置 (V1.1.8)', [
            '目标张力：' + cfg.ceiling.toFixed(2) + '（0.80~0.99，默认 0.90）',
            '提竿微调(ms)：' + cfg.hookOffsetMs,
            '鱼饵用完自动切换：' + (cfg.autoSwitchBait ? '开' : '关'),
            '持久显示已保存锚点：' + (cfg.showAnchors ? '开' : '关'),
            '自定义锚点：' + (hasAnc ? '已启用（点主条「锚点」调整）' : '自动适配'),
            '重置张力预测模型'
        ]);
        if (idx === 0) {
            var v = dialogs.rawInput('目标张力 (0.80 ~ 0.99，默认 0.90)', cfg.ceiling.toFixed(2));
            if (v !== null && !isNaN(parseFloat(v))) {
                cfg.ceiling = Math.max(0.80, Math.min(0.99, Math.round(parseFloat(v) * 100) / 100));
                if (cfg.adaptive) cfg.adaptive.ceiling = cfg.ceiling;
                saveCfg(); toast('已保存目标张力：' + cfg.ceiling.toFixed(2));
            }
        } else if (idx === 1) {
            var o = dialogs.rawInput('提竿微调毫秒（偏早填负、偏晚填正，默认 0）', String(cfg.hookOffsetMs));
            if (o !== null && !isNaN(parseInt(o, 10))) {
                cfg.hookOffsetMs = Math.max(-150, Math.min(150, parseInt(o, 10)));
                saveCfg(); toast('已保存提竿微调：' + cfg.hookOffsetMs + 'ms');
            }
        } else if (idx === 2) {
            cfg.autoSwitchBait = !cfg.autoSwitchBait;
            saveCfg(); toast('自动切换鱼饵：' + (cfg.autoSwitchBait ? '开' : '关'));
        } else if (idx === 3) {
            cfg.showAnchors = !cfg.showAnchors;
            saveCfg();
            if (cfg.showAnchors) showPersistentAnchors(); else hidePersistentAnchors();
            toast('持久显示锚点：' + (cfg.showAnchors ? '开' : '关'));
        } else if (idx === 4) {
            openAnchorCalib();
        } else if (idx === 5) {
            cfg.adaptive = null;
            store.remove('adaptive');
            toast('已重置自动调参模型');
        }
    });
});

win.btnExit.click(function () {
    closeCalib();
    hidePersistentAnchors();
    stopFishing();
    win.close();
    exit();
});

showPersistentAnchors();
toast('三国杀钓鱼助手-乱来版 V1.1.8 已就绪');
setInterval(function () {}, 1000);
