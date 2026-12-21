/* 三国杀钓鱼助手 —— 前端逻辑（无框架，轮询本地 HTTP 接口） */
(() => {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const TOKEN = new URLSearchParams(location.search).get('t') || '';

  async function call(path, body) {
    const init = { headers: { 'X-Token': TOKEN } };
    if (body !== undefined) {
      init.method = 'POST';
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(body);
    }
    const r = await fetch(path, init);
    const text = await r.text();
    if (!r.ok) throw new Error(text || (r.status + ' ' + r.statusText));
    try { return JSON.parse(text); } catch (e) { return text; }
  }

  // ---------- 小工具 ----------
  let toastSeq = 0;
  function toast(text, kind = 'info', ms = 3200) {
    const el = document.createElement('div');
    el.className = 'toast ' + kind;
    const icon = kind === 'ok' ? 'i-check' : kind === 'bad' ? 'i-alert' : kind === 'warn' ? 'i-alert' : 'i-info';
    el.innerHTML = `<svg class="ic"><use href="#${icon}"/></svg><div></div>`;
    el.lastElementChild.textContent = text;
    $('toasts').appendChild(el);
    const id = ++toastSeq;
    setTimeout(() => { if (el.parentNode) { el.classList.add('out'); setTimeout(() => el.remove(), 220); } }, ms);
    return id;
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
    last: null, logs: [], logStart: 0, nextLog: 0, phaseSince: Date.now(), lastPhase: '',
    clicks: 0, clickT: performance.now(), rate: 0, previewSeen: false, timers: {},
  };
  const PHASES = [['prepare', '准备'], ['cast', '抛竿'], ['wait_bite', '等待咬钩'], ['hook', '提竿'], ['fight', '遛鱼'], ['result', '结算']];
  const STATUS = {
    idle: ['就绪', ''], connecting: ['连接中…', 'connecting'], running: ['运行中', 'running'], stopping: ['停止中…', 'connecting'],
    preview: ['画面预览', 'running'], finished: ['已结束', 'finished'], error: ['出错', 'error'],
  };

  function classify(m) {
    if (/上鱼|顺利|已切换|标定完成|连接成功/.test(m)) return 'ok';
    if (/断线|错误|失败|出错|异常|Traceback|Error|error/.test(m)) return 'bad';
    if (/脱钩|鱼饵|没有鱼|下调|求稳|超时|备用/.test(m)) return 'warn';
    if (/爆发|提竿|第 \d+ 竿/.test(m)) return 'accent';
    if (/^——/.test(m)) return 'dim';
    return '';
  }

  async function pollState() {
    try {
      const st = await call('/api/state');
      S.last = st; render(st);
    } catch (e) { /* 服务暂不可用时静默重试 */ }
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

  function render(st) {
    // 状态条
    const [txt, cls] = STATUS[st.status] || [st.status, ''];
    const pill = $('statusPill');
    pill.className = 'status-pill ' + cls;
    $('statusText').textContent = txt;
    $('statusMessage').textContent = st.message || '';
    const busy = ['connecting', 'running', 'stopping'].includes(st.status);
    S.locked = busy;
    $('btnStart').classList.toggle('hidden', busy);
    $('btnStop').classList.toggle('hidden', !(busy || st.status === 'preview'));
    const stopLabel = st.status === 'preview' ? '停止预览' : '停止';
    if ($('btnStopText').textContent !== stopLabel) $('btnStopText').textContent = stopLabel;
    $('btnTest').disabled = busy || st.status === 'preview';
    document.body.classList.toggle('locked', busy);
    $('settingsForm').classList.toggle('locked', busy);

    // 连接信息
    const conn = $('conn');
    conn.classList.toggle('live', !!st.connected);
    $('connText').textContent = st.connected ? '已连接模拟器' : busy ? '连接中' : '未连接';
    const devReg = (st.device_region && st.device_region[0]) ? st.device_region : st.region;
    const scaled = st.connected && devReg && st.region && (devReg[0] !== st.region[0] || devReg[1] !== st.region[1]);
    $('resText').textContent = st.connected ? `${devReg[0]} × ${devReg[1]} · 端口 ${st.port}` : '尚未连接模拟器';
    $('resBadge').textContent = st.connected ? `${devReg[0]}×${devReg[1]}` : '—';
    $('resBadge').title = scaled ? `模拟器分辨率 ${devReg[0]}×${devReg[1]}，识别缩放画面 ${st.region[0]}×${st.region[1]}` : '';
    $('fpsBadge').textContent = st.fps ? `${st.fps.toFixed(0)} fps` : '— fps';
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
    if (perfPaused) {
      $('previewEmpty').children[1].textContent = '省电模式：钓鱼期间已暂停画面预览以降低 CPU 占用';
    } else {
      $('previewEmpty').children[1].textContent = '点击「测试连接」或「开始钓鱼」后显示模拟器画面';
    }
    if (hasPreview && !S.previewSeen) { S.previewSeen = true; }
    if (!hasPreview) S.previewSeen = false;

    // 画面标签
    const tags = [];
    if (st.fishing) tags.push(['遛鱼中', 'on']);
    if (st.kill) tags.push(['斩杀界面', 'bad on']);
    if (st.pointer !== null) tags.push(['提竿量条', 'warn on']);
    $('previewTags').innerHTML = tags.map(([t, c]) => `<span class="ptag ${c}">${t}</span>`).join('');

    // 张力仪表
    const hasTension = st.tension !== null && st.tension !== undefined;
    const v = hasTension ? Math.max(0, Math.min(1, st.tension)) : 0;
    const fill = $('gaugeFill');
    fill.style.strokeDashoffset = (314.16 * (1 - v)).toFixed(2);
    const ceiling = st.ceiling || 0.85;
    fill.classList.toggle('bad', v >= 0.9);
    fill.classList.toggle('warn', v >= ceiling - 0.05 && v < 0.9);
    const deg = (x) => ((x - 0.5) * 180).toFixed(1);          // 刻度/指针以“正上方 = 0.5”为基准
    $('needle').style.transform = `rotate(${deg(v)}deg)`;
    $('needle').style.opacity = hasTension ? '1' : '0';
    $('tensionValue').textContent = hasTension ? fmt(v) : '—';
    const burstAt = (st.marker || st.burst_force || 0.8);
    $('tickCeiling').setAttribute('transform', `rotate(${deg(ceiling)} 130 140)`);
    $('tickBurst').setAttribute('transform', `rotate(${deg(burstAt)} 130 140)`);
    $('markerCeiling').textContent = fmt(ceiling);
    $('markerBurst').textContent = fmt(burstAt);
    $('predValue').textContent = st.pred === null ? '—' : fmt(st.pred);
    $('clickValue').textContent = st.clicks || '—';

    // 点击速率（客户端按点击数差分）
    const now = performance.now();
    if (st.clicks !== undefined && st.clicks !== S.clicks) {
      const dt = (now - S.clickT) / 1000;
      if (dt > 0.05) S.rate = (st.clicks - S.clicks) / dt;
      S.clicks = st.clicks; S.clickT = now;
    }
    $('rateValue').textContent = S.rate > 0.5 ? `${S.rate.toFixed(1)} 次/秒` : '—';

    const burst = st.burst === null || st.burst === undefined ? null : Math.max(0, Math.min(1, st.burst));
    $('burstBar').style.width = burst === null ? '0%' : `${Math.round(burst * 100)}%`;
    $('burstValue').textContent = burst === null ? '—' : `${Math.round(burst * 100)}%`;
    const calib = $('calibBadge');
    calib.textContent = st.calibrated ? '模型已标定' : '模型未标定';
    calib.className = 'badge ' + (st.calibrated ? 'ok' : 'warn');

    // 统计
    $('statCasts').textContent = st.casts;
    $('statCaught').textContent = st.caught;
    $('statBroke').textContent = st.broke;
    $('statMissed').textContent = st.missed;
    $('statCeiling').textContent = fmt(ceiling);
    $('statG').textContent = st.model.g ? st.model.g.toFixed(3) : '—';
    $('statD').textContent = st.model.d ? st.model.d.toFixed(2) + '/s' : '—';
    $('statL').textContent = st.model.L ? (st.model.L * 1000).toFixed(0) + 'ms' : '—';

    // 阶段
    const phaseKey = Array.isArray(st.phase) ? st.phase[0] : (st.phase && st.phase.key) || 'idle';
    const key = phaseKey === 'kill' ? 'result' : phaseKey;
    if (phaseKey !== S.lastPhase) { S.lastPhase = phaseKey; S.phaseSince = Date.now(); }
    const idx = PHASES.findIndex(([k]) => k === key);
    $('stepper').innerHTML = PHASES.map(([k, label], i) =>
      `<div class="step ${st.status === 'running' && i === idx ? 'active' : st.status === 'running' && i < idx ? 'done' : ''}"><i></i>${label}</div>`).join('');
    const phaseText = Array.isArray(st.phase) ? st.phase[1] : (st.phase && st.phase.text) || '';
    $('phaseTitle').textContent = st.status === 'running' ? (phaseKey === 'kill' ? '斩杀' : phaseText) : (STATUS[st.status] || [st.status])[0];
    const secs = st.status === 'running' ? Math.floor((Date.now() - S.phaseSince) / 1000) : 0;
    $('phaseTime').textContent = st.status === 'running' ? `本阶段 ${secs}s` : '';
  }

  async function refreshPreview() {
    const st = S.last;
    if (!st || !st.preview || (st.perf_mode && st.status === 'running')) return;
    $('previewImg').src = '/api/preview.jpg?t=' + encodeURIComponent(TOKEN) + '&ts=' + Date.now();
  }

  // ---------- 设置 ----------
  function renderSettings() {
    const meta = S.meta;
    const byGroup = {};
    for (const f of meta.fields) (byGroup[f.group] = byGroup[f.group] || []).push(f);
    const root = $('settingsForm');
    root.innerHTML = '';
    for (const [gid, gtitle] of meta.groups) {
      const fields = byGroup[gid] || [];
      if (!fields.length) continue;
      const card = document.createElement('div');
      card.className = 'group';
      if (gid === 'connect') {
        card.innerHTML = `<div class="card-head"><div class="card-title">${esc(gtitle)}</div><button type="button" class="btn ghost sm" id="btnScanEmu"><svg class="ic"><use href="#i-link"/></svg>扫描模拟器</button></div><div class="emu-list hidden" id="emuList"></div>`;
        card.querySelector('#btnScanEmu').onclick = doScanEmulators;
      } else {
        card.innerHTML = `<div class="card-head"><div class="card-title">${esc(gtitle)}</div></div>`;
      }
      for (const f of fields) card.appendChild(fieldEl(f));
      if (gid === 'advanced') {
        const det = document.createElement('details');
        det.className = 'adv';
        det.innerHTML = `<summary><span>高级参数<span class="sub">清除缓存、鱼饵切换、识别区域与点击位置，仅适配 16:9 的 800x450</span></span><svg class="ic"><use href="#i-down"/></svg></summary>`;
        det.appendChild(card);
        root.appendChild(det);
      } else {
        const wrap = document.createElement('div');
        wrap.className = 'card';
        wrap.appendChild(card);
        root.appendChild(wrap);
      }
    }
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
    el.onchange = commit; el.onkeydown = (e) => { if (e.key === 'Enter') el.blur(); };
    return el;
  }
  const fmtNum = (f, v) => (Number.isInteger(f.step) ? String(Math.round(v)) : String(+v.toFixed(4)));
  function setVal(key, v) {
    S.settings[key] = v;
    document.querySelectorAll(`.field[data-key="${key}"]`).forEach(syncField);
    updateDirty();
  }
  function syncField(row) {
    const f = S.meta.fields.find((x) => x.key === row.dataset.key);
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
    ctl.querySelectorAll('.num, .switch, .sel').forEach((el) => el.classList.toggle('dirty', JSON.stringify(v) !== JSON.stringify(S.savedSettings[f.key])));
    const r = ctl.querySelector('input[type=range]');
    if (r) r.classList.toggle('dirty', JSON.stringify(v) !== JSON.stringify(S.savedSettings[f.key]));
  }
  function updateDirty() {
    const dirty = JSON.stringify(S.settings) !== S.saved;
    S.dirty = dirty;
    $('unsavedDot').classList.toggle('hidden', !dirty);
    $('btnSave').disabled = !dirty;
  }

  async function loadSettingsFromServer(silent) {
    const r = await call('/api/settings');
    S.meta = r.meta; S.settings = r.settings; S.savedSettings = JSON.parse(JSON.stringify(r.settings));
    S.saved = JSON.stringify(r.settings);
    $('configPath').textContent = r.path + (r.exists ? '' : '（文件还不存在，保存时创建）');
    $('configPath').title = r.path;
    if (!silent) toast('已读取配置', 'ok');
    renderSettings();
  }

  // ---------- 使用说明 ----------
  async function renderManual() {
    const m = await call('/api/manual');
    $('manualSub').textContent = `版本 ${m.version}${m.date ? ' · ' + m.date : ''} · 自动提竿 · 预测式张力控制 · 自动调参`;
    const root = $('manualBody');
    root.innerHTML = m.sections.map((sec) => {
      let inner = `<h3><svg class="ic"><use href="#${sec.icon}"/></svg>${esc(sec.title)}</h3>`;
      if (sec.flow) inner += `<div class="flow">${sec.flow.map((s) => `<span>${esc(s)}</span>`).join('<em>→</em>')}</div>`;
      if (sec.paragraphs) inner += sec.paragraphs.map((p) => `<p class="muted">${esc(p)}</p>`).join('');
      if (sec.items) inner += `<ol>${sec.items.map(([t, d]) => `<li><b>${esc(t)}</b> ${esc(d)}</li>`).join('')}</ol>`;
      if (sec.faq) inner += sec.faq.map(([q, a]) => `<h4>${esc(q)}</h4><p class="muted">${esc(a)}</p>`).join('');
      return `<div class="card">${inner}</div>`;
    }).join('');
    if (S.meta) {
      const rows = S.meta.fields.filter((f) => f.group !== 'advanced').map((f) => `<li><b>${esc(f.label)}</b> 默认 <span class="kbd">${f.type === 'bool' ? (f.default ? '开' : '关') : Array.isArray(f.default) ? f.default.join(', ') : f.default}</span>${f.help ? '　' + esc(f.help) : ''}</li>`).join('');
      const sec = document.createElement('div');
      sec.className = 'card';
      sec.innerHTML = `<h3><svg class="ic"><use href="#i-sliders"/></svg>参数速查</h3><ol>${rows}</ol>`;
      root.insertBefore(sec, root.children[1] || null);
    }
    $('version').textContent = `V${m.version}${m.date ? ' · ' + m.date : ''}`;
  }

  // ---------- 操作 ----------
  async function doStart() {
    try {
      const settings = JSON.parse(JSON.stringify(S.settings));
      if (settings.conversion) {
        const ok = await ask('确认自动兑换竹筹', '兑换完竹筹的账号请勿开启自动兑换，会错误花掉银币。\n确定要开启自动兑换竹筹吗？', '开启并开始');
        if (!ok) return;
      }
      $('btnStart').disabled = true;
      const r = await call('/api/start', { settings });
      if (!r.ok) throw new Error(r.error || '启动失败');
      S.rate = 0; S.clicks = 0;
      toast('已开始钓鱼', 'ok');
    } catch (e) {
      toast('无法开始：' + e.message, 'bad', 6000);
    } finally {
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
    try {
      $('btnTest').disabled = true;
      const r = await call('/api/test', { settings: JSON.parse(JSON.stringify(S.settings)) });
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
      S.saved = JSON.stringify(S.settings); S.savedSettings = JSON.parse(JSON.stringify(S.settings)); updateDirty();
      toast('配置已保存', 'ok');
    } catch (e) { toast('保存失败：' + e.message, 'bad'); }
  }
  async function doLoad() {
    try {
      $('btnLoad').disabled = true;
      const r = await call('/api/settings/load', {});
      if (!r.ok) throw new Error(r.error || '读取失败');
      S.settings = r.settings; S.saved = JSON.stringify(r.settings); S.savedSettings = JSON.parse(JSON.stringify(r.settings));
      renderSettings();
      toast('已读取配置文件', 'ok');
    } catch (e) { toast('读取失败：' + e.message, 'bad'); }
    finally { $('btnLoad').disabled = false; }
  }
  async function doReset() {
    if (!(await ask('恢复默认参数', '把所有参数恢复为默认值（不会立即写入配置文件）。', '恢复默认'))) return;
    const r = await call('/api/settings/defaults', {});
    S.settings = r.settings; renderSettings(); updateDirty();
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

  // ---------- 一键扫描模拟器 ----------
  async function doScanEmulators() {
    const btn = $('btnScanEmu');
    const box = $('emuList');
    if (!btn || !box) return;
    try {
      btn.disabled = true;
      const r = await call('/api/emulators');
      const list = (r && r.emulators) || [];
      box.classList.remove('hidden');
      if (!list.length) {
        box.innerHTML = '<div class="emu-empty">未检测到正在运行的 MuMu 或雷电模拟器（请先启动模拟器并开启 ADB）</div>';
        toast('未检测到运行中的 MuMu / 雷电模拟器', 'warn');
        return;
      }
      box.innerHTML = list.map((it, idx) =>
        `<button type="button" class="emu-item" data-idx="${idx}"><span class="emu-tag">${esc(it.type_label)}</span><span class="emu-name">${esc(it.name)}</span><span class="emu-meta">端口 ${it.port}${it.resolution ? ' · ' + esc(it.resolution) : ''}</span></button>`
      ).join('');
      box.querySelectorAll('.emu-item').forEach((el) => {
        el.onclick = () => {
          const it = list[Number(el.dataset.idx)];
          if (!it) return;
          setVal('port', it.port);
          setVal('capture_mode', it.capture_mode);
          toast(`已选择 ${it.type_label}（${it.name}，端口 ${it.port}）`, 'ok');
        };
      });
      toast(`检测到 ${list.length} 个运行中的模拟器，点击即可自动填入`, 'ok');
    } catch (e) {
      toast('扫描模拟器失败：' + e.message, 'bad');
    } finally {
      btn.disabled = false;
    }
  }

  // ---------- 初始化 ----------
  async function init() {
    const showPage = (name) => {
      document.querySelectorAll('.nav-item').forEach((x) => x.classList.toggle('active', x.dataset.page === name));
      document.querySelectorAll('.page').forEach((p) => p.classList.toggle('active', p.id === 'page-' + name));
    };
    document.querySelectorAll('.nav-item').forEach((b) => b.onclick = () => { location.hash = b.dataset.page; showPage(b.dataset.page); });
    const initial = (location.hash || '').replace('#', '');
    if (['dashboard', 'settings', 'manual'].includes(initial)) showPage(initial);
    $('btnStart').onclick = doStart; $('btnStop').onclick = doStop; $('btnTest').onclick = doTest;
    $('btnSave').onclick = doSave; $('btnLoad').onclick = doLoad; $('btnReset').onclick = doReset; $('btnQuit').onclick = doQuit;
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
      catch (e) { const ta = document.createElement('textarea'); ta.value = text; document.body.appendChild(ta); ta.select(); document.execCommand('copy'); ta.remove(); toast('日志已复制', 'ok'); }
    };
    if (!TOKEN) {
      $('statusText').textContent = '无法连接到本地服务';
      $('statusMessage').textContent = '请从程序窗口打开本页面（地址里需要带 t 参数）';
      $('btnStart').disabled = true; $('btnTest').disabled = true; $('btnSave').disabled = true;
      return;
    }
    $('log').innerHTML = '<div class="empty">开始运行后，这里会显示脚本日志</div>';
    try {
      await loadSettingsFromServer(true);
      await renderManual();
    } catch (e) {
      toast('加载失败：' + e.message, 'bad', 8000);
      return;
    }
    await pollState(); await pollLogs();
    S.timers.state = setInterval(pollState, 160);
    S.timers.logs = setInterval(pollLogs, 450);
    S.timers.preview = setInterval(refreshPreview, 130);
  }
  init();
})();
