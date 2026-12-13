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
    btn.disabled = !ready || S.taskStatus === 'running';
    $('genHint').textContent = !S.plan
      ? '先让团队产出方案，再开始生成。'
      : (!S.settings.mediaKey ? '请先在「参数」里填入媒体模型密钥（生图/配音/生视频）。' : '方案已就绪，可以开始生成。');
  }

  // ---------------------------------------------------------------- 对话流
  function welcomeCard() {
    return '<div class="welcome">' +
      '<h3>先描述你的创意，团队会接力完成</h3>' +
      '<p>导演定方向 → 编剧写旁白 → 分镜设计拆镜头 → 抽卡给你多个画面候选 → 音频设计配音色，最后合成成片。</p>' +
      '<ul>' +
      '<li>所有环节都能自己改：右侧调参数、分镜提示词可逐条编辑、抽卡可换方案</li>' +
      '<li>想省事就开「一键生成」：方案一好，自动开始出片</li>' +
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

  function storyboardCard() {
    const scenes = (S.plan && S.plan.scenes) || [];
    if (!scenes.length) return '';
    const cards = scenes.map((s, i) => {
      const variants = s.variants || [];
      const chosen = typeof s.variant === 'number' ? s.variant : 0;
      const prompt = variants.length ? (variants[chosen] || {}).image_prompt || s.image_prompt : s.image_prompt;
      const varHtml = variants.length > 1 ? '<div class="variants">' + variants.map((v, j) =>
        '<button class="variant' + (j === chosen ? ' active' : '') + '" data-scene="' + i + '" data-variant="' + j + '">' + esc(v.label) + '</button>'
      ).join('') + '</div>' : '';
      return '<div class="scene-card' + (variants.length > 1 ? ' sel' : '') + '">' +
        '<div class="scene-top"><span class="scene-no">' + (i + 1) + '</span>' +
        '<span class="scene-shot">' + esc((s.shot || '') + ' · ' + (s.camera || '')) + '</span></div>' +
        (s.narration ? '<div class="scene-narr">' + esc(s.narration) + '</div>' : '') +
        '<textarea class="scene-prompt" data-scene="' + i + '" spellcheck="false">' + esc(prompt) + '</textarea>' +
        varHtml + '</div>';
    }).join('');
    return '<div class="msg bot"><div class="avatar">分</div><div class="bubble">' +
      '<div class="agent-card"><div class="agent-head"><span class="agent-tag">SHOTS</span>' +
      '<span class="agent-title">分镜表 · ' + scenes.length + ' 幕</span>' +
      '<button class="mini" data-rerun="storyboard">重跑</button></div>' +
      '<div class="agent-body" style="padding:10px 12px"><div class="scene-list">' + cards + '</div></div>' +
      '</div></div></div>';
  }

  function flowBar() {
    if (!(S.plan && (S.plan.scenes || []).length) || S.planStatus === 'running') return '';
    const secs = (S.plan.scenes || []).reduce((a, s) => a + (Number(s.duration_seconds) || 5), 0);
    return '<div class="flow-bar"><span>方案就绪：<b>' + S.plan.scenes.length + ' 幕</b> · 约 <b>' +
      Math.round(secs) + ' 秒</b> · ' + esc(S.settings.ratio) + '</span>' +
      '<div class="flow-actions"><button class="btn" data-rerun="all">重新策划</button>' +
      '<button class="btn primary" id="flowGenerate"' + (S.settings.mediaKey ? '' : ' disabled') + '>生成视频 →</button></div></div>';
  }

  function doneCard() {
    if (S.taskStatus !== 'completed' || !S.taskId) return '';
    return '<div class="flow-bar"><span>成片已生成，可在右侧「进度」里播放与下载。</span>' +
      '<div class="flow-actions"><button class="btn primary" id="openVideo">查看成片</button></div></div>';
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
    if (S.plan) html += storyboardCard();
    html += flowBar();
    html += doneCard();
    html += '</div>';
    thread.innerHTML = html;

    thread.querySelectorAll('[data-rerun]').forEach((b) => {
      b.addEventListener('click', () => {
        if (b.dataset.rerun === 'all') startPlan();
        else rerunRole(b.dataset.rerun);
      });
    });
    thread.querySelectorAll('.variant').forEach((b) => {
      b.addEventListener('click', () => {
        const i = Number(b.dataset.scene), j = Number(b.dataset.variant);
        const s = S.plan.scenes[i];
        s.variant = j;
        s.image_prompt = s.variants[j].image_prompt;
        renderThread(false);
      });
    });
    thread.querySelectorAll('.scene-prompt').forEach((ta) => {
      ta.addEventListener('input', () => {
        const i = Number(ta.dataset.scene);
        const s = S.plan.scenes[i];
        s.image_prompt = ta.value;
        if (s.variants && s.variants[s.variant || 0]) s.variants[s.variant || 0].image_prompt = ta.value;
      });
    });
    const fg = $('flowGenerate');
    if (fg) fg.addEventListener('click', startGenerate);
    const ov = $('openVideo');
    if (ov) ov.addEventListener('click', () => { openTab('progress'); showPanel(true); });

    if (scroll || atBottom) thread.scrollTop = thread.scrollHeight;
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
          renderRoles();
          renderThread(true);
          $('mainSub').textContent = '方案已就绪，可逐条修改或直接生成';
          $('taskPill').textContent = '待生成';
          $('taskPill').className = 'pill';
          updatePills();
          if (S.oneClick && S.settings.mediaKey) {
            setTimeout(() => { if (S.planStatus === 'completed' && S.taskStatus !== 'running') startGenerate(); }, 700);
          } else if (S.oneClick && !S.settings.mediaKey) {
            toast('方案已好，填入媒体密钥后即可一键出片', true);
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

  async function startGenerate() {
    if (S.backendOk === false) { toast(OFFLINE_MSG, true); return; }
    if (!S.plan || !(S.plan.scenes || []).length) { toast('请先生成方案', true); return; }
    if (!S.settings.mediaKey) { toast('请先填入媒体模型密钥', true); openTab('setup'); showPanel(true); return; }
    stopTimers();
    S.taskStatus = 'running';
    S.taskId = null;
    openTab('progress'); showPanel(true);
    $('videoBlock').classList.add('hidden');
    $('taskPill').textContent = '生成中';
    $('taskPill').className = 'pill run';
    $('barFill').style.width = '2%';
    $('barPct').textContent = '2%';
    $('barStage').textContent = '提交任务';
    renderTaskStages(-1, '');
    updateGenerateBtn();

    try {
      const res = await fetch('/api/generate', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(generatePayload()),
      });
      const data = await readJson(res, '提交失败');
      S.taskId = data.task_id;
      pollTask();
    } catch (e) {
      S.taskStatus = 'failed';
      updateGenerateBtn();
      toast('提交失败：' + humanError(e), true);
    }
    renderThread(false);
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
    const BUILD = '20261213e';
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
