/* 智绘工坊 · 多角色 AIGC 创作台
 * 左侧：创作团队（导演/编剧/分镜/抽卡/音频）与生成环节
 * 中间：对话流（角色产出 + 分镜 + 抽卡选择）与创意输入
 * 右侧：模型设置（OpenAI 兼容）、创作参数、进度与成片
 */
(function () {
  'use strict';

  const $ = (id) => document.getElementById(id);

  const STAGES = [
    { key: 'SCRIPTING',         label: '载入分镜方案' },
    { key: 'GENERATING_IMAGES', label: '文生图 · 分镜画面' },
    { key: 'GENERATING_AUDIO',  label: '语音合成 · 旁白' },
    { key: 'GENERATING_VIDEOS', label: '图生视频 · 镜头运动' },
    { key: 'COMPOSING',         label: '字幕对齐 · 合成成片' },
  ];

  const ROLE_META = {
    director:     { name: '导演',      tag: 'DIRECTOR',   avatar: '导', desc: '定方向' },
    screenwriter: { name: '编剧',      tag: 'WRITER',     avatar: '编', desc: '写旁白' },
    storyboard:   { name: '分镜设计',  tag: 'STORYBOARD', avatar: '分', desc: '拆镜头' },
    casting:      { name: '抽卡',      tag: 'CASTING',    avatar: '卡', desc: '出候选' },
    audio:        { name: '音频设计',  tag: 'AUDIO',      avatar: '音', desc: '定音色' },
  };

  const STYLE_OPTIONS = [
    { v: 'cinematic', t: '电影感' }, { v: 'anime', t: '动漫' },
    { v: 'realistic', t: '写实' }, { v: 'pixel', t: '像素风' },
    { v: 'watercolor', t: '水彩' },
  ];
  const RATIO_OPTIONS = [
    { v: '16:9', t: '16:9 横屏' }, { v: '9:16', t: '9:16 竖屏' }, { v: '1:1', t: '1:1 方形' },
  ];
  const SUB_OPTIONS = [{ v: 'zh', t: '中文' }, { v: 'none', t: '不要字幕' }];

  const LS = {
    preset: 'aigc.llm.preset', base: 'aigc.llm.base', model: 'aigc.llm.model',
    llmKey: 'aigc.llm.key', mediaKey: 'aigc.media.key',
    style: 'aigc.p.style', ratio: 'aigc.p.ratio', scenes: 'aigc.p.scenes',
    tone: 'aigc.p.tone', voice: 'aigc.p.voice', subtitle: 'aigc.p.subtitle',
    imageModel: 'aigc.m.image', videoModel: 'aigc.m.video',
  };

  const S = {
    config: null,
    topic: '', brief: '',
    plan: null, planId: null, planStatus: 'idle', steps: [], activeRole: '',
    fallback: false,
    taskId: null, taskStatus: 'idle', timer: null, planTimer: null,
    backendOk: null,
    roles: { director: true, screenwriter: true, storyboard: true, casting: true, audio: true },
    oneClick: true,
    stepCount: -1,
    // 生产台：每幕的素材与逐镜状态（session 落盘，换浏览器也能找回）
    sessionId: null,
    shots: { images: {}, candidates: {}, audios: {}, videos: {}, final: null, picked: {} },
    ui: { running: false, stop: false, status: {}, logs: [], lastJobMsg: '' },
    settings: {
      preset: 'siliconflow', base: '', model: '', llmKey: '', mediaKey: '',
      imageModel: '', videoModel: '',
      style: 'cinematic', ratio: '16:9', scenes: 3, tone: 'warm', voice: '', subtitle: 'zh',
    },
  };

  const store = {
    get(k, d) { try { const v = localStorage.getItem(k); return v == null ? d : v; } catch (_) { return d; } },
    set(k, v) { try { localStorage.setItem(k, v); } catch (_) {} },
  };

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }
  function isWechat() { return /MicroMessenger/i.test(navigator.userAgent || ''); }
  function fmtSize(n) {
    n = Number(n) || 0;
    return n >= 1048576 ? (n / 1048576).toFixed(1) + ' MB' : Math.max(1, Math.round(n / 1024)) + ' KB';
  }
  function fmtTime(ts) {
    const n = Number(ts) || 0;
    if (!n) return '';
    const d = new Date(n > 1e12 ? n : n * 1000);
    return isNaN(d.getTime()) ? '' : (d.getMonth() + 1) + '/' + d.getDate() + ' ' +
      String(d.getHours()).padStart(2, '0') + ':' + String(d.getMinutes()).padStart(2, '0');
  }
  function fmtLeft(sec) {
    const n = Math.max(0, Number(sec) || 0);
    if (n <= 0) return '已过期';
    const h = Math.floor(n / 3600);
    const m = Math.ceil((n % 3600) / 60);
    return h > 0 ? ('剩 ' + h + 'h' + (m ? ' ' + m + 'm' : '')) : ('剩 ' + m + 'm');
  }

  let toastTimer = null;
  function toast(msg, isErr) {
    const el = $('toast');
    el.textContent = msg;
    el.className = 'toast' + (isErr ? ' err' : '');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.add('hidden'), 3200);
  }

  // ---------------------------------------------------------------- 请求封装
  // 纯静态环境（只打开了页面、没跑后端）里，POST 接口会返回 text/plain 的
  // "Method Not Allowed"。直接 res.json() 就会抛 "Unexpected token 'M'"，
  // 所以这里先看 content-type，再把状态码翻译成人能看懂的话。
  const OFFLINE_MSG = '当前只有前端页面，没有接口服务：请运行 python start.py 启动，或打开线上地址';

  async function readJson(res, fallbackMsg) {
    const ct = (res.headers.get('content-type') || '').toLowerCase();
    if (ct.includes('json')) {
      let data = null;
      try { data = await res.json(); } catch (_) { data = null; }
      if (!res.ok) {
        const detail = (data && (data.detail || data.message)) || fallbackMsg || ('请求失败（' + res.status + '）');
        throw new Error(detail);
      }
      if (data === null) throw new Error(fallbackMsg || '后端返回了空响应');
      return data;
    }
    const text = (await res.text().catch(() => '')).trim();
    if (res.status === 405) throw new Error(OFFLINE_MSG);
    if (res.status === 404) throw new Error('接口不存在（404）：' + (text.slice(0, 40) || OFFLINE_MSG));
    if (!res.ok) throw new Error(fallbackMsg || ('请求失败（' + res.status + '）' + (text ? '：' + text.slice(0, 60) : '')));
    throw new Error('后端返回的不是 JSON：' + (text.slice(0, 60) || '空响应'));
  }

  // 兜底：任何残留路径抛出的 JSON 解析错误、网关回的 HTML 错误页，都翻成人话
  function humanError(e, fallbackMsg) {
    const raw = String((e && e.message) || e || '');
    if (/Unexpected token|is not valid JSON|Unexpected end of JSON/i.test(raw)) return OFFLINE_MSG;
    if (/^</.test(raw.trim()) || /<!doctype html/i.test(raw)) return OFFLINE_MSG;
    return raw || fallbackMsg || '请求失败';
  }

  async function backendAlive() {
    try {
      const res = await fetch('/health', { cache: 'no-store' });
      if (!res.ok) return false;
      const d = await readJson(res, '健康检查失败');
      return d && d.ok === true;
    } catch (_) {
      return false;
    }
  }

  async function postJson(path, body) {
    const res = await fetch(path, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {}),
    });
    return readJson(res, '请求失败');
  }

  // ---------------------------------------------------------------- 设置读写
  function loadSettings() {
    const s = S.settings;
    s.preset = store.get(LS.preset, 'siliconflow');
    s.base = store.get(LS.base, '');
    s.model = store.get(LS.model, '');
    s.llmKey = store.get(LS.llmKey, '');
    s.mediaKey = store.get(LS.mediaKey, '');
    s.imageModel = store.get(LS.imageModel, '');
    s.videoModel = store.get(LS.videoModel, '');
    s.style = store.get(LS.style, 'cinematic');
    s.ratio = store.get(LS.ratio, '16:9');
    s.scenes = Number(store.get(LS.scenes, '3')) || 3;
    s.tone = store.get(LS.tone, 'warm');
    s.voice = store.get(LS.voice, '');
    s.subtitle = store.get(LS.subtitle, 'zh');
  }

  function saveSetting(key, value) {
    S.settings[key] = value;
    const map = {
      preset: LS.preset, base: LS.base, model: LS.model, llmKey: LS.llmKey,
      mediaKey: LS.mediaKey, imageModel: LS.imageModel, videoModel: LS.videoModel,
      style: LS.style, ratio: LS.ratio, scenes: LS.scenes, voice: LS.voice, subtitle: LS.subtitle,
    };
    if (map[key]) store.set(map[key], String(value));
  }

  function applyPreset(key) {
    const p = (S.config.presets || []).find((x) => x.key === key);
    saveSetting('preset', key);
    if (p && key !== 'custom') {
      saveSetting('base', p.base_url);
      saveSetting('model', p.model);
      $('llmBase').value = p.base_url;
      $('llmModel').value = p.model;
    }
    renderPresets();
    updatePills();
  }

  // ---------------------------------------------------------------- 侧栏
  function renderRoles() {
    const box = $('roleList');
    box.innerHTML = '';
    (S.config.roles || []).forEach((r) => {
      const on = S.roles[r.key] !== false;
      const el = document.createElement('button');
      el.className = 'role-item ' + (on ? 'on' : 'off') + (S.activeRole === r.key && S.planStatus === 'running' ? ' working' : '');
      el.innerHTML = '<span class="role-dot"></span><span class="role-name">' + esc(r.name) + '</span>' +
        '<span class="role-desc">' + esc(r.desc) + '</span>';
      el.title = on ? '点击暂停该角色' : '点击启用该角色';
      el.addEventListener('click', () => {
        S.roles[r.key] = !on;
        renderRoles();
      });
      box.appendChild(el);
    });
  }

  function renderStageList() {
    $('stageList').innerHTML = STAGES.map((s) =>
      '<div class="side-item" data-stage="' + s.key + '"><span class="side-item-icon">○</span>' + esc(s.label) + '</div>'
    ).join('');
    markStages(-1, '');
  }

  function markStages(idx, status) {
    const items = document.querySelectorAll('#stageList .side-item');
    items.forEach((el, i) => {
      el.classList.remove('done', 'active');
      el.querySelector('.side-item-icon').textContent = '○';
      if (i < idx) { el.classList.add('done'); el.querySelector('.side-item-icon').textContent = '●'; }
      else if (i === idx && status === 'running') { el.classList.add('active'); el.querySelector('.side-item-icon').textContent = '◐'; }
    });
  }

  // ---------------------------------------------------------------- 右侧面板
  function renderPresets() {
    const box = $('presetChips');
    box.innerHTML = (S.config.presets || []).map((p) =>
      '<button class="chip' + (S.settings.preset === p.key ? ' active' : '') + '" data-preset="' + p.key + '">' + esc(p.label) + '</button>'
    ).join('');
    box.querySelectorAll('[data-preset]').forEach((b) => {
      b.addEventListener('click', () => applyPreset(b.dataset.preset));
    });
  }

  function renderChips(el, options, current, onPick) {
    el.innerHTML = options.map((o) =>
      '<button class="chip' + (current === o.v ? ' active' : '') + '" data-v="' + o.v + '">' + esc(o.t) + '</button>'
    ).join('');
    el.querySelectorAll('[data-v]').forEach((b) => {
      b.addEventListener('click', () => onPick(b.dataset.v));
    });
  }

  function renderParamChips() {
    renderChips($('styleChips'), STYLE_OPTIONS, S.settings.style, (v) => {
      saveSetting('style', v); renderParamChips();
    });
    renderChips($('ratioChips'), RATIO_OPTIONS, S.settings.ratio, (v) => {
      saveSetting('ratio', v); renderParamChips();
    });
    renderChips($('subtitleChips'), SUB_OPTIONS, S.settings.subtitle, (v) => {
      saveSetting('subtitle', v); renderParamChips();
    });
    $('sceneRange').value = S.settings.scenes;
    $('sceneValue').textContent = S.settings.scenes;
  }

  function renderVoices() {
    const sel = $('voiceSelect');
    const voices = S.config.voices || [];
    sel.innerHTML = voices.map((v) => '<option value="' + esc(v.id) + '">' + esc(v.label) + '</option>').join('');
    if (S.settings.voice && voices.some((v) => v.id === S.settings.voice)) sel.value = S.settings.voice;
    else if (voices[0]) S.settings.voice = voices[0].id;
  }

  function updatePills() {
    const s = S.settings;
    const llmReady = Boolean(s.base && s.model && (s.llmKey || s.mediaKey));
    const llmPill = $('llmPill');
    llmPill.textContent = llmReady ? '已配置' : '内置模板';
    llmPill.className = 'pill' + (llmReady ? ' ok' : '');

    const mediaReady = Boolean(s.mediaKey);
    const mp = $('mediaPill');
    mp.textContent = mediaReady ? '已配置' : '未配置';
    mp.className = 'pill' + (mediaReady ? ' ok' : ' warn');

    $('modelStatus').textContent = llmReady
      ? ((S.config.presets || []).find((p) => p.key === s.preset) || {}).label + ' · ' + s.model
      : '策划模型未配置（内置模板）';
    updateGenerateBtn();
  }

  function updateGenerateBtn() {
    const ready = Boolean(S.plan && (S.plan.scenes || []).length) && Boolean(S.settings.mediaKey);
    const btn = $('btnGenerate');
    if (!btn) return;
    btn.disabled = !ready || S.ui.running;
    btn.textContent = S.ui.running ? '生成中…' : '全部生成';
    const hint = $('genHint');
    if (hint) {
      hint.textContent = !S.plan
        ? '先让团队产出方案，再开始生成。'
        : (!S.settings.mediaKey
          ? '请先在「参数」里填入媒体模型密钥（生图/配音/生视频）。'
          : '也可以在生产台里逐幕生成、抽卡选图、只重做某一步。');
    }
  }

  // ---------------------------------------------------------------- 对话流
  function welcomeCard() {
    return '<div class="welcome">' +
      '<h3>先描述你的创意，团队会接力完成</h3>' +
      '<p>导演定方向 → 编剧写旁白 → 分镜设计拆镜头 → 抽卡给你多个画面候选 → 音频设计配音色。</p>' +
      '<ul>' +
      '<li>方案出来后进入<b>生产台</b>：每一幕的画面、配音、镜头都单独生成、单独重做</li>' +
      '<li>提示词、旁白、时长都能直接改；抽卡可一次出多张，你挑一张当首帧</li>' +
      '<li>跑的过程有阶段轨道和实时日志，随时可以只补失败的那一步</li>' +
      '<li>国外模型可用于策划层（OpenAI / Gemini / DeepSeek），生图生视频仍走硅基流动</li>' +
      '</ul></div>';
  }

  function agentCard(entry) {
    const meta = ROLE_META[entry.role] || { name: entry.role, tag: 'AGENT', avatar: 'A' };
    const rerun = S.planStatus !== 'running' && S.settings.base && S.settings.model
      ? '<button class="mini" data-rerun="' + entry.role + '">重跑</button>' : '';
    return '<div class="msg bot"><div class="avatar">' + meta.avatar + '</div><div class="bubble">' +
      '<div class="agent-card"><div class="agent-head">' +
      '<span class="agent-tag">' + meta.tag + '</span>' +
      '<span class="agent-title">' + esc(entry.title) + '</span>' + rerun +
      '</div><div class="agent-body">' + esc(entry.text) + '</div></div></div></div>';
  }

  // ---------------------------------------------------------------- 生产台（逐镜可控）
  const STEPS = ['image', 'audio', 'video'];

  function sceneAt(i) { return (S.plan && S.plan.scenes ? S.plan.scenes[i] : null); }
  function asset(kind, idx) { return ((S.shots[kind] || {})[String(idx)]) || null; }
  function candsOf(idx) { return ((S.shots.candidates || {})[String(idx)]) || []; }

  function clock(ts) {
    const d = new Date(ts || Date.now());
    return [d.getHours(), d.getMinutes(), d.getSeconds()].map((n) => String(n).padStart(2, '0')).join(':');
  }

  function logLine(text, kind) {
    S.ui.logs.push({ t: Date.now(), text: String(text || ''), kind: kind || '' });
    if (S.ui.logs.length > 80) S.ui.logs.shift();
    paintLog();
  }

  function paintLog() {
    const el = $('prodLog');
    if (!el) return;
    el.innerHTML = S.ui.logs.map((l) =>
      '<div class="log-line ' + l.kind + '"><span class="log-t">' + clock(l.t) + '</span>' +
      '<span class="log-x">' + esc(l.text) + '</span></div>').join('') ||
      '<div class="log-line"><span class="log-x" style="color:#6f7893">还没有动作。每一幕的生成、抽卡、换图、合成都会记在这里。</span></div>';
    el.scrollTop = el.scrollHeight;
    const n = $('plogN');
    if (n) n.textContent = S.ui.logs.length ? S.ui.logs.length + ' 条' : '';
  }

  function setCell(idx, kind, status, note) {
    S.ui.status[idx + ':' + kind] = status || '';
    const cell = document.querySelector('#shot-' + idx + ' [data-kind="' + kind + '"]');
    if (!cell) return;
    cell.classList.remove('st-running', 'st-ok', 'st-err');
    if (status) cell.classList.add('st-' + status);
    const badge = cell.querySelector('.st');
    if (badge) badge.textContent = note || ({ running: '生成中…', ok: '已就绪', err: '失败' })[status] || '未生成';
  }

  function paintImage(idx) {
    const th = document.querySelector('#shot-' + idx + ' [data-kind="image"] .thumb');
    if (!th) return;
    const a = asset('images', idx);
    th.innerHTML = a
      ? '<img src="' + a.url + '?t=' + a.t + '" alt="第 ' + idx + ' 幕画面" loading="lazy">'
      : '<div class="ph">用下面的提示词生成首帧</div>';
  }

  function paintAudio(idx) {
    const box = document.querySelector('#shot-' + idx + ' [data-kind="audio"] .media');
    if (!box) return;
    const a = asset('audios', idx);
    box.innerHTML = a
      ? '<audio controls preload="none" src="' + a.url + '?t=' + a.t + '"></audio>' +
        (a.duration ? '<span class="dur">' + Number(a.duration).toFixed(1) + 's</span>' : '')
      : '<div class="ph">尚未配音</div>';
  }

  function paintVideo(idx) {
    const box = document.querySelector('#shot-' + idx + ' [data-kind="video"] .media');
    if (!box) return;
    const v = asset('videos', idx);
    box.innerHTML = v
      ? '<video controls preload="metadata" playsinline src="' + v.url + '?t=' + v.t + '"></video>'
      : '<div class="ph">以首帧为起点生成运镜</div>';
  }

  function paintCands(idx) {
    const shot = $('shot-' + idx);
    if (!shot) return;
    const old = shot.querySelector('.cands');
    if (old) old.remove();
    const list = candsOf(idx);
    if (!list.length) return;
    const picked = Number((S.shots.picked || {})[String(idx)] || 0);
    const html = '<div class="cands"><span class="cands-label">抽卡候选 · 点一张设为首帧</span>' +
      list.map((c) => '<button class="cand' + (picked === c.k ? ' on' : '') + '" data-act="pick" data-k="' + c.k + '">' +
        '<img src="' + c.url + '?t=' + c.t + '" alt="候选 ' + (c.k + 1) + '" loading="lazy">' +
        '<span class="cand-k">' + (c.k + 1) + '</span></button>').join('') + '</div>';
    shot.insertAdjacentHTML('beforeend', html);
  }

  function railHtml() {
    const scenes = (S.plan && S.plan.scenes) || [];
    const n = scenes.length;
    const done = (kind) => scenes.filter((_, i) => asset(kind, i + 1)).length;
    const nodes = [
      ['plan', '方案', n ? n + ' 幕' : '待策划', n > 0],
      ['image', '画面', done('images') + '/' + n, n > 0 && done('images') === n],
      ['audio', '配音', done('audios') + '/' + n, n > 0 && done('audios') === n],
      ['video', '镜头', done('videos') + '/' + n, n > 0 && done('videos') === n],
      ['compose', '成片', S.shots.final ? '已合成' : '未合成', Boolean(S.shots.final)],
    ];
    return nodes.map((x, i) =>
      '<div class="rail-node' + (x[3] ? ' ok' : '') + '" data-node="' + x[0] + '">' +
      '<span class="rail-dot"></span><b>' + x[1] + '</b><span class="rail-val">' + x[2] + '</span></div>' +
      (i < nodes.length - 1 ? '<span class="rail-sep"></span>' : '')).join('');
  }

  function paintRail() {
    const el = $('boardRail');
    if (el) el.innerHTML = railHtml();
  }

  function voiceOptions(current) {
    const voices = (S.config && S.config.voices) || [];
    const cur = current || S.settings.voice || (voices[0] || {}).id || '';
    return voices.map((v) => '<option value="' + esc(v.id) + '"' + (v.id === cur ? ' selected' : '') + '>' +
      esc(v.label) + '</option>').join('');
  }

  function setProgress(done, total, text) {
    const pct = total ? Math.round((done / total) * 100) : 0;
    const fill = $('barFill'); if (fill) fill.style.width = pct + '%';
    const pp = $('barPct'); if (pp) pp.textContent = pct + '%';
    const bs = $('barStage'); if (bs) bs.textContent = text || '尚未开始';
    const live = $('barLive');
    if (live) {
      const t = live.querySelector('.bl-t');
      if (t) t.textContent = text || '等待开始';
      live.classList.toggle('run', !!S.ui.running);
    }
    const pill = $('taskPill');
    if (pill) {
      const doneAll = total > 0 && done >= total;
      pill.textContent = doneAll ? '已完成' : (done > 0 || S.ui.running ? '生成中' : '待生成');
      pill.className = 'pill' + (doneAll ? ' ok' : (done > 0 || S.ui.running ? ' run' : ''));
    }
  }

  function paintBar() {
    const bar = $('boardBar');
    if (!bar) { paintBoardProgress(); return; }
    const scenes = (S.plan && S.plan.scenes) || [];
    const n = scenes.length;
    const vids = scenes.filter((_, i) => asset('videos', i + 1)).length;
    const secs = scenes.reduce((a, s, i) => a + Number((asset('audios', i + 1) || {}).duration || s.duration_seconds || 5), 0);
    bar.innerHTML =
      '<span class="bar-info">' + n + ' 幕 · 预计 <b>' + Math.round(secs) + ' 秒</b> · ' +
      esc(S.settings.ratio) + ' · 镜头 ' + vids + '/' + n + '</span>' +
      '<span class="bar-live' + (S.ui.running ? ' run' : '') + '" id="barLive"><i></i>' +
      '<span class="bl-t">' + esc(S.ui.stageNote || (S.shots.final ? '成片已合成' : '等待开始')) + '</span></span>' +
      '<div class="bar-ops">' +
      (S.ui.running
        ? '<button class="btn" data-act="stop">暂停</button>'
        : '<button class="btn primary" data-act="run-all"' + (n ? '' : ' disabled') + '>全部生成</button>') +
      '<button class="btn" data-act="compose"' + (n && vids === n ? '' : ' disabled') + '>合成成片</button>' +
      '</div>';
    paintBoardProgress();
  }

  function paintBoardProgress() {
    const scenes = (S.plan && S.plan.scenes) || [];
    const n = scenes.length;
    if (!n) return;
    const steps = ['images', 'audios', 'videos'];
    let done = 0;
    scenes.forEach((_, i) => steps.forEach((k) => { if (asset(k, i + 1)) done += 1; }));
    const total = n * 3;
    const stage = S.ui.stageNote || (S.shots.final ? '成片已合成' : '等待开始');
    setProgress(done, total, stage);
    // 右侧「生成进度」的五个节点也跟着走，不再是死的
    const full = (k) => scenes.every((_, i) => asset(k, i + 1));
    let stepIdx = 0;
    if (full('images')) stepIdx = 1;
    if (full('audios')) stepIdx = 2;
    if (full('videos')) stepIdx = 3;
    if (S.shots.final) stepIdx = 5;
    renderTaskStages(stepIdx, S.ui.running && stepIdx < 5 ? 'running' : '');
  }

  function imageCell(idx, s, img, drawable) {
    return '<div class="cell" data-kind="image">' +
      '<div class="cell-head"><b>画面</b><span class="st">未生成</span></div>' +
      '<div class="thumb">' + (img
        ? '<img src="' + img.url + '?t=' + img.t + '" alt="" loading="lazy">'
        : '<div class="ph">用下面的提示词生成首帧</div>') + '</div>' +
      '<textarea class="fld" data-f="image_prompt" rows="3" spellcheck="false" placeholder="画面提示词（英文更稳）">' +
      esc(s.image_prompt || '') + '</textarea>' +
      '<div class="cell-ops"><button class="mini go" data-act="image">生成画面</button>' +
      (drawable ? '<button class="mini" data-act="draw">抽 ' + (s.variants || []).length + ' 张</button>' : '') + '</div>' +
      '</div>';
  }

  function audioCell(idx, s, aud) {
    return '<div class="cell" data-kind="audio">' +
      '<div class="cell-head"><b>配音</b><span class="st">未生成</span></div>' +
      '<textarea class="fld" data-f="narration" rows="3" spellcheck="false" placeholder="这一幕的旁白文案">' +
      esc(s.narration || '') + '</textarea>' +
      '<div class="media">' + (aud
        ? '<audio controls preload="none" src="' + aud.url + '?t=' + aud.t + '"></audio>' +
          (aud.duration ? '<span class="dur">' + Number(aud.duration).toFixed(1) + 's</span>' : '')
        : '<div class="ph">尚未配音</div>') + '</div>' +
      '<div class="cell-ops"><button class="mini go" data-act="audio">合成旁白</button>' +
      '<select class="vsel" data-f="voice" title="这一幕的音色">' + voiceOptions(s.voice) + '</select></div>' +
      '</div>';
  }

  function videoCell(idx, s, vid) {
    return '<div class="cell" data-kind="video">' +
      '<div class="cell-head"><b>镜头</b><span class="st">未生成</span></div>' +
      '<div class="media">' + (vid
        ? '<video controls preload="metadata" playsinline src="' + vid.url + '?t=' + vid.t + '"></video>'
        : '<div class="ph">以首帧为起点生成运镜</div>') + '</div>' +
      '<textarea class="fld" data-f="motion_prompt" rows="3" spellcheck="false" placeholder="运镜与动作（英文）">' +
      esc(s.motion_prompt || '') + '</textarea>' +
      '<div class="cell-ops"><button class="mini go" data-act="video">生成镜头</button></div>' +
      '</div>';
  }

  function shotHtml(s, i) {
    const idx = i + 1;
    const img = asset('images', idx);
    const aud = asset('audios', idx);
    const vid = asset('videos', idx);
    const drawable = (s.variants || []).length > 1;
    return '<article class="shot" id="shot-' + idx + '" data-i="' + i + '">' +
      '<header class="shot-head">' +
      '<span class="shot-no">' + String(idx).padStart(2, '0') + '</span>' +
      '<label class="shot-dur"><input data-f="duration_seconds" type="number" min="1" max="15" step="1" value="' +
      (Number(s.duration_seconds) || 5) + '"><span>秒</span></label>' +
      (s.shot || s.camera ? '<span class="shot-tag">' + esc((s.shot || '') + (s.camera ? ' · ' + s.camera : '')) + '</span>' : '') +
      '</header>' +
      '<div class="cells">' + imageCell(idx, s, img, drawable) + audioCell(idx, s, aud) + videoCell(idx, s, vid) + '</div>' +
      '</article>';
  }

  function productionBoard() {
    const scenes = (S.plan && S.plan.scenes) || [];
    if (!scenes.length) return '';
    return '<div class="board" id="board">' +
      '<div class="board-top">' +
      '<div class="rail" id="boardRail">' + railHtml() + '</div>' +
      '<div class="board-bar" id="boardBar"></div>' +
      '</div>' +
      '<div class="shots">' + scenes.map((s, i) => shotHtml(s, i)).join('') + '</div>' +
      '<div class="plog-wrap">' +
      '<div class="plog-head"><b>过程日志</b><span class="plog-n" id="plogN"></span>' +
      '<button class="plog-clear" data-act="clear-log">清空</button></div>' +
      '<div class="prod-log" id="prodLog"></div>' +
      '</div>' +
      '</div>';
  }

  function renderThread(scroll) {
    const thread = $('thread');
    const atBottom = thread.scrollHeight - thread.scrollTop - thread.clientHeight < 120;
    let html = '<div class="thread-inner">';
    if (!S.topic) html += welcomeCard();
    if (S.topic) {
      html += '<div class="msg user"><div class="avatar">你</div><div class="bubble"><div class="user-bubble">' + esc(S.brief) + '</div></div></div>';
    }
    if (S.planStatus === 'running') {
      const meta = ROLE_META[S.activeRole] || {};
      html += '<div class="msg bot"><div class="avatar">✦</div><div class="bubble"><div class="thinking">' +
        '<span class="dots"><i></i><i></i><i></i></span>' + esc(meta.name || '团队') + ' 正在工作…</div></div></div>';
    }
    (S.steps || []).forEach((e) => { html += agentCard(e); });
    if (S.plan) html += productionBoard();
    html += '</div>';
    thread.innerHTML = html;

    thread.querySelectorAll('[data-rerun]').forEach((b) => {
      b.addEventListener('click', () => {
        if (b.dataset.rerun === 'all') startPlan();
        else rerunRole(b.dataset.rerun);
      });
    });

    if (S.plan) {
      paintBar();
      (S.plan.scenes || []).forEach((_, i) => {
        const idx = i + 1;
        STEPS.forEach((k) => {
          const st = S.ui.status[idx + ':' + k];
          if (st) setCell(idx, k, st);
        });
        paintImage(idx); paintAudio(idx); paintVideo(idx); paintCands(idx);
      });
      paintLog();
      thread.querySelectorAll('.fld').forEach(autoGrow);
      const board = $('board');
      if (board) {
        board.addEventListener('click', onBoardClick);
        board.addEventListener('input', onBoardInput);
        board.addEventListener('change', onBoardInput);
      }
    }

    if (scroll || atBottom) thread.scrollTop = thread.scrollHeight;
  }

  // ---------------------------------------------------------------- 生产台交互
  function autoGrow(el) {
    if (!el) return;
    el.style.height = 'auto';
    el.style.height = Math.min(180, Math.max(60, el.scrollHeight + 2)) + 'px';
  }

  function onBoardInput(ev) {
    const f = ev.target.closest('[data-f]');
    if (!f) return;
    if (f.tagName === 'TEXTAREA') autoGrow(f);
    const shot = f.closest('.shot');
    if (!shot) return;
    const s = sceneAt(Number(shot.dataset.i));
    if (!s) return;
    const key = f.dataset.f;
    s[key] = key === 'duration_seconds' ? Number(f.value) || 5 : f.value;
    if (key === 'narration' || key === 'duration_seconds') paintBar();
  }

  function onBoardClick(ev) {
    const b = ev.target.closest('[data-act]');
    if (!b) return;
    const act = b.dataset.act;
    if (act === 'run-all') { runAll(); return; }
    if (act === 'clear-log') { S.ui.logs = []; paintLog(); return; }
    if (act === 'stop') { S.ui.stop = true; logLine('已请求暂停，当前这一步完成后停下', 'warn'); return; }
    if (act === 'compose') { composeFinal(false); return; }
    const shot = b.closest('.shot');
    if (!shot) return;
    const i = Number(shot.dataset.i);
    if (act === 'image') genImage(i, 1);
    else if (act === 'draw') genImage(i, 0);
    else if (act === 'audio') genAudio(i, true);
    else if (act === 'video') genVideo(i);
    else if (act === 'pick') pickCand(i, Number(b.dataset.k));
  }

  function mediaKey() { return S.settings.mediaKey || ''; }

  function needKey() {
    if (!mediaKey()) {
      toast('请先在「参数」里填入媒体密钥（pk 或 sk 开头）', true);
      openTab('setup'); showPanel(true);
      return false;
    }
    return true;
  }

  async function ensureSession(fresh) {
    if (S.sessionId && !fresh) return S.sessionId;
    const d = await postJson('/api/session', {
      topic: S.topic || '', style: S.settings.style, ratio: S.settings.ratio,
    });
    S.sessionId = d.session_id;
    S.shots = { images: {}, candidates: {}, audios: {}, videos: {}, final: null, picked: {} };
    return S.sessionId;
  }

  async function reloadSession() {
    if (!S.sessionId) return;
    try {
      const res = await fetch('/api/session/' + encodeURIComponent(S.sessionId), { cache: 'no-store' });
      const d = await readJson(res, '读取素材失败');
      S.shots = {
        images: d.images || {}, candidates: d.candidates || {},
        audios: d.audios || {}, videos: d.videos || {}, final: d.final || null,
        picked: d.picked || {},
      };
    } catch (_) { /* 保持内存状态 */ }
  }

  async function genImage(i, count) {
    if (!needKey()) return false;
    try { await ensureSession(); } catch (e) { toast('创建会话失败：' + humanError(e), true); return false; }
    const idx = i + 1;
    const s = sceneAt(i);
    if (!s) return false;
    if (!(s.image_prompt || '').trim()) { toast('第 ' + idx + ' 幕还没有画面提示词', true); return false; }
    const all = (s.variants || []).map((v) => v.image_prompt).filter(Boolean);
    const prompts = (count === 0 || count > 1) ? (count === 0 ? all : all.slice(0, count)) : null;
    S.ui.stageNote = '第 ' + idx + ' 幕 · 生成画面';
    setCell(idx, 'image', 'running', count > 1 ? '抽 ' + (prompts || []).length + ' 张…' : '生成中…');
    paintBar();
    try {
      const d = await postJson('/api/shot/image', {
        session_id: S.sessionId, index: idx, api_key: mediaKey(),
        prompt: s.image_prompt, prompts: prompts,
        ratio: S.settings.ratio, style: S.settings.style,
        model: S.settings.imageModel || '',
      });
      S.shots.images[String(idx)] = d.image;
      S.shots.candidates[String(idx)] = d.candidates || [];
      S.shots.picked[String(idx)] = 0;
      paintImage(idx); paintCands(idx); paintRail(); paintBar();
      setCell(idx, 'image', 'ok', '已就绪');
      logLine('第 ' + idx + ' 幕画面完成' + (count > 1 ? '（' + (d.candidates || []).length + ' 个候选）' : ''));
      return true;
    } catch (e) {
      setCell(idx, 'image', 'err', '失败');
      logLine('第 ' + idx + ' 幕画面失败：' + humanError(e), 'err');
      toast('第 ' + idx + ' 幕画面失败：' + humanError(e), true);
      return false;
    }
  }

  async function pickCand(i, k) {
    const idx = i + 1;
    try {
      const d = await postJson('/api/shot/pick', { session_id: S.sessionId, index: idx, k: k });
      S.shots.images[String(idx)] = d.image;
      S.shots.picked[String(idx)] = k;
      paintImage(idx); paintCands(idx);
      logLine('第 ' + idx + ' 幕已选用候选 ' + (k + 1));
    } catch (e) {
      toast('选图失败：' + humanError(e), true);
    }
  }

  async function genAudio(i, manual) {
    if (!needKey()) return false;
    try { await ensureSession(); } catch (e) { toast('创建会话失败：' + humanError(e), true); return false; }
    const idx = i + 1;
    const s = sceneAt(i);
    if (!s) return false;
    if (!(s.narration || '').trim()) {
      if (manual) toast('第 ' + idx + ' 幕没有旁白文案', true);
      return false;
    }
    S.ui.stageNote = '第 ' + idx + ' 幕 · 合成旁白';
    setCell(idx, 'audio', 'running', '合成中…');
    paintBar();
    try {
      const d = await postJson('/api/shot/audio', {
        session_id: S.sessionId, index: idx, api_key: mediaKey(),
        text: s.narration, voice: s.voice || S.settings.voice || '', model: '',
      });
      S.shots.audios[String(idx)] = d.audio;
      if (d.duration) s.duration_seconds = Number(d.duration);
      paintAudio(idx); paintRail(); paintBar();
      setCell(idx, 'audio', 'ok', '已就绪');
      logLine('第 ' + idx + ' 幕旁白完成（' + Number(d.duration || 0).toFixed(1) + 's）');
      return true;
    } catch (e) {
      setCell(idx, 'audio', 'err', '失败');
      logLine('第 ' + idx + ' 幕旁白失败：' + humanError(e), 'err');
      toast('第 ' + idx + ' 幕旁白失败：' + humanError(e), true);
      return false;
    }
  }

  async function genVideo(i) {
    if (!needKey()) return false;
    try { await ensureSession(); } catch (e) { toast('创建会话失败：' + humanError(e), true); return false; }
    const idx = i + 1;
    const s = sceneAt(i);
    if (!s) return false;
    if (!asset('images', idx)) { toast('先给第 ' + idx + ' 幕生成画面，再生成镜头', true); return false; }
    S.ui.stageNote = '第 ' + idx + ' 幕 · 生成镜头';
    setCell(idx, 'video', 'running', '提交中…');
    paintBar();
    try {
      const d = await postJson('/api/shot/video', {
        session_id: S.sessionId, index: idx, api_key: mediaKey(),
        prompt: s.motion_prompt || '', ratio: S.settings.ratio, style: S.settings.style,
        model: S.settings.videoModel || '',
      });
      logLine('第 ' + idx + ' 幕镜头已提交，等待厂商出片…');
      return await pollJob(d.job_id, idx);
    } catch (e) {
      setCell(idx, 'video', 'err', '失败');
      logLine('第 ' + idx + ' 幕镜头提交失败：' + humanError(e), 'err');
      toast('第 ' + idx + ' 幕镜头失败：' + humanError(e), true);
      return false;
    }
  }

  function pollJob(jobId, idx) {
    return new Promise((resolve) => {
      const tick = async () => {
        try {
          const res = await fetch('/api/job/' + encodeURIComponent(jobId), { cache: 'no-store' });
          const j = await readJson(res, '查询失败');
          if (j.status === 'running') {
            const msg = j.message || '';
            setCell(idx, 'video', 'running', msg ? msg.replace(/第 \d+\/\d+ 段/, '镜头') : '生成中…');
            if (msg && msg !== S.ui.lastJobMsg) { S.ui.lastJobMsg = msg; logLine('第 ' + idx + ' 幕：' + msg); }
            return setTimeout(tick, 3000);
          }
          if (j.status === 'completed') {
            S.shots.videos[String(idx)] = { url: j.url, t: Date.now(), duration: j.duration };
            paintVideo(idx); paintRail(); paintBar();
            setCell(idx, 'video', 'ok', '已就绪');
            logLine('第 ' + idx + ' 幕镜头完成（' + Number(j.duration || 5).toFixed(1) + 's）', 'ok');
            return resolve(true);
          }
          setCell(idx, 'video', 'err', '失败');
          logLine('第 ' + idx + ' 幕镜头失败：' + (j.error || '未知原因'), 'err');
          toast('第 ' + idx + ' 幕镜头失败：' + (j.error || '未知原因'), true);
          resolve(false);
        } catch (e) {
          setTimeout(tick, 3000);
        }
      };
      tick();
    });
  }

  async function runAll() {
    if (S.backendOk === false) { toast(OFFLINE_MSG, true); return; }
    if (!S.plan || !(S.plan.scenes || []).length) { toast('请先让团队产出方案', true); return; }
    if (!needKey()) return;
    if (S.ui.running) return;
    S.ui.running = true; S.ui.stop = false; S.ui.lastJobMsg = '';
    paintBar();
    openTab('progress'); showPanel(true);
    S.ui.stageNote = '按幕推进中';
    logLine('开始按幕推进：画面 → 配音 → 镜头');
    const scenes = S.plan.scenes;
    for (let i = 0; i < scenes.length; i++) {
      if (S.ui.stop) { logLine('已暂停；可继续或单独重做某一步', 'warn'); break; }
      const idx = i + 1;
      if (!asset('images', idx) && !(await genImage(i, 1))) { S.ui.stop = true; break; }
      if (!asset('audios', idx)) await genAudio(i, false);
      if (!asset('videos', idx) && !(await genVideo(i))) { S.ui.stop = true; break; }
    }
    const allVideos = scenes.every((_, i) => asset('videos', i + 1));
    if (!S.ui.stop && allVideos) {
      logLine('全部镜头就绪，开始合成');
      await composeFinal(true);
    }
    S.ui.running = false;
    paintBar();
  }

  async function composeFinal(auto) {
    if (!S.sessionId) { toast('还没有可合成的素材', true); return; }
    const scenes = (S.plan && S.plan.scenes) || [];
    const missing = scenes.map((_, i) => i + 1).filter((idx) => !asset('videos', idx));
    if (missing.length) { toast('第 ' + missing.join('、') + ' 幕还没有镜头', true); return; }
    S.ui.stageNote = '合成成片';
    paintBar();
    logLine('合成中：对齐字幕与时长…');
    try {
      const d = await postJson('/api/compose', {
        session_id: S.sessionId, ratio: S.settings.ratio, subtitle: S.settings.subtitle,
        tone: S.settings.tone, api_key: mediaKey(),
        scenes: scenes.map((s, i) => ({
          index: i + 1, narration: s.narration || '',
          image_prompt: '', motion_prompt: '',
          duration_seconds: Number(s.duration_seconds) || 5,
        })),
      });
      S.shots.final = { url: d.url, t: Date.now() };
      showFinal(d.url, d.duration);
      paintRail(); paintBar();
      logLine('成片合成完成（' + d.duration + 's）', 'ok');
      toast(auto ? '成片已生成，可在右侧播放' : '合成完成');
      loadGallery();
    } catch (e) {
      logLine('合成失败：' + humanError(e), 'err');
      toast('合成失败：' + humanError(e), true);
    }
  }

  function showFinal(url, duration) {
    $('player').src = url;
    $('videoBlock').classList.remove('hidden');
    $('videoSpec').textContent = (duration ? duration + ' 秒 · ' : '') + 'H.264 · 含字幕与 AI 标识';
    const dl = $('downloadBtn');
    if (isWechat()) {
      dl.href = url; dl.removeAttribute('download'); dl.setAttribute('target', '_blank');
      dl.textContent = '打开视频 ↓';
      $('wechatTip').hidden = false;
    } else {
      dl.href = url; dl.setAttribute('download', 'aigc-' + (S.sessionId || 'video') + '.mp4');
      dl.removeAttribute('target');
      dl.textContent = '下载成片 ↓';
      $('wechatTip').hidden = true;
    }
  }

  // ---------------------------------------------------------------- 方案生成
  function planPayload() {
    const s = S.settings;
    return {
      topic: S.brief.slice(0, 300),
      brief: S.brief,
      purpose: 'brand',
      style: s.style,
      ratio: s.ratio,
      scenes: s.scenes,
      tone: s.tone,
      subtitle: s.subtitle,
      voice: s.voice,
      api_key: s.mediaKey,
      llm: { preset: s.preset, base_url: s.base, model: s.model, api_key: s.llmKey },
      roles: Object.keys(S.roles).filter((k) => S.roles[k]),
    };
  }

  async function startPlan() {
    if (!S.brief.trim()) { toast('先写一句创意描述', true); return; }
    if (S.backendOk === false) { toast(OFFLINE_MSG, true); return; }
    stopTimers();
    S.topic = S.brief.trim();
    S.plan = null; S.planId = null; S.planStatus = 'running'; S.steps = [];
    S.activeRole = 'director'; S.stepCount = -1;
    S.taskId = null; S.taskStatus = 'idle'; S.fallback = false;
    // 新创意 = 新生产台：素材、日志、逐镜状态全部重置
    S.sessionId = null;
    S.shots = { images: {}, candidates: {}, audios: {}, videos: {}, final: null, picked: {} };
    S.ui = { running: false, stop: false, status: {}, logs: [], lastJobMsg: '' };
    $('player').removeAttribute('src');
    $('player').load && $('player').load();
    $('projectTitle').textContent = S.topic.slice(0, 22) + (S.topic.length > 22 ? '…' : '');
    $('mainSub').textContent = '团队正在接力策划…';
    $('videoBlock').classList.add('hidden');
    $('taskPill').textContent = '规划中';
    $('taskPill').className = 'pill run';
    markStages(-1, '');
    $('barFill').style.width = '0%';
    $('barPct').textContent = '0%';
    $('barStage').textContent = '策划中';
    renderRoles();
    renderThread(true);

    try {
      const res = await fetch('/api/plan', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(planPayload()),
      });
      const data = await readJson(res, '方案提交失败');
      S.planId = data.plan_id;
      S.fallback = Boolean(data.fallback);
      if (S.fallback) toast('未配置策划模型，使用内置模板生成方案');
      pollPlan();
    } catch (e) {
      S.planStatus = 'failed';
      renderRoles();
      renderThread(false);
      toast('方案生成失败：' + humanError(e), true);
    }
  }

  function pollPlan() {
    if (!S.planId) return;
    (async () => {
      try {
        const res = await fetch('/api/plan/' + encodeURIComponent(S.planId), { cache: 'no-store' });
        const d = await readJson(res, '方案查询失败');
        S.steps = d.steps || [];
        S.activeRole = d.active_role || '';
        if (d.status === 'completed') {
          S.planStatus = 'completed';
          S.plan = d.plan;
          S.stepCount = S.steps.length;
          // 新方案 = 新会话目录：素材从零开始，避免上一份方案的图混进来
          try { await ensureSession(true); } catch (_) {}
          renderRoles();
          renderThread(true);
          $('mainSub').textContent = '方案已就绪：可逐幕生成，也可一键跑完';
          $('taskPill').textContent = '待生成';
          $('taskPill').className = 'pill';
          updatePills();
          if (S.oneClick && S.settings.mediaKey) {
            setTimeout(() => { if (S.planStatus === 'completed' && !S.ui.running) runAll(); }, 700);
          } else if (S.oneClick && !S.settings.mediaKey) {
            toast('方案已好，填入媒体密钥后即可逐幕出片', true);
          }
          return;
        }
        if (d.status === 'failed') {
          S.planStatus = 'failed';
          renderRoles();
          renderThread(false);
          toast('策划失败：' + (d.error || '未知错误'), true);
          return;
        }
        // 仍在运行：只在步骤数变化时重绘，避免打断输入
        if (S.steps.length !== S.stepCount) {
          S.stepCount = S.steps.length;
          renderThread(true);
        } else {
          const meta = ROLE_META[S.activeRole];
          $('barStage').textContent = meta ? meta.name + ' 正在工作' : '策划中';
        }
        renderRoles();
      } catch (e) {
        // 网络抖动继续轮询
      }
      S.planTimer = setTimeout(pollPlan, 900);
    })();
  }

  async function rerunRole(role) {
    if (!S.plan) return;
    if (!S.settings.base || !S.settings.model) { toast('请先在右侧配置策划模型', true); return; }
    toast('正在重跑 ' + (ROLE_META[role] || {}).name + '…');
    try {
      const res = await fetch('/api/agent', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          role, topic: S.topic, brief: S.brief, purpose: 'brand',
          style: S.settings.style, ratio: S.settings.ratio, scenes: S.settings.scenes,
          tone: S.settings.tone, plan: S.plan,
          api_key: S.settings.mediaKey,
          llm: { preset: S.settings.preset, base_url: S.settings.base, model: S.settings.model, api_key: S.settings.llmKey },
        }),
      });
      const data = await readJson(res, '重跑失败');
      S.plan = data.plan;
      // 用最新 plan 刷新对应的 trace 条目
      const idx = S.steps.findIndex((x) => x.role === role);
      if (idx >= 0) S.steps[idx] = data.entry; else S.steps.push(data.entry);
      renderThread(true);
      toast((ROLE_META[role] || {}).name + ' 已更新');
    } catch (e) {
      toast('重跑失败：' + humanError(e), true);
    }
  }

  // ---------------------------------------------------------------- 生成
  function generatePayload() {
    const s = S.settings;
    const scenes = (S.plan.scenes || []).map((x, i) => ({
      index: i + 1,
      narration: x.narration || '',
      image_prompt: x.image_prompt || '',
      motion_prompt: x.motion_prompt || '',
      duration_seconds: Number(x.duration_seconds) || 5,
    }));
    return {
      topic: S.topic, brief: S.brief, purpose: 'brand',
      style: s.style, ratio: s.ratio, scenes: s.scenes,
      tone: s.tone, bgm: 'none', subtitle: s.subtitle, voice: s.voice,
      scenes_data: scenes,
      image_model: s.imageModel || '', video_model: s.videoModel || '',
      api_key: s.mediaKey,
    };
  }

  // 「开始生成」现在统一走生产台：逐幕可看、可暂停、可单独重做
  async function startGenerate() {
    return runAll();
  }

  function renderTaskStages(idx, status) {
    $('taskStages').innerHTML = STAGES.map((s, i) =>
      '<div class="task-stage' + (i < idx ? ' done' : (i === idx && status === 'running' ? ' active' : '')) + '">' +
      '<span class="dot"></span>' + esc(s.label) + '</div>'
    ).join('');
  }

  function pollTask() {
    if (!S.taskId) return;
    (async () => {
      try {
        const res = await fetch('/api/task/' + encodeURIComponent(S.taskId), { cache: 'no-store' });
        const t = await readJson(res, '查询失败');
        const idx = typeof t.stage_index === 'number' ? t.stage_index : 0;
        const pct = t.status === 'completed' ? 100 : Math.min(99, 3 + (t.progress || 0) * 0.96);
        $('barFill').style.width = pct + '%';
        $('barPct').textContent = Math.round(pct) + '%';
        $('barStage').textContent = t.message || '生成中…';
        renderTaskStages(idx, t.status === 'running' ? 'running' : '');
        markStages(idx, t.status === 'running' ? 'running' : '');

        if (t.status === 'completed') {
          S.taskStatus = 'completed';
          $('taskPill').textContent = '已完成';
          $('taskPill').className = 'pill ok';
          markStages(STAGES.length, 'done');
          showVideo(S.taskId);
          loadGallery();
          updateGenerateBtn();
          renderThread(true);
          return;
        }
        if (t.status === 'failed') {
          S.taskStatus = 'failed';
          $('taskPill').textContent = '失败';
          $('taskPill').className = 'pill warn';
          $('barStage').textContent = (t.error_stage ? '[' + t.error_stage + '] ' : '') + (t.error || '生成失败');
          toast('生成失败：' + (t.error || '请稍后重试'), true);
          updateGenerateBtn();
          return;
        }
        updateGenerateBtn();
      } catch (e) {
        // 继续轮询
      }
      S.timer = setTimeout(pollTask, 1800);
    })();
  }

  function showVideo(taskId) {
    const src = '/api/media/' + encodeURIComponent(taskId);
    $('player').src = src;
    $('videoBlock').classList.remove('hidden');
    $('videoSpec').textContent = '真实生成 · H.264 · 含字幕与 AI 标识';
    const dl = $('downloadBtn');
    if (isWechat()) {
      dl.href = src; dl.removeAttribute('download'); dl.setAttribute('target', '_blank');
      dl.textContent = '打开视频 ↓';
      $('wechatTip').hidden = false;
    } else {
      dl.href = src; dl.setAttribute('download', 'aigc-' + taskId + '.mp4'); dl.removeAttribute('target');
      dl.textContent = '下载成片 ↓';
      $('wechatTip').hidden = true;
    }
  }

  function stopTimers() {
    if (S.timer) { clearTimeout(S.timer); S.timer = null; }
    if (S.planTimer) { clearTimeout(S.planTimer); S.planTimer = null; }
    S.planStatus = S.planStatus === 'running' ? 'idle' : S.planStatus;
  }

  // ---------------------------------------------------------------- 作品库
  async function loadGallery() {
    const list = $('galleryList');
    if (!list) return;
    const btn = $('galleryRefresh');
    if (btn) btn.disabled = true;
    try {
      const res = await fetch('/api/gallery', { cache: 'no-store' });
      const data = await readJson(res, '作品加载失败');
      const items = data.items || [];
      $('galleryCount').textContent = items.length ? String(items.length) : '';
      if (!items.length) { list.innerHTML = '<span class="empty">暂无成片，生成后会出现在这里</span>'; return; }
      list.innerHTML = items.map((it) => {
        const expired = !!it.expired;
        const name = 'aigc-' + it.task_id;
        const link = isWechat()
          ? '<a href="' + it.url + '" target="_blank" rel="noopener">打开</a>'
          : '<a href="' + it.url + '" download="' + name + '.mp4">下载</a>';
        return '<div class="gallery-item' + (expired ? ' is-expired' : '') + '">' +
          '<video src="' + it.url + '" controls playsinline preload="metadata"></video>' +
          '<div class="gallery-foot"><span>' + fmtTime(it.created_at) + ' · ' + fmtSize(it.size) + '</span>' +
          '<b class="' + (expired ? 'low' : '') + '">' + (expired ? '已过期' : fmtLeft(it.remaining_seconds)) + '</b>' +
          '</div><div class="gallery-foot">' + (expired ? '<span>已过期</span>' : link) + '</div></div>';
      }).join('');
    } catch (e) {
      list.innerHTML = '<span class="empty">' +
        (S.backendOk === false ? '后端未运行，作品库不可用' : '作品加载失败') + '</span>';
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  // ---------------------------------------------------------------- 面板/标签
  function openTab(name) {
    document.querySelectorAll('.panel-tab').forEach((b) => b.classList.toggle('active', b.dataset.tab === name));
    $('tabSetup').classList.toggle('hidden', name !== 'setup');
    $('tabProgress').classList.toggle('hidden', name !== 'progress');
  }

  function showPanel(on) {
    $('sidePanel').classList.toggle('open', on);
    $('panelMask').classList.toggle('show', on);
  }

  // ---------------------------------------------------------------- 初始化
  async function boot() {
    loadSettings();
    const BUILD = '20261215a';
    const bt = $('buildTag');
    if (bt) bt.textContent = 'v' + BUILD;
    const online = await backendAlive();
    S.backendOk = online;
    try {
      const res = await fetch('/api/config', { cache: 'no-store' });
      S.config = await readJson(res, '配置读取失败');
    } catch (e) {
      S.config = { presets: [], roles: [], voices: [] };
    }

    // 面板初始值
    $('llmBase').value = S.settings.base;
    $('llmModel').value = S.settings.model;
    $('llmKey').value = S.settings.llmKey;
    $('mediaKey').value = S.settings.mediaKey;
    const dm = (S.config.default_models || {});
    $('imageModel').value = S.settings.imageModel || dm.image || '';
    $('videoModel').value = S.settings.videoModel || dm.video || '';
    $('oneClick').checked = S.oneClick;

    renderPresets();
    renderRoles();
    renderStageList();
    renderParamChips();
    renderVoices();
    renderTaskStages(-1, '');
    updatePills();
    renderThread(true);

    // 没有后端（只打开了页面 / 静态部署）时说清楚，别让用户点了才看见报错
    if (!online) {
      $('mainSub').textContent = '后端未运行 · 当前只是页面，无法生成';
      $('taskPill').textContent = '离线';
      $('taskPill').className = 'pill low';
      const list = $('galleryList');
      if (list) list.innerHTML = '<span class="empty">后端未运行，作品库不可用</span>';
      setTimeout(() => toast(OFFLINE_MSG, true), 400);
    } else {
      loadGallery();
    }

    // 模型设置
    $('presetChips').addEventListener('click', () => updatePills());
    $('llmBase').addEventListener('input', (e) => { saveSetting('base', e.target.value.trim()); updatePills(); });
    $('llmModel').addEventListener('input', (e) => { saveSetting('model', e.target.value.trim()); updatePills(); });
    $('llmKey').addEventListener('input', (e) => { saveSetting('llmKey', e.target.value.trim()); updatePills(); });
    $('mediaKey').addEventListener('input', (e) => {
      let v = e.target.value;
      try { v = v.normalize('NFKC'); } catch (_) {}
      v = v.replace(/[\uFF0D\u2014\u2013\u2212]/g, '-').replace(/\s+/g, '');
      saveSetting('mediaKey', v); updatePills();
    });
    $('imageModel').addEventListener('input', (e) => saveSetting('imageModel', e.target.value.trim()));
    $('videoModel').addEventListener('input', (e) => saveSetting('videoModel', e.target.value.trim()));

    const toggleShow = (input, btn) => {
      btn.addEventListener('click', () => {
        const show = input.type === 'password';
        input.type = show ? 'text' : 'password';
        btn.textContent = show ? '隐藏' : '显示';
      });
    };
    toggleShow($('llmKey'), $('llmKeyShow'));
    toggleShow($('mediaKey'), $('mediaKeyShow'));

    // 参数
    $('sceneRange').addEventListener('input', (e) => {
      saveSetting('scenes', Number(e.target.value));
      $('sceneValue').textContent = e.target.value;
    });
    $('voiceSelect').addEventListener('change', (e) => saveSetting('voice', e.target.value));

    // 一键生成
    $('oneClick').addEventListener('change', (e) => {
      S.oneClick = e.target.checked;
      toast(S.oneClick ? '已开启一键生成：方案完成自动出片' : '已关闭一键生成：方案完成后需手动确认');
    });

    // 标签页 / 面板
    document.querySelectorAll('.panel-tab').forEach((b) => {
      b.addEventListener('click', () => openTab(b.dataset.tab));
    });
    $('btnPanel').addEventListener('click', () => showPanel(!$('sidePanel').classList.contains('open')));
    $('panelClose').addEventListener('click', () => showPanel(false));
    $('panelMask').addEventListener('click', () => showPanel(false));

    // 移动端侧栏
    $('sideOpen').addEventListener('click', () => { $('sideBar').classList.add('open'); $('sideMask').classList.add('show'); });
    $('sideClose').addEventListener('click', () => { $('sideBar').classList.remove('open'); $('sideMask').classList.remove('show'); });
    $('sideMask').addEventListener('click', () => { $('sideBar').classList.remove('open'); $('sideMask').classList.remove('show'); });

    // 新建
    $('newProject').addEventListener('click', () => {
      stopTimers();
      S.topic = ''; S.brief = ''; S.plan = null; S.steps = []; S.planStatus = 'idle';
      S.taskId = null; S.taskStatus = 'idle';
      $('brief').value = '';
      $('projectTitle').textContent = '未命名创作';
      $('mainSub').textContent = '描述创意，让导演、编剧、分镜、抽卡、音频一起把它做成视频';
      $('videoBlock').classList.add('hidden');
      $('taskPill').textContent = '待机'; $('taskPill').className = 'pill';
      $('barFill').style.width = '0%'; $('barPct').textContent = '0%'; $('barStage').textContent = '尚未开始';
      markStages(-1, '');
      renderThread(true);
      updateGenerateBtn();
    });

    // 输入
    const brief = $('brief');
    brief.addEventListener('input', () => {
      S.brief = brief.value;
      $('charCount').textContent = brief.value.length + ' / 600 · Enter 发送，Shift + Enter 换行';
      $('sendBtn').disabled = !brief.value.trim();
      brief.style.height = 'auto';
      brief.style.height = Math.min(160, brief.scrollHeight) + 'px';
    });
    brief.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        if (brief.value.trim()) startPlan();
      }
    });
    $('sendBtn').addEventListener('click', () => startPlan());
    $('sendBtn').disabled = true;
    document.querySelectorAll('.tag-btn').forEach((b) => {
      b.addEventListener('click', () => {
        brief.value = b.dataset.fill;
        brief.dispatchEvent(new Event('input'));
        brief.focus();
      });
    });

    $('btnGenerate').addEventListener('click', startGenerate);
    $('openGallery').addEventListener('click', () => { openTab('progress'); showPanel(true); loadGallery(); });
    $('galleryRefresh').addEventListener('click', loadGallery);
  }

  document.addEventListener('DOMContentLoaded', boot);
})();
