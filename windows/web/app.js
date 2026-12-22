/* 三国杀助手 —— 极简浅色多模块前端逻辑（无框架，自动持久化配置） */
(() => {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const TOKEN = new URLSearchParams(location.search).get('t') || '';

  async function call(path, body) {
    const init = { headers: { 'X-Token': TOKEN } };
    if (body !== undefined) {
      init.method = 'POST';
      init.headers['Content-Type'] = 'application/json';
      // 自适应参数由服务端更新，避免回传页面加载时的旧值。
      init.body = JSON.stringify(body, (key, value) => key === 'adaptive' ? undefined : value);
    }
    const r = await fetch(path, init);
    const text = await r.text();
    if (!r.ok) {
      let message = text;
      try { message = JSON.parse(text).error || text; } catch (_) {}
      throw new Error(message || (r.status + ' ' + r.statusText));
    }
    try { return JSON.parse(text); } catch (e) { return text; }
  }

  // ---------- 小工具 ----------
  function toast(text, kind = 'info', ms = 3000) {
    const el = document.createElement('div');
    el.className = 'toast ' + kind;
    const icon = kind === 'ok' ? 'i-check' : (kind === 'bad' || kind === 'warn') ? 'i-alert' : 'i-info';
    el.innerHTML = `<svg class="ic"><use href="#${icon}"/></svg><div></div>`;
    el.lastElementChild.textContent = text;
    $('toasts').appendChild(el);
    setTimeout(() => { if (el.parentNode) { el.classList.add('out'); setTimeout(() => el.remove(), 180); } }, ms);
  }
  function ask(title, body, okText = '确定') {
    return new Promise((resolve) => {
      $('modalTitle').textContent = title;
      $('modalBody').textContent = body;
      $('modalOk').textContent = okText;
      $('modal').classList.remove('hidden');
      const done = (v) => { $('modal').classList.add('hidden'); $('modalOk').onclick = $('modalCancel').onclick = null; resolve(v); };
      $('modalOk').onclick = () => done(true);
      $('modalCancel').onclick = () => done(false);
    });
  }
  const fmt = (v, n = 2) => (v === null || v === undefined || Number.isNaN(v)) ? '—' : Number(v).toFixed(n);
  const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

  // ---------- 状态 ----------
  const S = {
    meta: null, settings: null, savedSettings: null, saved: '', dirty: false, locked: false,
    activeView: 'fishing', activeGroup: 'connect', emulators: [], last: null, logs: [], nextLog: 0,
    phaseSince: Date.now(), lastPhase: '', clicks: 0, clickT: performance.now(), rate: 0,
    previewFolded: false, timers: {},
  };
  const VIEW_TITLES = {
    fishing: '阿超钓鱼',
    bamboo: '竹筹每日任务',
    settings: '参数设置',
    manual: '使用说明',
  };
  const PHASES = [['prepare', '准备'], ['cast', '抛竿'], ['wait_bite', '咬钩'], ['hook', '提竿'], ['fight', '遛鱼'], ['result', '结算']];
  const STATUS = {
    idle: ['就绪', ''], connecting: ['连接中…', 'connecting'], running: ['运行中', 'running'], stopping: ['停止中…', 'connecting'],
    preview: ['预览中', 'running'], finished: ['已结束', 'finished'], error: ['出错', 'error'],
  };
  const MODE_NAMES = {
    auto: '自动择优', mumu_ipc: 'MuMu 直采', ldplayer: '雷电直采', window: '窗口直采', scrcpy: 'scrcpy',
  };

  function classify(m) {
    if (/上鱼|顺利|已切换|标定完成|连接成功/.test(m)) return 'ok';
    if (/断线|错误|失败|出错|异常|Traceback|Error|error/.test(m)) return 'bad';
    if (/脱钩|鱼饵|没有鱼|下调|求稳|超时|备用/.test(m)) return 'warn';
    if (/爆发|提竿|第 \d+ 竿/.test(m)) return 'accent';
    if (/^——/.test(m)) return 'dim';
    return '';
  }

  // ---------- 轮询 ----------
  async function pollState() {
    try {
      const st = await call('/api/state');
      S.last = st;
      render(st);
    } catch (e) { /* 静默重试 */ }
  }

  async function pollLogs() {
    try {
      const r = await call('/api/logs?since=' + S.nextLog);
      if (r.lines.length) { S.nextLog = r.next; appendLogs(r.lines); }
    } catch (e) { /* ignore */ }
  }

  function appendLogs(lines) {
    const box = $('log');
    const empty = box.querySelector('.empty');
    if (empty) empty.remove();
    const stick = $('autoScroll').checked;
    for (const [n, t, m, src] of lines) {
      S.logs.push([n, t, m, src]);
      const el = document.createElement('div');
      el.className = 'ln';
      const cls = src === 'sys' ? 'sys' : src === 'err' ? 'bad' : classify(m);
      el.innerHTML = `<span class="t"></span><span class="m ${cls}"></span>`;
      el.firstElementChild.textContent = t;
      el.lastElementChild.textContent = m;
      box.appendChild(el);
    }
    while (box.childElementCount > 600) box.firstElementChild.remove();
    if (stick) box.scrollTop = box.scrollHeight;
  }

  const bambooSwitches = [...document.querySelectorAll('[data-bamboo]')];
  let starting = false;
  function syncBamboo() {
    const st = S.last;
    const active = st?.active_task === 'bamboo_daily';
    const enabled = bambooSwitches.some(b => S.settings?.[b.dataset.bamboo]);
    for (const b of bambooSwitches) {
      const on = !!S.settings?.[b.dataset.bamboo];
      b.disabled = !S.settings || S.locked || starting;
      b.classList.toggle('on', on);
      b.setAttribute('aria-checked', String(on));
    }
    $('btnBamboo').disabled = !enabled || S.locked || starting;
    $('btnBambooStop').disabled = !active || st.status === 'stopping';
    $('bambooRunningDot').classList.toggle('hidden', !active);
    const snapshot = st?.bamboo;
    $('bambooPhase').textContent = !S.settings ? '等待配置' :
      st?.active_task === 'fishing' ? '钓鱼运行中，请先停止钓鱼' :
      active ? snapshot?.phase[1] || st.message : !enabled ? '请至少开启一项任务或领奖' :
      snapshot ? '上轮 · ' + snapshot.phase[1] : '未开始';
    const labels = {pending: '待执行', running: '进行中', done: '完成', skipped: '跳过', failed: '未完成'};
    const steps = snapshot?.steps || bambooSwitches.map(b => ({
      label: b.getAttribute('aria-label'), status: S.settings?.[b.dataset.bamboo] ? 'pending' : 'skipped'
    }));
    $('bambooSteps').replaceChildren(...steps.map(step => {
      const el = document.createElement('span');
      el.className = step.status;
      el.textContent = step.label + ' · ' + labels[step.status] + (step.detail ? ' · ' + step.detail : '');
      return el;
    }));
  }

  function render(st) {
    const [txt, cls] = STATUS[st.status] || [st.status, ''];
    $('statusPill').className = 'status-pill ' + cls;
    $('statusText').textContent = txt;
    $('statusMessage').textContent = st.message || '';

    const busy = ['connecting', 'running', 'stopping'].includes(st.status);
    S.locked = busy;
    syncBamboo();
    $('btnStart').classList.toggle('hidden', busy);
    $('btnStop').classList.toggle('hidden', !(busy || st.status === 'preview'));
    const stopLabel = st.status === 'preview' ? '停止预览' : '停止';
    if ($('btnStopText').textContent !== stopLabel) $('btnStopText').textContent = stopLabel;
    $('btnTest').disabled = busy || st.status === 'preview';
    const conn = $('connection');
    if (conn) conn.disabled = busy;
    $('quickPanel').classList.toggle('locked', busy);
    $('settingsForm').classList.toggle('locked', busy);
    const runDot = $('runningDot');
    if (runDot) runDot.classList.toggle('hidden', !(st.active_task === 'fishing' && busy));

    // 连接信息（显示模拟器真实分辨率，缩放信息放 tooltip）
    const devReg = (st.device_region && st.device_region[0]) ? st.device_region : st.region;
    const scaled = st.connected && devReg && st.region && (devReg[0] !== st.region[0] || devReg[1] !== st.region[1]);
    $('resText').textContent = st.connected ? `${devReg[0]}×${devReg[1]} · 端口 ${st.port}` : (busy ? '正在连接…' : '未连接模拟器');
    $('resBadge').textContent = st.connected ? `${devReg[0]}×${devReg[1]}` : '—';
    $('resBadge').title = scaled ? `模拟器 ${devReg[0]}×${devReg[1]}，识别缩放 ${st.region[0]}×${st.region[1]}` : '';
    const fpsEl = $('fpsBadge');
    if (st.connected && st.fps) {
      fpsEl.textContent = `${st.fps.toFixed(0)} fps`;
      fpsEl.classList.remove('hidden');
    } else {
      fpsEl.classList.add('hidden');
    }
    const bBadge = $('backendBadge');
    if (st.backend) {
      bBadge.textContent = st.backend;
      bBadge.classList.remove('hidden');
    } else {
      bBadge.classList.add('hidden');
    }

    // 实时画面
    const perfPaused = !!(st.perf_mode && st.status === 'running');
    const hasPreview = !!st.preview && !perfPaused;
    $('previewEmpty').classList.toggle('hidden', hasPreview);
    $('previewImg').classList.toggle('hidden', !hasPreview);
    $('previewEmpty').children[1].textContent = perfPaused
      ? '省电模式：任务期间已暂停画面预览以降低 CPU 占用'
      : '点击「测试连接」或「开始钓鱼」后显示模拟器画面';

    const tags = [];
    if (st.fishing) tags.push(['遛鱼中', 'on']);
    if (st.kill) tags.push(['斩杀界面', 'bad on']);
    if (st.pointer !== null) tags.push(['提竿量条', 'warn on']);
    $('previewTags').innerHTML = tags.map(([t, c]) => `<span class="ptag ${c}">${t}</span>`).join('');

    // 线性张力进度条
    const hasTension = st.tension !== null && st.tension !== undefined;
    const v = hasTension ? Math.max(0, Math.min(1, st.tension)) : 0;
    const ceiling = st.ceiling || 0.85;
    const burstAt = st.marker || st.burst_force || 0.80;
    $('tensionValue').textContent = hasTension ? fmt(v) : '—';
    const fill = $('tensionFill');
    fill.style.width = `${(v * 100).toFixed(1)}%`;
    fill.classList.toggle('bad', v >= 0.90);
    fill.classList.toggle('warn', v >= ceiling - 0.05 && v < 0.90);
    $('tickCeiling').style.left = `${(Math.min(0.99, ceiling) * 100).toFixed(1)}%`;
    $('tickBurst').style.left = `${(Math.min(0.99, burstAt) * 100).toFixed(1)}%`;
    $('markerCeiling').textContent = fmt(ceiling);
    $('markerBurst').textContent = fmt(burstAt);
    $('predValue').textContent = st.pred === null ? '—' : fmt(st.pred);
    $('clickValue').textContent = st.clicks || '—';

    const now = performance.now();
    if (st.clicks !== undefined && st.clicks !== S.clicks) {
      const dt = (now - S.clickT) / 1000;
      if (dt > 0.05) S.rate = (st.clicks - S.clicks) / dt;
      S.clicks = st.clicks; S.clickT = now;
    }
    $('rateValue').textContent = S.rate > 0.5 ? `${S.rate.toFixed(1)}/s` : '—';

    const burst = st.burst === null || st.burst === undefined ? null : Math.max(0, Math.min(1, st.burst));
    $('burstBar').style.width = burst === null ? '0%' : `${Math.round(burst * 100)}%`;
    $('burstValue').textContent = burst === null ? '—' : `${Math.round(burst * 100)}%`;

    // 战绩与模型参数
    $('statCasts').textContent = st.casts;
    $('statCaught').textContent = st.caught;
    $('statBroke').textContent = st.broke;
    $('statMissed').textContent = st.missed;
    $('statG').textContent = st.model.g ? st.model.g.toFixed(3) : '—';
    $('statD').textContent = st.model.d ? st.model.d.toFixed(2) + '/s' : '—';
    $('statL').textContent = st.model.L ? (st.model.L * 1000).toFixed(0) + 'ms' : '—';
    const calib = $('calibBadge');
    calib.textContent = st.calibrated ? '已标定' : '未标定';
    calib.className = 'calib-txt ' + (st.calibrated ? 'ok' : 'warn');

    // 六步流程
    const bamboo = st.active_task === 'bamboo_daily';
    const fishing = !bamboo && st.status === 'running';
    const phaseKey = fishing ? st.phase[0] : 'idle';
    const key = phaseKey === 'kill' ? 'result' : phaseKey;
    if (phaseKey !== S.lastPhase) { S.lastPhase = phaseKey; S.phaseSince = Date.now(); }
    const idx = PHASES.findIndex(([k]) => k === key);
    $('stepper').innerHTML = PHASES.map(([k, label], i) => {
      const stateCls = fishing ? (i === idx ? 'active' : i < idx ? 'done' : '') : '';
      return (i > 0 ? '<span class="step-sep">·</span>' : '') + `<span class="step ${stateCls}">${label}</span>`;
    }).join('');
    $('phaseTitle').textContent = fishing ? (phaseKey === 'kill' ? '斩杀中' : st.phase[1]) : (bamboo ? '未开始' : txt);
    const secs = fishing ? Math.floor((Date.now() - S.phaseSince) / 1000) : 0;
    $('phaseTime').textContent = fishing ? `${secs}s` : '';
  }

  async function refreshPreview() {
    const st = S.last;
    if (S.previewFolded || !st || !st.preview || (st.perf_mode && st.status === 'running')) return;
    $('previewImg').src = '/api/preview.jpg?t=' + encodeURIComponent(TOKEN) + '&ts=' + Date.now();
  }

  // ---------- 首页快捷控件与自动持久化 ----------
  function syncQuickControls() {
    syncBamboo();
    if (!S.settings) return;
    const ceil = Number(S.settings.progress_tracking ?? 0.85);
    $('quickCeiling').value = ceil;
    $('quickCeilingVal').textContent = ceil.toFixed(2);
    $('quickAutoTune').classList.toggle('on', !!S.settings.auto_tune);
    $('quickBurstAny').classList.toggle('on', S.settings.burst_any_tension !== false);
    $('quickPortText').textContent = `端口 ${S.settings.port} · ${MODE_NAMES[S.settings.capture_mode] || S.settings.capture_mode}`;
    renderEmuSelect();
  }

  function renderEmuSelect() {
    const sel = $('emuSelect');
    if (!sel || !S.settings) return;
    const curPort = Number(S.settings.port);
    const curMode = S.settings.capture_mode || 'auto';
    const opts = [];
    let matchedIdx = -1;
    S.emulators.forEach((it, idx) => {
      const label = `${it.type_label} #${it.index} · ${it.name}${it.resolution ? ' (' + it.resolution + ')' : ''} [${it.port}]`;
      opts.push(`<option value="emu:${idx}">${esc(label)}</option>`);
      if (Number(it.port) === curPort && (curMode === it.capture_mode || curMode === 'auto')) matchedIdx = idx;
    });
    const curLabel = `当前配置 · 端口 ${curPort}（${MODE_NAMES[curMode] || curMode}）`;
    opts.push(`<option value="custom">${esc(curLabel)}</option>`);
    sel.innerHTML = opts.join('');
    sel.value = matchedIdx >= 0 ? `emu:${matchedIdx}` : 'custom';
  }

  let _autoSaveTimer = null;
  function autoSaveSettings() {
    clearTimeout(_autoSaveTimer);
    _autoSaveTimer = setTimeout(async () => {
      try {
        const r = await call('/api/settings/save', { settings: S.settings, silent: true });
        if (r && r.ok) {
          S.saved = JSON.stringify(S.settings);
          S.savedSettings = JSON.parse(JSON.stringify(S.settings));
          updateDirty();
        }
      } catch (e) { /* ignore */ }
    }, 180);
  }

  async function scanEmulators(silent = false) {
    const btn = $('btnScanEmu');
    try {
      if (btn) btn.disabled = true;
      const r = await call('/api/emulators');
      S.emulators = (r && r.emulators) || [];
      renderEmuSelect();
      if (!silent) {
        if (!S.emulators.length) {
          toast('未检测到运行中的 MuMu 或雷电模拟器', 'warn');
        } else {
          toast(`扫描到 ${S.emulators.length} 个模拟器，请在下拉框选择`, 'ok');
          // 如果只扫到 1 个且当前还在默认端口 7555，自动选中并记住
          if (S.emulators.length === 1 && Number(S.settings.port) === 7555) {
            const it = S.emulators[0];
            setVal('port', it.port);
            setVal('capture_mode', it.capture_mode);
            autoSaveSettings();
          }
        }
      }
    } catch (e) {
      if (!silent) toast('扫描模拟器失败：' + e.message, 'bad');
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  // ---------- 设置弹窗 ----------
  function renderSettings() {
    const meta = S.meta;
    const byGroup = {};
    for (const f of meta.fields) (byGroup[f.group] = byGroup[f.group] || []).push(f);
    const nav = $('settingsNav');
    const body = $('settingsForm');
    nav.innerHTML = '';
    body.innerHTML = '';

    for (const [gid, gtitle] of meta.groups) {
      const fields = byGroup[gid] || [];
      if (!fields.length) continue;

      const nb = document.createElement('button');
      nb.type = 'button';
      nb.className = 'snav-item' + (S.activeGroup === gid ? ' active' : '');
      nb.textContent = gtitle;
      nb.onclick = () => {
        S.activeGroup = gid;
        nav.querySelectorAll('.snav-item').forEach((x) => x.classList.toggle('active', x === nb));
        body.querySelectorAll('.group-pane').forEach((p) => p.classList.toggle('hidden', p.dataset.group !== gid));
      };
      nav.appendChild(nb);

      const pane = document.createElement('div');
      pane.className = 'group-pane' + (S.activeGroup === gid ? '' : ' hidden');
      pane.dataset.group = gid;
      for (const f of fields) pane.appendChild(fieldEl(f));
      body.appendChild(pane);
    }
    syncQuickControls();
    updateDirty();
  }

  function fieldEl(f) {
    const row = document.createElement('div');
    row.className = 'field';
    row.dataset.key = f.key;
    const top = document.createElement('div');
    top.className = 'field-top';
    const label = document.createElement('div');
    label.className = 'field-label';
    const name = document.createElement('span');
    name.className = 'name';
    name.textContent = f.label;
    label.appendChild(name);
    top.appendChild(label);

    const ctl = document.createElement('div');
    ctl.className = 'field-control';
    const val = S.settings[f.key];
    if (f.type === 'select') {
      const sel = document.createElement('select');
      sel.className = 'sel';
      for (const opt of (f.options || [])) {
        const o = document.createElement('option');
        o.value = opt.value; o.textContent = opt.label;
        sel.appendChild(o);
      }
      sel.onchange = () => setVal(f.key, sel.value);
      ctl.appendChild(sel);
    } else if (f.type === 'bool') {
      ctl.classList.add('bool');
      const sw = document.createElement('button');
      sw.type = 'button'; sw.className = 'switch'; sw.setAttribute('role', 'switch');
      sw.onclick = () => setVal(f.key, !S.settings[f.key]);
      ctl.appendChild(sw);
    } else if (f.type === 'point') {
      ctl.classList.add('xy');
      [0, 1].forEach((i) => ctl.appendChild(numEl(f, val[i], (x) => { const p = S.settings[f.key].slice(); p[i] = x; setVal(f.key, p); })));
    } else {
      if (f.key !== 'port') {
        const range = document.createElement('input');
        range.type = 'range'; range.min = f.min; range.max = f.max; range.step = f.step;
        range.oninput = () => setVal(f.key, parseFloat(range.value));
        ctl.appendChild(range);
      }
      ctl.appendChild(numEl(f, val, (x) => setVal(f.key, x)));
    }
    top.appendChild(ctl);
    row.appendChild(top);
    if (f.help) {
      const help = document.createElement('div');
      help.className = 'help';
      help.textContent = f.help;
      row.appendChild(help);
    }
    syncField(row);
    return row;
  }

  function numEl(f, val, onCommit) {
    const el = document.createElement('input');
    el.type = 'number'; el.className = 'num'; el.min = f.min; el.max = f.max; el.step = f.step;
    el.value = fmtNum(f, val);
    const commit = () => {
      let x = parseFloat(el.value);
      if (Number.isNaN(x)) x = f.default;
      x = Math.min(f.max, Math.max(f.min, x));
      el.value = fmtNum(f, x);
      onCommit(x);
    };
    el.onchange = commit;
    el.onkeydown = (e) => { if (e.key === 'Enter') el.blur(); };
    return el;
  }

  const fmtNum = (f, v) => (Number.isInteger(f.step) ? String(Math.round(v)) : String(+v.toFixed(4)));

  function setVal(key, v) {
    S.settings[key] = v;
    if (key.startsWith('bamboo_')) autoSaveSettings();
    document.querySelectorAll(`.field[data-key="${key}"]`).forEach(syncField);
    syncQuickControls();
    updateDirty();
  }

  function syncField(row) {
    const f = S.meta.fields.find((x) => x.key === row.dataset.key);
    if (!f) return;
    const v = S.settings[f.key];
    const ctl = row.querySelector('.field-control');
    if (f.type === 'select') {
      ctl.querySelector('.sel').value = v;
    } else if (f.type === 'bool') {
      ctl.firstElementChild.classList.toggle('on', !!v);
    } else if (f.type === 'point') {
      ctl.querySelectorAll('.num').forEach((el, i) => { el.value = fmtNum(f, v[i]); });
    } else {
      const range = ctl.querySelector('input[type=range]');
      if (range) range.value = v;
      ctl.querySelector('.num').value = fmtNum(f, v);
    }
    const changed = JSON.stringify(v) !== JSON.stringify(S.savedSettings[f.key]);
    ctl.querySelectorAll('.num, .switch, .sel').forEach((el) => el.classList.toggle('dirty', changed));
  }

  function updateDirty() {
    const dirty = JSON.stringify(S.settings) !== S.saved;
    S.dirty = dirty;
    $('unsavedDot').classList.toggle('hidden', !dirty);
    $('btnSave').disabled = !dirty;
  }

  async function loadSettingsFromServer(silent) {
    const r = await call('/api/settings');
    S.meta = r.meta;
    S.settings = r.settings;
    S.savedSettings = JSON.parse(JSON.stringify(r.settings));
    S.saved = JSON.stringify(r.settings);
    $('configPath').textContent = r.path + (r.exists ? '' : '（保存时自动创建）');
    $('configPath').title = r.path;
    if (!silent) toast('已读取配置', 'ok');
    renderSettings();
  }

  // ---------- 使用说明 ----------
  async function renderManual() {
    const m = await call('/api/manual');
    $('manualSub').textContent = `版本 V${m.version}${m.date ? ' · ' + m.date : ''}`;
    const root = $('manualBody');
    root.innerHTML = m.sections.map((sec) => {
      let inner = `<h3><svg class="ic"><use href="#${sec.icon}"/></svg>${esc(sec.title)}</h3>`;
      if (sec.flow) inner += `<div class="flow">${sec.flow.map((s) => `<span>${esc(s)}</span>`).join('<em>→</em>')}</div>`;
      if (sec.paragraphs) inner += sec.paragraphs.map((p) => `<p>${esc(p)}</p>`).join('');
      if (sec.items) inner += `<ol>${sec.items.map(([t, d]) => `<li><b>${esc(t)}</b>：${esc(d)}</li>`).join('')}</ol>`;
      if (sec.faq) inner += sec.faq.map(([q, a]) => `<h4>${esc(q)}</h4><p>${esc(a)}</p>`).join('');
      return `<div class="card">${inner}</div>`;
    }).join('');
    $('version').textContent = `V${m.version}`;
  }

  // ---------- 操作 ----------
  async function doStart(task = 'fishing') {
    if (starting || !S.settings || S.locked) return;
    starting = true;
    syncBamboo();
    try {
      const settings = JSON.parse(JSON.stringify(S.settings));
      if (task === 'fishing' && settings.conversion) {
        const ok = await ask('确认自动兑换竹筹', '兑换完竹筹的账号请勿开启自动兑换，会错误花掉银币。\n确定要开启自动兑换竹筹吗？', '开启并开始');
        if (!ok) return;
      }
      clearTimeout(_autoSaveTimer);
      $('btnStart').disabled = true;
      await call('/api/settings/save', { settings, silent: true }).catch(() => {});
      S.saved = JSON.stringify(settings); S.savedSettings = JSON.parse(JSON.stringify(settings)); updateDirty();
      const r = await call('/api/start', { task, settings });
      if (!r.ok) throw new Error(r.error || '启动失败');
      S.rate = 0; S.clicks = 0;
      toast(task === 'fishing' ? '已开始钓鱼' : '已开始竹筹任务', 'ok');
      await pollState();
    } catch (e) {
      toast('无法开始：' + e.message, 'bad', 6000);
    } finally {
      starting = false;
      syncBamboo();
      $('btnStart').disabled = false;
    }
  }

  async function doStop() {
    try {
      $('btnStop').disabled = true;
      await call('/api/stop', {});
      toast('正在停止…', 'info', 1800);
    } catch (e) { toast('停止失败：' + e.message, 'bad'); }
    finally { $('btnStop').disabled = false; }
  }

  async function doTest() {
    clearTimeout(_autoSaveTimer);
    try {
      $('btnTest').disabled = true;
      const settings = JSON.parse(JSON.stringify(S.settings));
      await call('/api/settings/save', { settings, silent: true }).catch(() => {});
      S.saved = JSON.stringify(settings); S.savedSettings = JSON.parse(JSON.stringify(settings)); updateDirty();
      const r = await call('/api/test', { settings });
      if (!r.ok) {
        if (r.cancelled) { toast('已取消连接', 'info'); return; }
        throw new Error(r.error || '连接失败');
      }
      const res = r.resolution || [0, 0];
      const cap = r.capture_resolution || res;
      const msg = (cap[0] && (cap[0] !== res[0] || cap[1] !== res[1]))
        ? `连接成功：${res[0]} × ${res[1]}（识别缩放 ${cap[0]}×${cap[1]}）`
        : `连接成功：${res[0]} × ${res[1]}`;
      toast(msg, 'ok');
    } catch (e) {
      toast('连接失败：' + e.message, 'bad', 7000);
    } finally {
      if (!S.last || !['connecting', 'running', 'stopping', 'preview'].includes(S.last.status)) {
        $('btnTest').disabled = false;
      }
    }
  }

  async function doSave() {
    try {
      const r = await call('/api/settings/save', { settings: S.settings });
      if (!r.ok) throw new Error(r.error || '保存失败');
      S.saved = JSON.stringify(S.settings);
      S.savedSettings = JSON.parse(JSON.stringify(S.settings));
      updateDirty();
      toast('配置已保存，下次打开将自动记住', 'ok');
    } catch (e) { toast('保存失败：' + e.message, 'bad'); }
  }

  async function doLoad() {
    try {
      $('btnLoad').disabled = true;
      clearTimeout(_autoSaveTimer);
      const r = await call('/api/settings/load', {});
      if (!r.ok) throw new Error(r.error || '读取失败');
      S.settings = r.settings;
      S.saved = JSON.stringify(r.settings);
      S.savedSettings = JSON.parse(JSON.stringify(r.settings));
      renderSettings();
      toast('已读取配置文件', 'ok');
    } catch (e) { toast('读取失败：' + e.message, 'bad'); }
    finally { $('btnLoad').disabled = false; }
  }

  async function doReset() {
    if (!(await ask('恢复默认参数', '把所有参数恢复为默认值（可再点保存配置写入文件）。', '恢复默认'))) return;
    clearTimeout(_autoSaveTimer);
    const r = await call('/api/settings/defaults', {});
    S.settings = r.settings;
    renderSettings();
    updateDirty();
    toast('已恢复默认参数', 'ok');
  }

  async function doQuit() {
    if (S.last && ['connecting', 'running', 'stopping', 'preview'].includes(S.last.status)) {
      if (!(await ask('退出程序', '正在运行中，确定要停止并退出吗？', '退出'))) return;
    }
    Object.values(S.timers).forEach((t) => clearInterval(t));
    S.timers = {};
    $('btnQuit').disabled = true;
    toast('正在停止并退出…', 'info', 2000);
    try { await call('/api/quit', {}); } catch (e) { /* 服务已关闭 */ }
  }

  // ---------- 视图切换 ----------
  function switchView(view) {
    if (!VIEW_TITLES[view]) return;
    S.activeView = view;
    $('viewTitle').textContent = VIEW_TITLES[view];
    document.querySelectorAll('.sidebar button[data-view]').forEach((b) => {
      if (b.dataset.view === view) b.setAttribute('aria-current', 'page');
      else b.removeAttribute('aria-current');
    });
    Object.keys(VIEW_TITLES).forEach((v) => {
      const el = $('view-' + v);
      if (el) el.classList.toggle('hidden', v !== view);
    });
  }

  // ---------- 初始化 ----------
  async function init() {
    // 左侧导航切换
    document.querySelectorAll('.sidebar button[data-view]').forEach((b) => {
      b.onclick = () => switchView(b.dataset.view);
    });
    for (const b of bambooSwitches) {
      b.onclick = () => setVal(b.dataset.bamboo, !S.settings[b.dataset.bamboo]);
    }
    $('btnBamboo').onclick = () => doStart('bamboo_daily');
    $('btnBambooStop').onclick = doStop;

    // 首页快捷配置事件（改动后自动保存）
    $('emuSelect').onchange = () => {
      const val = $('emuSelect').value;
      if (val.startsWith('emu:')) {
        const it = S.emulators[Number(val.slice(4))];
        if (it) {
          setVal('port', it.port);
          setVal('capture_mode', it.capture_mode);
          autoSaveSettings();
          toast(`已选择 ${it.type_label}（${it.name}，端口 ${it.port}）`, 'ok');
        }
      }
    };
    $('btnScanEmu').onclick = () => scanEmulators(false);
    $('quickCeiling').oninput = () => {
      const v = parseFloat($('quickCeiling').value);
      setVal('progress_tracking', v);
    };
    $('quickCeiling').onchange = () => autoSaveSettings();
    $('quickAutoTune').onclick = () => {
      setVal('auto_tune', !S.settings.auto_tune);
      autoSaveSettings();
    };
    $('quickBurstAny').onclick = () => {
      setVal('burst_any_tension', !(S.settings.burst_any_tension !== false));
      autoSaveSettings();
    };

    // 折叠画面
    $('btnFoldPreview').onclick = () => {
      S.previewFolded = !S.previewFolded;
      $('preview').classList.toggle('hidden', S.previewFolded);
      $('btnFoldPreview').textContent = S.previewFolded ? '展开' : '收起';
    };

    // 按钮绑定
    $('btnStart').onclick = () => doStart();
    $('btnStop').onclick = doStop;
    $('btnTest').onclick = doTest;
    $('btnSave').onclick = doSave;
    $('btnLoad').onclick = doLoad;
    $('btnReset').onclick = doReset;
    $('btnQuit').onclick = doQuit;
    $('btnOpenDir').onclick = async () => { try { await call('/api/open_config', {}); } catch (e) { toast('无法打开：' + e.message, 'bad'); } };
    $('btnClearLog').onclick = () => { $('log').innerHTML = '<div class="empty">日志已清空</div>'; S.logs = []; };
    $('btnDiag').onclick = async () => {
      try {
        const r = await call('/api/diag', {});
        if (!r.ok) throw new Error(r.error || '导出失败');
        toast(`诊断包已导出（${r.frames} 张原始帧）`, 'ok', 4500);
      } catch (e) { toast('导出诊断失败：' + e.message, 'bad'); }
    };
    $('btnCopyLog').onclick = async () => {
      const text = S.logs.map(([n, t, m]) => `[${t}] ${m}`).join('\n');
      try { await navigator.clipboard.writeText(text); toast('日志已复制到剪贴板', 'ok'); }
      catch (e) {
        const ta = document.createElement('textarea'); ta.value = text;
        document.body.appendChild(ta); ta.select(); document.execCommand('copy'); ta.remove();
        toast('日志已复制', 'ok');
      }
    };

    if (!TOKEN) {
      $('statusText').textContent = '无法连接';
      $('statusMessage').textContent = '请从程序窗口打开本页面';
      $('btnStart').disabled = true; $('btnTest').disabled = true; $('btnSave').disabled = true;
      return;
    }

    $('log').innerHTML = '<div class="empty">开始运行后，这里会显示脚本日志</div>';
    try {
      await loadSettingsFromServer(true);
      await renderManual();
      scanEmulators(true);
    } catch (e) {
      toast('加载失败：' + e.message, 'bad', 8000);
      return;
    }
    await pollState();
    await pollLogs();
    S.timers.state = setInterval(pollState, 160);
    S.timers.logs = setInterval(pollLogs, 450);
    S.timers.preview = setInterval(refreshPreview, 130);
  }
  init();
})();
