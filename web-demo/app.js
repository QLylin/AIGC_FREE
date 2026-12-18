/* 智绘工坊 · AI 视频创作台
 * 左侧：创作团队（导演/编剧/分镜/抽卡/音频）与生成环节
 * 中间：对话流 + 生产台（逐幕可操控：首帧/尾帧/运镜/种子/旁白/镜头/延长）
 * 右侧：模型设置、创作与成片参数、进度与成片
 *
 * 这一版的三个重点：
 * 1. 可操控：每一幕的每一项参数都能改，改完只重做那一步；
 * 2. 看得见：轨道计数、当前动作、逐格状态、过程日志、批量任务；
 * 3. 不降质：参数原样透传，合成能流拷贝就不重编码。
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

  const RATIO_OPTIONS = [
    { v: '16:9', t: '16:9' }, { v: '9:16', t: '9:16' }, { v: '1:1', t: '1:1' },
    { v: '4:3', t: '4:3' }, { v: '3:4', t: '3:4' },
  ];
  const SUB_OPTIONS = [{ v: 'bottom', t: '底部' }, { v: 'middle', t: '居中' }, { v: 'top', t: '顶部' }, { v: 'none', t: '不烧字幕' }];
  const RES_OPTIONS = [{ v: '720p', t: '720p' }, { v: '1080p', t: '1080p' }];
  const TRANS_OPTIONS = [{ v: 'cut', t: '硬切' }, { v: 'fade', t: '淡化' }];
  const IMG_MODE_OPTIONS = [
    { v: 'auto', t: '自动' }, { v: 'ref', t: '仅参考图' },
    { v: 'text', t: '仅提示词' }, { v: 'both', t: '双通道对比' },
  ];
  const DUR_STEPS = [3, 5, 8, 10];

  const LS = {
    preset: 'aigc.llm.preset', base: 'aigc.llm.base', model: 'aigc.llm.model',
    llmKey: 'aigc.llm.key', mediaKey: 'aigc.media.key',
    style: 'aigc.p.style', ratio: 'aigc.p.ratio', scenes: 'aigc.p.scenes',
    tone: 'aigc.p.tone', voice: 'aigc.p.voice', subtitle: 'aigc.p.subtitle',
    cast: 'aigc.p.cast',
    imageModel: 'aigc.m.image', videoModel: 'aigc.m.video', ttsModel: 'aigc.m.tts',
    resolution: 'aigc.p.res', subPos: 'aigc.p.subpos', subSize: 'aigc.p.subsize',
    subStyle: 'aigc.p.substyle',
    labelOn: 'aigc.p.label', transition: 'aigc.p.transition', fitAudio: 'aigc.p.fit',
    bgmVolume: 'aigc.p.bgmvol', cleanExport: 'aigc.p.clean', stylePrefix: 'aigc.p.styleprefix',
    oneClick: 'aigc.p.oneclick',
    speed: 'aigc.p.speed', duck: 'aigc.p.duck', voiceVol: 'aigc.p.voicevol',
    subBi: 'aigc.p.subbi', lang: 'aigc.p.lang',
    introTitle: 'aigc.p.introTitle', introSub: 'aigc.p.introSub', outroText: 'aigc.p.outroText',
    imageMode: 'aigc.p.imgmode',
  };

  const S = {
    config: null,
    topic: '', brief: '',
    projectTitle: '', projectJustCreated: false,  // 自定义创作名 / 新建后尚未生成的空白项目
    plan: null, planId: null, planStatus: 'idle', steps: [], activeRole: '',
    fallback: false,
    taskId: null, taskStatus: 'idle', timer: null, planTimer: null, planT0: 0,
    backendOk: null,
    cloudProjectId: null, cloudProjectPromise: null,  // 当前登录用户的云端项目
    roles: { director: true, screenwriter: true, storyboard: true, casting: true, audio: true },
    oneClick: true,
    stepCount: -1,
    sessionId: null,
    shots: { images: {}, candidates: {}, audios: {}, videos: {}, endframes: {}, refs: {},
             parts: {}, final: null, finalClean: null, picked: {}, srt: null, meta: {} },
    ui: { running: false, stop: false, status: {}, logs: [], lastJobMsg: '',
          stageNote: '', advOpen: {}, saveTimer: null },
    rolesLib: [], roleAssets: [], sb: { topic: '', scenes: [], busy: false, rewriteIdx: 0 },
    mode: 'topic', script: null, scriptText: '', scriptBusy: false,
    qc: { busy: false, data: null },
    audioLib: { bgm: [], sfx: [] }, sfxSel: 'ding', langLines: null, langTarget: 'en',
    settings: {
      preset: 'siliconflow', base: '', model: '', llmKey: '', mediaKey: '',
      imageModel: '', videoModel: '', ttsModel: '',
      style: 'cinematic', ratio: '16:9', scenes: 3, tone: 'warm', voice: '', cast: [],
      subtitle: 'bottom', subSize: 1, subStyle: 'classic', resolution: '720p', labelOn: true,
      transition: 'cut', fitAudio: true, bgmVolume: 0.22, cleanExport: true, stylePrefix: true,
      speed: 1, duck: true, voiceVolume: 1, subBilingual: false, langTarget: 'en',
      introTitle: '', introSub: '', outroText: '', rememberKeys: false,
    },
  };

  const store = {
    get(k, d) { try { const v = localStorage.getItem(k); return v == null ? d : v; } catch (_) { return d; } },
    set(k, v) { try { localStorage.setItem(k, v); } catch (_) {} },
    bool(k, d) { const v = store.get(k, d ? '1' : '0'); return v === '1' || v === 'true'; },
  };
  // 模型密钥默认只存 sessionStorage（关闭标签页即失效）；用户显式勾选「记住」才持久化
  function getKey(k) {
    try {
      const s = sessionStorage.getItem(k);
      if (s != null) return s;
      const l = localStorage.getItem(k);
      if (l != null && store.bool('aigc.p.rememberKeys', false)) return l;
      if (l != null) {
        try { sessionStorage.setItem(k, l); localStorage.removeItem(k); } catch (_) {}
        return l;
      }
    } catch (_) {}
    return '';
  }
  function setKey(k, v) {
    const val = String(v == null ? '' : v);
    try { sessionStorage.setItem(k, val); } catch (_) {}
    try {
      if (store.bool('aigc.p.rememberKeys', false)) localStorage.setItem(k, val);
      else localStorage.removeItem(k);
    } catch (_) {}
  }
  function clearStoredKeys() {
    [LS.llmKey, LS.mediaKey].forEach((k) => {
      try { sessionStorage.removeItem(k); } catch (_) {}
      try { localStorage.removeItem(k); } catch (_) {}
    });
  }
  S.projectTitle = String(store.get('aigc.project.title', '') || '').slice(0, 40);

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
  function clock(ts) {
    const d = new Date(ts || Date.now());
    return [d.getHours(), d.getMinutes(), d.getSeconds()].map((n) => String(n).padStart(2, '0')).join(':');
  }

  let toastTimer = null;
  function toast(msg, isErr) {
    const el = $('toast');
    el.textContent = msg;
    el.className = 'toast' + (isErr ? ' err' : '');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.add('hidden'), 3600);
  }

  // ---------------------------------------------------------------- 创作命名（点标题改名，回车/失焦保存）
  function projectTitleText() {
    return (S.projectTitle || '').trim() || (S.topic || '').trim() || (S.brief || '').trim().slice(0, 22) || '未命名创作';
  }
  function syncProjectTitle() {
    const el = $('projectTitle');
    if (!el) return;
    const full = projectTitleText();
    el.textContent = full.length > 22 ? full.slice(0, 22) + '…' : full;
    el.title = '点击给这次创作起个名字（当前：' + full + '）';
  }
  function openTitleEdit() {
    const b = $('projectTitle'), input = $('projectTitleEdit');
    if (!b || !input) return;
    const full = projectTitleText();
    input.value = full === '未命名创作' ? '' : full;
    b.classList.add('hidden');
    input.classList.remove('hidden');
    input.focus();
    input.select();
  }
  async function commitTitleEdit(save) {
    const b = $('projectTitle'), input = $('projectTitleEdit');
    if (!b || !input || input.classList.contains('hidden')) return;
    const raw = save ? input.value.trim().slice(0, 40) : S.projectTitle;
    input.classList.add('hidden');
    b.classList.remove('hidden');
    S.projectTitle = raw;
    store.set('aigc.project.title', raw);
    syncProjectTitle();
    if (!save) return;
    if (cloudOn()) {
      try {
        await ensureCloudProject();
        cloudSyncProject();
        await loadGallery();
      } catch (e) { logLine('创作名云端保存失败：' + humanError(e), 'err'); }
    }
    toast(raw ? '已改名为「' + raw + '」' : '已恢复自动命名');
  }

  // ---------------------------------------------------------------- 请求封装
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
    if (res.status === 404) throw new Error('接口不存在（404）：' + (text.slice(0, 40) || OFFLINE_MSG) + '（服务可能刚更新正在重启，请稍后重试）');
    if (!res.ok) throw new Error(fallbackMsg || ('请求失败（' + res.status + '）' + (text ? '：' + text.slice(0, 60) : '')));
    throw new Error('后端返回的不是 JSON：' + (text.slice(0, 60) || '空响应'));
  }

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
    } catch (_) { return false; }
  }

  // 资产库归属：线上用当前登录账号 uid，本机开发/未登录回落 local；画布页也从 localStorage 读同一个值
  function ownerId() {
    try {
      const u = window.Cloud && Cloud.user && Cloud.user();
      if (u && u.id) return String(u.id);
    } catch (_) { /* 忽略 */ }
    return store.get('aigc.owner', 'local') || 'local';
  }
  function libAutoOn() { return store.bool('aigc.assets.auto', true); }
  function apiHeaders(extra) {
    return Object.assign({
      'X-Owner-Id': ownerId(),
      'X-Lib-Autosave': libAutoOn() ? '1' : '0',
    }, extra || {});
  }

  // 网关/沙箱刚重启或发布切换中，接口可能短暂返回纯文本 404/502/503（不是后端的 JSON 错误），自动退避重试
  function isTransientRes(res) {
    if (!res || !(res.status === 404 || res.status === 502 || res.status === 503 || res.status === 504)) return false;
    const ct = (res.headers.get('content-type') || '').toLowerCase();
    return !ct.includes('json');
  }
  let authResyncBusy = false;
  async function apiFetch(path, opts, retries) {
    const left = retries == null ? 2 : retries;
    let res = null, lastErr = null, resynced = false;
    for (let i = 0; i <= left; i++) {
      try {
        res = await fetch(path, opts);
        lastErr = null;
      } catch (e) {
        res = null; lastErr = e;
      }
      if (res && res.status === 401 && !resynced && !authResyncBusy && window.Cloud && window.Cloud.resyncBackend) {
        resynced = true;
        authResyncBusy = true;
        try {
          const ok = await window.Cloud.resyncBackend();
          authResyncBusy = false;
          if (ok) { i -= 1; continue; }
        } catch (_) { authResyncBusy = false; }
      }
      if (res && !isTransientRes(res)) return res;
      if (res && res.body && res.body.cancel) { try { res.body.cancel(); } catch (_) {} }
      if (i < left) await new Promise((r) => setTimeout(r, 500 * (i + 1)));
    }
    if (res) return res;
    throw lastErr || new Error('网络请求失败');
  }

  async function postJson(path, body) {
    const res = await apiFetch(path, {
      method: 'POST', headers: apiHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify(body || {}),
    }, 1);
    return readJson(res, '请求失败');
  }

  async function getJson(path) {
    const res = await apiFetch(path, { cache: 'no-store', headers: apiHeaders() }, 3);
    return readJson(res, '读取失败');
  }

  // ---------------------------------------------------------------- 设置读写
  function loadSettings() {
    const s = S.settings;
    s.preset = store.get(LS.preset, 'siliconflow');
    s.base = store.get(LS.base, '');
    s.model = store.get(LS.model, '');
    s.llmKey = getKey(LS.llmKey);
    s.mediaKey = getKey(LS.mediaKey);
    s.rememberKeys = store.bool('aigc.p.rememberKeys', false);
    s.imageModel = store.get(LS.imageModel, '');
    s.videoModel = store.get(LS.videoModel, '');
    s.ttsModel = store.get(LS.ttsModel, '');
    s.style = store.get(LS.style, 'cinematic');
    s.ratio = store.get(LS.ratio, '16:9');
    s.scenes = Number(store.get(LS.scenes, '3')) || 3;
    s.tone = store.get(LS.tone, 'warm');
    s.voice = store.get(LS.voice, '');
    try {
      const rawCast = JSON.parse(store.get(LS.cast, '[]') || '[]');
      s.cast = Array.isArray(rawCast)
        ? rawCast.filter((c) => c && typeof c === 'object').slice(0, 4).map((c) => ({ name: String(c.name || '').slice(0, 12), voice: String(c.voice || '') }))
        : [];
    } catch (_) { s.cast = []; }
    s.subtitle = store.get(LS.subtitle, 'bottom');
    s.resolution = store.get(LS.resolution, '720p');
    s.subSize = Number(store.get(LS.subSize, '1')) || 1;
    s.subStyle = store.get(LS.subStyle, 'classic') || 'classic';
    s.labelOn = store.bool(LS.labelOn, true);
    s.transition = store.get(LS.transition, 'cut');
    s.fitAudio = store.bool(LS.fitAudio, true);
    s.bgmVolume = Number(store.get(LS.bgmVolume, '0.22')) || 0.22;
    s.cleanExport = store.bool(LS.cleanExport, true);
    s.stylePrefix = store.bool(LS.stylePrefix, true);
    s.speed = Number(store.get(LS.speed, '1')) || 1;
    s.duck = store.bool(LS.duck, true);
    const vvRaw = store.get(LS.voiceVol, '1');
    s.voiceVolume = Math.max(0, Math.min(2, Number(vvRaw) || 0));
    if (vvRaw === '' || !Number.isFinite(Number(vvRaw))) s.voiceVolume = 1;
    s.subBilingual = store.bool(LS.subBi, false);
    s.langTarget = store.get(LS.lang, 'en') || 'en';
    s.introTitle = String(store.get(LS.introTitle, '') || '').slice(0, 40);
    s.introSub = String(store.get(LS.introSub, '') || '').slice(0, 60);
    s.outroText = String(store.get(LS.outroText, '') || '').slice(0, 80);
    s.imageMode = String(store.get(LS.imageMode, 'auto') || 'auto');
    if (!IMG_MODE_OPTIONS.some((x) => x.v === s.imageMode)) s.imageMode = 'auto';
    S.langTarget = s.langTarget;
    S.oneClick = store.bool(LS.oneClick, true);
  }

  function saveSetting(key, value) {
    S.settings[key] = value;
    if (key === 'cast') { store.set(LS.cast, JSON.stringify(value || [])); return; }
    if (key === 'llmKey') { setKey(LS.llmKey, value); return; }
    if (key === 'mediaKey') { setKey(LS.mediaKey, value); return; }
    if (key === 'rememberKeys') { store.set('aigc.p.rememberKeys', value ? '1' : '0'); return; }
    const map = {
      preset: LS.preset, base: LS.base, model: LS.model,
      imageModel: LS.imageModel, videoModel: LS.videoModel,
      ttsModel: LS.ttsModel,
      style: LS.style, ratio: LS.ratio, scenes: LS.scenes, voice: LS.voice,
      subtitle: LS.subtitle, resolution: LS.resolution, subSize: LS.subSize, subStyle: LS.subStyle,
      labelOn: LS.labelOn, transition: LS.transition, fitAudio: LS.fitAudio,
      bgmVolume: LS.bgmVolume, cleanExport: LS.cleanExport, stylePrefix: LS.stylePrefix,
      speed: LS.speed, duck: LS.duck, voiceVolume: LS.voiceVol, subBilingual: LS.subBi, langTarget: LS.lang,
      introTitle: LS.introTitle, introSub: LS.introSub, outroText: LS.outroText,
      imageMode: LS.imageMode,
    };
    if (map[key]) store.set(map[key], typeof value === 'boolean' ? (value ? '1' : '0') : String(value));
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
      el.addEventListener('click', () => { S.roles[r.key] = !on; renderRoles(); });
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
    document.querySelectorAll('#stageList .side-item').forEach((el, i) => {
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
    box.querySelectorAll('[data-preset]').forEach((b) => b.addEventListener('click', () => applyPreset(b.dataset.preset)));
  }

  // 每类模型的可选清单：后端下发，输入框用 datalist 兼顾「下拉选」与「自己填」。
  // 留空交给后端默认；不填密钥时后端自动用免费档。
  function renderModelLists() {
    const opts = (S.config && S.config.model_options) || {};
    const FALLBACK = {
      llmModelList: ['Qwen/Qwen3-8B', 'deepseek-ai/DeepSeek-V3', 'Qwen/Qwen2.5-7B-Instruct', 'gpt-4o-mini', '内置模板（免费）'],
      imageModelList: ['Kwai-Kolors/Kolors', 'Qwen/Qwen-Image', 'black-forest-labs/FLUX.1-schnell', 'stability-ai/stable-diffusion-3.5-large', '本地免费模型'],
      videoModelList: ['MiniMaxAI/MiniMax-H3', 'Wan-AI/Wan2.2-I2V-A14B', 'KlingAI/Kling-V1.6', 'MiniMaxAI/MiniMax-H2', '本地免费模型'],
      ttsModelList: ['FunAudioLLM/CosyVoice2-0.5B', 'FunAudioLLM/CosyVoice-300M', '本地免费模型'],
    };
    const map = { llmModelList: 'llm', imageModelList: 'image', videoModelList: 'video', ttsModelList: 'tts' };
    Object.keys(map).forEach((id) => {
      const el = $(id);
      if (!el) return;
      const list = opts[map[id]] || FALLBACK[id] || [];
      el.innerHTML = list.map((m) => '<option value="' + esc(String(m)) + '"></option>').join('');
    });
  }

  function renderChips(el, options, current, onPick) {
    if (!el) return;
    el.innerHTML = options.map((o) =>
      '<button class="chip' + (current === o.v ? ' active' : '') + '" data-v="' + o.v + '">' + esc(o.t) + '</button>'
    ).join('');
    el.querySelectorAll('[data-v]').forEach((b) => b.addEventListener('click', () => onPick(b.dataset.v)));
  }

  function renderParamChips() {
    const styles = (S.config.styles || []).map((x) => ({ v: x.v, t: x.t }));
    renderChips($('styleChips'), styles.length ? styles : [{ v: 'cinematic', t: '电影感' }],
      S.settings.style, (v) => { saveSetting('style', v); renderParamChips(); syncSceneDefaults(); });
    renderChips($('ratioChips'), RATIO_OPTIONS, S.settings.ratio, (v) => {
      saveSetting('ratio', v); renderParamChips(); toast('画幅已改为 ' + v + '，重出的镜头才会按新画幅');
    });
    renderChips($('resChips'), RES_OPTIONS, S.settings.resolution, (v) => { saveSetting('resolution', v); renderParamChips(); });
    renderChips($('subtitleChips'), SUB_OPTIONS, S.settings.subtitle, (v) => { saveSetting('subtitle', v); renderParamChips(); });
    const themes = ((S.config && S.config.subtitle_themes) || []).map((x) => ({ v: x.v, t: x.t }));
    renderChips($('subThemeChips'), themes.length ? themes : [{ v: 'classic', t: '经典白字' }],
      S.settings.subStyle, (v) => { saveSetting('subStyle', v); renderParamChips(); toast('字幕样式：' + ((themes.find((x) => x.v === v) || {}).t || v) + '（重新合成成片生效）'); });
    renderChips($('transChips'), TRANS_OPTIONS, S.settings.transition, (v) => { saveSetting('transition', v); renderParamChips(); });
    const imEl = $('imgModeChips');
    if (imEl) renderChips(imEl, IMG_MODE_OPTIONS, S.settings.imageMode || 'auto', (v) => {
      saveSetting('imageMode', v); renderParamChips();
      toast(v === 'both' ? '双通道对比：出两组候选（约双倍消耗），可在候选卡上挑一张' : '生图通道已切换：' + ((IMG_MODE_OPTIONS.find((x) => x.v === v) || {}).t || v));
    });
    $('sceneRange').value = S.settings.scenes;
    $('sceneValue').textContent = S.settings.scenes;
    $('labelOn').checked = !!S.settings.labelOn;
    $('fitAudio').checked = !!S.settings.fitAudio;
    $('cleanExport').checked = !!S.settings.cleanExport;
    $('stylePrefix').checked = !!S.settings.stylePrefix;
    $('bgmVolume').value = String(Math.round(S.settings.bgmVolume * 100));
    $('bgmVolumeVal').textContent = Math.round(S.settings.bgmVolume * 100) + '%';
    $('subSize').value = String(S.settings.subSize);
    $('subSizeVal').textContent = S.settings.subSize.toFixed(1) + '×';
    const dk = $('duckOn'); if (dk) dk.checked = S.settings.duck !== false;
    const it = $('introTitle'); if (it) it.value = S.settings.introTitle || '';
    const isub = $('introSub'); if (isub) isub.value = S.settings.introSub || '';
    const ot = $('outroText'); if (ot) ot.value = S.settings.outroText || '';
    const vv = $('voiceVol');
    if (vv) {
      vv.value = String(Math.round((Number(S.settings.voiceVolume) || 0) * 100));
      const lab = $('voiceVolVal'); if (lab) lab.textContent = vv.value + '%';
    }
    const bi = $('subBi'); if (bi) bi.checked = !!S.settings.subBilingual;
    const vs = $('voiceSpeed'); if (vs) vs.value = String(Number(S.settings.speed) || 1);
    const lt = $('langTarget'); if (lt) lt.value = S.settings.langTarget || 'en';
  }

  function renderVoices() {
    const sel = $('voiceSelect');
    const voices = S.config.voices || [];
    sel.innerHTML = voices.map((v) => '<option value="' + esc(v.id) + '">' + esc(v.label) + '</option>').join('');
    if (S.settings.voice && voices.some((v) => v.id === S.settings.voice)) sel.value = S.settings.voice;
    else if (voices[0]) S.settings.voice = voices[0].id;
    const rv = $('roleVoice');
    if (rv) {
      const cur = rv.value;
      rv.innerHTML = voices.map((v) => '<option value="' + esc(v.id) + '">' + esc(v.label) + '</option>').join('');
      if (cur && voices.some((v) => v.id === cur)) rv.value = cur;
      else if (S.settings.voice && voices.some((v) => v.id === S.settings.voice)) rv.value = S.settings.voice;
      else if (voices[0]) rv.value = voices[0].id;
    }
    renderCastRows();
  }

  // 多角色配音表：给不同角色各配一个音色；旁白里每行「角色名：台词」按角色音色分轨合成
  function renderCastRows() {
    const box = $('castRows');
    if (!box) return;
    const voices = (S.config && S.config.voices) || [];
    const list = Array.isArray(S.settings.cast) ? S.settings.cast : [];
    if (!list.length) {
      box.innerHTML = '<p class="pnote">还没添加角色。例：小美 → Anna，阿明 → David；之后旁白里写「小美：早安」「阿明：早」，两句会用各自音色合成再拼成一整段配音。</p>';
      return;
    }
    box.innerHTML = list.map((c, i) => {
      if (!c.voice && voices.length) c.voice = voices[i % voices.length].id;
      return '<div class="cast-row" data-cast="' + i + '">' +
        '<input type="text" data-cast-name maxlength="12" placeholder="角色名，如 小美" value="' + esc(c.name || '') + '" />' +
        '<select data-cast-voice title="这个角色的配音音色">' +
          voices.map((v) => '<option value="' + esc(v.id) + '"' + (v.id === c.voice ? ' selected' : '') + '>' + esc(v.label) + '</option>').join('') +
        '</select>' +
        '<button type="button" data-cast-del title="删除这个角色">×</button>' +
      '</div>';
    }).join('');
  }

  function updatePills() {
    const s = S.settings;
    const llmReady = Boolean(s.base && s.model && (s.llmKey || s.mediaKey));
    $('llmPill').textContent = llmReady ? '已配置' : '内置模板';
    $('llmPill').className = 'pill' + (llmReady ? ' ok' : '');

    const keyEff = mediaKey();
    const reused = !s.mediaKey && Boolean(s.llmKey);
    $('mediaPill').textContent = !keyEff ? '免费模式' : (reused ? '复用策划密钥' : '已配置');
    $('mediaPill').className = 'pill' + (keyEff ? ' ok' : ' warn');

    const vh = $('vendorHint');
    if (vh) {
      if (S.config && S.config.vendor_is_local) {
        vh.textContent = '⚠ 当前出图通道指向本地调试假厂商（' + S.config.vendor_base + '），产出的是占位图；改回官方地址才是真实模型。';
      } else if (S.config && S.config.vendor_base) {
        vh.textContent = '出图通道：' + S.config.vendor_base + '（真实厂商）';
      } else {
        vh.textContent = '';
      }
    }

    $('modelStatus').textContent = llmReady
      ? ((S.config.presets || []).find((p) => p.key === s.preset) || {}).label + ' · ' + s.model
      : '策划模型未配置（内置模板）';
    updateGenerateBtn();
  }

  function updateGenerateBtn() {
    const ready = Boolean(S.plan && (S.plan.scenes || []).length);
    const btn = $('btnGenerate');
    if (!btn) return;
    btn.disabled = !ready || S.ui.running;
    btn.textContent = S.ui.running ? '生成中…' : '一键跑完';
    const hint = $('genHint');
    if (hint) {
      hint.textContent = !S.plan
        ? '先让团队产出方案，再开始生成。'
        : (!mediaKey()
          ? '未填密钥：将用本地免费模型出片（演示级画质，不花额度）。'
          : '会并行补齐缺失的画面、旁白与镜头，已完成的不动。');
    }
  }

  // ---------------------------------------------------------------- 对话流
  function welcomeCard() {
    return '<div class="welcome">' +
      '<h3>先描述你的创意，团队接力把它做成片</h3>' +
      '<p>导演定方向 → 编剧写旁白 → 分镜拆镜头 → 抽卡出多个画面候选 → 音频定音色。</p>' +
      '<ul>' +
      '<li>每幕可单独调：首帧/尾帧、运镜、运动幅度、时长、种子、负向词、旁白音色</li>' +
      '<li>抽卡一次出多张，点一张定为首帧；不满意的只是那一幕重做</li>' +
      '<li>镜头可「延长」：抽上一段末帧续写，自然接成更长的镜头</li>' +
      '<li>成片可无损直出（流拷贝，画面零加工），也可烧字幕/标识（只编码一次）</li>' +
      '</ul></div>';
  }

  function agentCard(entry) {
    const meta = ROLE_META[entry.role] || { name: entry.role, tag: 'AGENT', avatar: 'A' };
    const rerun = S.planStatus !== 'running' && S.settings.base && S.settings.model
      ? '<button class="mini" data-rerun="' + entry.role + '">重跑</button>' : '';
    const cost = entry.elapsed ? '<span class="agent-cost">' + Math.round(entry.elapsed) + 's</span>' : '';
    return '<div class="msg bot"><div class="avatar">' + meta.avatar + '</div><div class="bubble">' +
      '<div class="agent-card"><div class="agent-head">' +
      '<span class="agent-tag">' + meta.tag + '</span>' +
      '<span class="agent-title">' + esc(entry.title) + '</span>' + cost + rerun +
      '</div><div class="agent-body">' + esc(entry.text) + '</div></div></div></div>';
  }

  // ---------------------------------------------------------------- 生产台
  function sceneAt(i) { return (S.plan && S.plan.scenes ? S.plan.scenes[i] : null); }
  function asset(kind, idx) { return ((S.shots[kind] || {})[String(idx)]) || null; }
  function candsOf(idx) { return ((S.shots.candidates || {})[String(idx)]) || []; }

  // ---------------------------------------------------------------- 云端留痕（只写自己的空间）
  function cloudOn() { return !!(window.Cloud && Cloud.isSignedIn && Cloud.isSignedIn()); }

  async function ensureCloudProject() {
    if (!cloudOn()) return null;
    if (S.cloudProjectId) return S.cloudProjectId;
    if (S.cloudProjectPromise) return S.cloudProjectPromise;
    S.cloudProjectPromise = (async () => {
      try {
        const p = await Cloud.saveProject({
          topic: projectTitleText(),
          brief: S.brief, settings: S.settings, plan: S.plan,
        });
        S.cloudProjectId = p && p.id || null;
        return S.cloudProjectId;
      } catch (e) {
        logLine('云端项目保存失败：' + humanError(e), 'err');
        return null;
      } finally {
        S.cloudProjectPromise = null;
      }
    })();
    return S.cloudProjectPromise;
  }

  function cloudSyncProject() {
    if (!cloudOn() || !S.cloudProjectId) return;
    Cloud.saveProject({
      id: S.cloudProjectId, topic: projectTitleText(), brief: S.brief,
      settings: S.settings, plan: S.plan,
    }).catch(() => {});
  }

  // 生成完成后异步留存，不阻塞界面；上传失败也不影响本地出片。
  function track(kind, idx, url, payload, label) {
    if (!cloudOn()) return;
    (async () => {
      const pid = await ensureCloudProject();
      if (!pid) return;
      let path = null;
      if (url) {
        const absolute = new URL(url, location.href).href;
        path = await Cloud.uploadUrl(absolute, pid, kind + '-' + (idx == null ? 'all' : idx));
      }
      await Cloud.saveRecord({
        project_id: pid, kind: kind,
        scene_idx: idx == null ? null : Number(idx),
        label: label || kind, payload: payload || null, storage_path: path,
      });
      if (kind === 'final') loadGallery();
    })().catch((e) => console.warn('[cloud] 记录失败', kind, e));
  }

  function order() {
    const n = (S.plan && S.plan.scenes || []).length;
    const saved = (S.shots.meta && S.shots.meta.order) || [];
    const used = saved.filter((x) => x >= 1 && x <= n);
    for (let i = 1; i <= n; i++) if (!used.includes(i)) used.push(i);
    return used;
  }
  function sceneByIndex(idx) {
    const o = order();
    const pos = o.indexOf(idx);
    return sceneAt(pos < 0 ? idx - 1 : pos);
  }

  function logLine(text, kind) {
    S.ui.logs.push({ t: Date.now(), text: String(text || ''), kind: kind || '' });
    if (S.ui.logs.length > 120) S.ui.logs.shift();
    paintLog();
  }

  function paintLog() {
    const el = $('prodLog');
    if (!el) return;
    el.innerHTML = S.ui.logs.map((l) =>
      '<div class="log-line ' + l.kind + '"><span class="log-t">' + clock(l.t) + '</span>' +
      '<span class="log-x">' + esc(l.text) + '</span></div>').join('') ||
      '<div class="log-line"><span class="log-x muted">还没有动作。每一幕的生成、抽卡、延长、合成都会记在这里。</span></div>';
    el.scrollTop = el.scrollHeight;
    const n = $('plogN');
    if (n) n.textContent = S.ui.logs.length ? S.ui.logs.length + ' 条' : '';
  }

  function setCell(idx, kind, status, note) {
    S.ui.status[idx + ':' + kind] = status || '';
    const cell = document.querySelector('#shot-' + idx + ' [data-kind="' + kind + '"]');
    if (!cell) return;
    cell.classList.remove('st-running', 'st-ok', 'st-err', 'st-stale');
    if (status) cell.classList.add('st-' + status);
    const badge = cell.querySelector('.st');
    if (badge) badge.textContent = note || ({ running: '生成中…', ok: '已就绪', err: '失败' })[status] || '未生成';
  }

  function paintImage(idx) {
    const th = document.querySelector('#shot-' + idx + ' [data-kind="image"] .thumb');
    if (!th) return;
    const a = asset('images', idx);
    th.innerHTML = a
      ? '<img src="' + a.url + '?t=' + a.t + '" alt="第 ' + idx + ' 幕首帧" loading="lazy">'
      : '<div class="ph">用下面的提示词生成首帧</div>';
    const end = asset('endframes', idx);
    const box = document.querySelector('#shot-' + idx + ' .endthumb');
    if (box) {
      box.innerHTML = end
        ? '<img src="' + end.url + '?t=' + end.t + '" alt="尾帧" loading="lazy"><span class="end-tag">尾帧</span>'
        : '<span class="ph tiny">无尾帧</span>';
    }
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
    if (!v) { box.innerHTML = '<div class="ph">以首帧为起点生成运镜</div>'; return; }
    const parts = (S.shots.parts || {})[String(idx)] || [];
    const cur = box.querySelector('video');
    const same = cur && cur.getAttribute('data-t') === String(v.t);
    if (!same) {
      box.innerHTML = '<video controls preload="metadata" playsinline data-t="' + v.t + '" src="' + v.url + '"></video>' +
        (parts.length > 1 ? '<span class="dur">' + parts.length + ' 段</span>' : '');
    }
  }

  function paintCands(idx) {
    const shot = $('shot-' + idx);
    if (!shot) return;
    const old = shot.querySelector('.cands');
    if (old) old.remove();
    const list = candsOf(idx);
    if (!list.length) return;
    const picked = Number((S.shots.picked || {})[String(idx)] || 0);
    const variants = (S.shots.variants || {})[String(idx)] || [];
    const badge = (c) => {
      const v = variants.find((x) => Number(x.k) === Number(c.k));
      if (!v) return '';
      if (v.mode === 'ref') {
        return '<span class="cand-mode ref' + (v.applied ? '' : ' down') + '">' +
          (v.applied ? '参考图' : v.fallback ? '参考图·已回退' : '参考图·未生效') + '</span>';
      }
      return '<span class="cand-mode text">纯提示词</span>';
    };
    const html = '<div class="cands"><span class="cands-label">候选 · 点一张定为首帧</span>' +
      list.map((c) => '<button class="cand' + (picked === c.k ? ' on' : '') + '" data-act="pick" data-k="' + c.k + '">' +
        '<img src="' + c.url + '?t=' + c.t + '" alt="候选 ' + (c.k + 1) + '" loading="lazy">' +
        badge(c) + '<span class="cand-k">' + (c.k + 1) + '</span></button>').join('') + '</div>';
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

  function cameraOptions(current) {
    const list = (S.config && S.config.cameras) || [];
    return '<option value="">自动</option>' + list.map((c) =>
      '<option value="' + c.v + '"' + (c.v === current ? ' selected' : '') + '>' + esc(c.t) + '</option>').join('');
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
    const secs = scenes.reduce((a, s, i) => {
      const v = asset('videos', i + 1);
      return a + Number((v && v.duration) || (asset('audios', i + 1) || {}).duration || s.duration_seconds || 5);
    }, 0);
    const tail = vids === n ? '全片 <b>' : '约 <b>';
    const anyReady = vids > 0 || scenes.some((_, i) => asset('images', i + 1));
    bar.innerHTML =
      '<span class="bar-info">' + n + ' 幕 · ' + tail + Math.round(secs) + ' 秒</b> · ' +
      esc(S.settings.ratio) + ' · ' + esc(S.settings.resolution) + '</span>' +
      '<span class="bar-live' + (S.ui.running ? ' run' : '') + '" id="barLive"><i></i>' +
      '<span class="bl-t">' + esc(S.ui.stageNote || (S.shots.final ? '成片已合成' : '等待开始')) + '</span></span>' +
      '<div class="bar-ops">' +
      (S.ui.running
        ? '<button class="btn" data-act="stop">暂停</button>'
        : '<button class="btn primary" data-act="run-all"' + (n ? '' : ' disabled') + '>一键跑完</button>') +
      '<button class="btn" data-act="compose"' + (n && vids === n ? '' : ' disabled') + '>合成成片</button>' +
      '<button class="btn" data-act="to-canvas" title="把当前会话的镜头/首帧导入画布，继续拼接、精修或重生成"' + (anyReady ? '' : ' disabled') + '>导入画布 →</button>' +
      '</div>';
    paintBoardProgress();
    paintTimeline();
  }

  function paintBoardProgress() {
    const scenes = (S.plan && S.plan.scenes) || [];
    const n = scenes.length;
    if (!n) return;
    let done = 0;
    scenes.forEach((_, i) => {
      if (asset('images', i + 1)) done += 1;
      if (asset('audios', i + 1)) done += 1;
      if (asset('videos', i + 1)) done += 1;
    });
    setProgress(done, n * 3, S.ui.stageNote || (S.shots.final ? '成片已合成' : '等待开始'));
    const full = (k) => scenes.every((_, i) => asset(k, i + 1));
    let stepIdx = 0;
    if (full('images')) stepIdx = 1;
    if (full('audios')) stepIdx = 2;
    if (full('videos')) stepIdx = 3;
    if (S.shots.final) stepIdx = 5;
    renderTaskStages(stepIdx, S.ui.running && stepIdx < 5 ? 'running' : '');
  }

  function imageCell(idx, s, img) {
    const end = asset('endframes', idx);
    const own = ((S.shots.refs || {})['s' + idx]) || null;
    const ref = own || ((S.shots.refs || {}).main) || null;
    return '<div class="cell" data-kind="image">' +
      '<div class="cell-head"><b>画面</b><span class="st">未生成</span></div>' +
      '<div class="thumb">' + (img
        ? '<img src="' + img.url + '?t=' + img.t + '" alt="" loading="lazy">'
        : '<div class="ph">用下面的提示词生成首帧</div>') + '</div>' +
      '<div class="cell-row">' +
      '<div class="endthumb" title="尾帧（可选）：镜头结束时的画面">' +
      (end ? '<img src="' + end.url + '?t=' + end.t + '" alt="" loading="lazy"><span class="end-tag">尾帧</span>'
           : '<span class="ph tiny">无尾帧</span>') + '</div>' +
      '<div class="mini-col">' +
      '<button class="mini ' + (img ? '' : 'go') + '" data-act="image">生成首帧</button>' +
      '<button class="mini" data-act="draw">抽 3 张</button>' +
      '</div></div>' +
      '<textarea class="fld" data-f="image_prompt" rows="3" spellcheck="false" placeholder="画面提示词（英文更稳）">' +
      esc(s.image_prompt || '') + '</textarea>' +
      '<div class="cell-ops"><button class="mini" data-act="enhance" data-kind="image">扩写提示词</button>' +
      '<button class="mini" data-act="ref">' + (own ? '换本幕参考图' : '参考图') + '</button>' +
      (ref
        ? (own
            ? '<span class="tag-soft" title="该幕独立绑定的参考图，出首帧/尾帧会参考它"><img class="ref-dot" src="' + esc(ref.url) + '?t=' + ref.t + '" alt="">本幕参考图</span><button class="mini" data-act="ref-clear" title="取消本幕独立参考图">取消</button>'
            : '<span class="tag-soft" title="全局参考图，所有未单独设置的幕都会使用">全局参考图</span>')
        : '<span class="tag-soft off">未设参考图</span>') +
      '</div>' +
      '</div>';
  }

  function audioCell(idx, s, aud) {
    return '<div class="cell" data-kind="audio">' +
      '<div class="cell-head"><b>配音</b><span class="st">未生成</span></div>' +
      '<textarea class="fld" data-f="narration" rows="3" spellcheck="false" placeholder="这一幕的旁白文案（每行可写「角色名：台词」按角色音色分轨）">' +
      esc(s.narration || '') + '</textarea>' +
      '<div class="media">' + (aud
        ? '<audio controls preload="none" src="' + aud.url + '?t=' + aud.t + '"></audio>' +
          (aud.duration ? '<span class="dur">' + Number(aud.duration).toFixed(1) + 's</span>' : '')
        : '<div class="ph">尚未配音</div>') + '</div>' +
      '<div class="cell-ops"><button class="mini go" data-act="audio">合成旁白</button>' +
      '<select class="vsel" data-f="voice" title="这一幕的音色">' + voiceOptions(s.voice) + '</select>' +
      '<select class="vsel" data-f="speed" title="这一幕的配音语速">' +
        [0.7, 0.85, 1, 1.15, 1.3, 1.5].map((v) => '<option value="' + v + '"' +
          (Math.abs((Number(s.speed) || Number(S.settings.speed) || 1) - v) < 0.01 ? ' selected' : '') + '>' + v + '×</option>').join('') +
      '</select>' +
      (S.rolesLib.length
        ? '<select class="vsel" data-f="role" title="套用角色库中的角色（音色 + 语速）"><option value="">角色…</option>' +
          S.rolesLib.map((r) => '<option value="' + esc(r.name) + '"' + (s.role === r.name ? ' selected' : '') + '>' +
            esc(r.name) + '</option>').join('') + '</select>'
        : '') +
      '</div>' +
      '</div>';
  }

  function videoCell(idx, s, vid) {
    const parts = ((S.shots.parts || {})[String(idx)] || []).length;
    return '<div class="cell" data-kind="video">' +
      '<div class="cell-head"><b>镜头</b><span class="st">未生成</span>' +
      (parts > 1 ? '<span class="tag-soft">' + parts + ' 段</span>' : '') + '</div>' +
      '<div class="media">' + (vid
        ? '<video controls preload="metadata" playsinline data-t="' + vid.t + '" src="' + vid.url + '"></video>'
        : '<div class="ph">以首帧为起点生成运镜</div>') + '</div>' +
      '<textarea class="fld" data-f="motion_prompt" rows="2" spellcheck="false" placeholder="运镜与动作（英文）">' +
      esc(s.motion_prompt || '') + '</textarea>' +
      '<div class="cell-ops"><button class="mini go" data-act="video">生成镜头</button>' +
      '<button class="mini" data-act="extend"' + (vid ? '' : ' disabled') + '>延长 +3s</button></div>' +
      '</div>';
  }

  function advRow(idx, s) {
    const open = S.ui.advOpen[idx];
    const body = open ? (
      '<div class="adv-body">' +
      '<label class="afield"><span>运镜</span><select data-f="camera">' + cameraOptions(s.camera) + '</select></label>' +
      '<label class="afield"><span>运动幅度 <b class="mval">' + (Number(s.motion) || 0) + '</b></span>' +
      '<input type="range" data-f="motion" min="0" max="10" step="1" value="' + (Number(s.motion) || 0) + '"></label>' +
      '<label class="afield"><span>种子</span><input type="text" data-f="seed" placeholder="留空随机" value="' +
      (s.seed == null ? '' : esc(s.seed)) + '"></label>' +
      '<label class="afield wide"><span>负向提示词</span><input type="text" data-f="negative_prompt" placeholder="blurry, watermark, extra fingers" value="' +
      esc(s.negative_prompt || '') + '"></label>' +
      '<label class="afield wide"><span>尾帧提示词（生成结束画面）</span>' +
      '<div class="key-row"><input type="text" data-f="end_prompt" placeholder="留空则只做首帧生成" value="' +
      esc(s.end_prompt || '') + '"><button class="mini" data-act="endframe">出尾帧</button></div></label>' +
      '</div>'
    ) : '';
    return '<div class="adv' + (open ? ' open' : '') + '">' +
      '<button class="adv-toggle" data-act="adv" data-i="' + idx + '">' +
      (open ? '收起高级参数 ▴' : '高级参数（运镜 / 幅度 / 种子 / 负向词 / 尾帧）▾') + '</button>' + body + '</div>';
  }

  function shotHtml(idx, s) {
    const img = asset('images', idx);
    const aud = asset('audios', idx);
    const vid = asset('videos', idx);
    const dur = Number(s.duration_seconds) || 5;
    return '<article class="shot" id="shot-' + idx + '" data-i="' + (idx - 1) + '" data-idx="' + idx + '">' +
      '<header class="shot-head">' +
      '<span class="shot-no">' + String(idx).padStart(2, '0') + '</span>' +
      '<div class="dur-chips">' + DUR_STEPS.map((d) =>
        '<button class="dur-chip' + (Math.abs(dur - d) < 0.4 ? ' on' : '') + '" data-act="dur" data-d="' + d + '">' + d + 's</button>').join('') +
      '</div>' +
      (s.camera || s.motion ? '<span class="shot-tag">' + esc(((S.config.cameras || []).find((c) => c.v === s.camera) || {}).t || '') +
        (s.motion ? ' · 幅度 ' + s.motion : '') + '</span>' : '') +
      '<div class="shot-ops">' +
      '<button class="mini" data-act="history" title="查看这一幕的历史版本，可一键恢复">历史</button>' +
      '<button class="mini" data-act="up" title="上移">↑</button>' +
      '<button class="mini" data-act="down" title="下移">↓</button>' +
      '<button class="mini" data-act="dup" title="复制这一幕">⧉</button>' +
      '<button class="mini" data-act="del" title="删除这一幕">✕</button>' +
      '</div>' +
      '</header>' +
      '<div class="cells">' + imageCell(idx, s, img) + audioCell(idx, s, aud) + videoCell(idx, s, vid) + '</div>' +
      advRow(idx, s) +
      '</article>';
  }

  function timelineHtml() {
    const o = order();
    if (!o.length) return '';
    const seg = o.map((idx) => {
      const s = sceneByIndex(idx);
      const v = asset('videos', idx);
      // 有片子就用片子实际总长（含延长分段），否则退回旁白/预算时长
      const d = Number((v && v.duration) || (s && s.duration_seconds) ||
                       (asset('audios', idx) || {}).duration || 5);
      return { idx, d, ok: Boolean(v) };
    });
    const total = seg.reduce((a, x) => a + x.d, 0) || 1;
    return '<div class="timeline" id="boardTimeline" title="成片时间轴（按幕）">' +
      seg.map((x) =>
        '<div class="tl-seg' + (x.ok ? ' ok' : '') + '" style="flex:' + x.d + ' 1 0" data-tl="' + x.idx + '">' +
        '<span>' + x.idx + '幕 · ' + x.d.toFixed(1) + 's</span></div>').join('') +
      '<span class="tl-total">' + total.toFixed(1) + 's</span></div>';
  }

  // 时间轴只在整块渲染时生成，逐幕完成后要单独刷新，否则会停在上一次的快照
  function paintTimeline() {
    const cur = $('boardTimeline');
    if (!cur) return;
    const html = timelineHtml();
    if (!html) { cur.remove(); return; }
    cur.outerHTML = html;
  }

  function productionBoard() {
    const scenes = (S.plan && S.plan.scenes) || [];
    if (!scenes.length) return '';
    const seq = order();
    return '<div class="board" id="board">' +
      '<div class="board-top">' +
      '<div class="rail" id="boardRail">' + railHtml() + '</div>' +
      '<div class="board-bar" id="boardBar"></div>' +
      '</div>' +
      '<div class="shots">' + seq.map((idx) => shotHtml(idx, sceneByIndex(idx))).join('') + '</div>' +
      timelineHtml() +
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
      const isScript = !!(S.scriptText && S.brief === S.scriptText);
      const preview = isScript && S.brief.length > 700 ? S.brief.slice(0, 700) + '…' : S.brief;
      html += '<div class="msg user"><div class="avatar">你</div><div class="bubble"><div class="user-bubble' +
        (isScript ? ' script-preview' : '') + '">' + esc(preview) + '</div></div></div>';
    }
    if (S.planStatus === 'running') {
      const meta = ROLE_META[S.activeRole] || {};
      html += '<div class="msg bot"><div class="avatar">✦</div><div class="bubble"><div class="thinking">' +
        '<span class="dots"><i></i><i></i><i></i></span>' + esc(meta.name || '团队') + ' 正在工作…' +
        '<span id="planSpin"></span></div></div></div>';
    }
    (S.steps || []).forEach((e) => { html += agentCard(e); });
    if (S.script && !S.plan) html += scriptCard(S.script);
    if (S.plan) html += productionBoard();
    html += '</div>';
    thread.innerHTML = html;

    thread.querySelectorAll('[data-rerun]').forEach((b) => {
      b.addEventListener('click', () => {
        if (b.dataset.rerun === 'all') startPlan();
        else rerunRole(b.dataset.rerun);
      });
    });
    bindScriptCard();

    if (S.plan) {
      paintBar();
      (S.plan.scenes || []).forEach((_, i) => {
        const idx = i + 1;
        ['image', 'audio', 'video'].forEach((k) => {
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

  // ---------------------------------------------------------------- 交互
  function autoGrow(el) {
    if (!el) return;
    el.style.height = 'auto';
    el.style.height = Math.min(200, Math.max(56, el.scrollHeight + 2)) + 'px';
  }

  function sceneOf(el) {
    const idx = Number(el.closest('.shot').dataset.idx);
    return { idx, s: sceneByIndex(idx) };
  }

  function onBoardInput(ev) {
    const f = ev.target.closest('[data-f]');
    if (!f) return;
    if (f.tagName === 'TEXTAREA') autoGrow(f);
    const shot = f.closest('.shot');
    if (!shot) return;
    const idx = Number(shot.dataset.idx);
    const s = sceneByIndex(idx);
    if (!s) return;
    const key = f.dataset.f;
    if (key === 'duration_seconds') s[key] = Number(f.value) || 5;
    else if (key === 'motion') {
      s.motion = Number(f.value) || 0;
      const b = f.parentElement.querySelector('.mval');
      if (b) b.textContent = String(s.motion);
    } else if (key === 'seed') {
      const v = String(f.value || '').replace(/\D/g, '');
      s.seed = v ? Number(v) : null;
    } else if (key === 'speed') {
      s.speed = Number(f.value) || 1;
    } else if (key === 'role') {
      if (!f.value) { delete s.role; scheduleSaveScene(); return; }
      const r = (S.rolesLib || []).find((x) => x.name === f.value);
      if (r) {
        s.role = r.name; s.voice = r.voice; s.speed = Number(r.speed || 1);
        logLine('第 ' + idx + ' 幕套用角色「' + r.name + '」：' + r.voice + ' · ' + Number(r.speed || 1).toFixed(2) + '×');
        toast('第 ' + idx + ' 幕已套用角色「' + r.name + '」：音色与语速已同步');
        reRenderBoard();
      }
      scheduleSaveScene();
      return;
    } else {
      s[key] = f.value;
    }
    if (key === 'narration' || key === 'duration_seconds') paintBar();
    if (key === 'camera' || key === 'motion') paintShotTag(idx, s);
    scheduleSaveScene();
  }

  function paintShotTag(idx, s) {
    const el = document.querySelector('#shot-' + idx + ' .shot-tag');
    const cam = ((S.config.cameras || []).find((c) => c.v === s.camera) || {}).t || '';
    const text = (cam ? cam : '') + (Number(s.motion) ? (cam ? ' · ' : '') + '幅度 ' + s.motion : '');
    if (!el) {
      if (text) {
        const head = document.querySelector('#shot-' + idx + ' .shot-head');
        const ops = head && head.querySelector('.shot-ops');
        if (ops) ops.insertAdjacentHTML('beforebegin', '<span class="shot-tag">' + esc(text) + '</span>');
      }
      return;
    }
    el.textContent = text;
  }

  function scheduleSaveScene() {
    clearTimeout(S.ui.saveTimer);
    S.ui.saveTimer = setTimeout(saveSceneParams, 900);
  }

  async function saveSceneParams() {
    if (!S.sessionId || !S.plan) return;
    const scene = {};
    (S.plan.scenes || []).forEach((s, i) => {
      scene[i + 1] = {
        image_prompt: s.image_prompt || '', motion_prompt: s.motion_prompt || '',
        narration: s.narration || '', duration_seconds: Number(s.duration_seconds) || 5,
        camera: s.camera || '', motion: Number(s.motion) || 0,
        seed: s.seed == null ? null : Number(s.seed),
        negative_prompt: s.negative_prompt || '', end_prompt: s.end_prompt || '',
        voice: s.voice || '', speed: Number(s.speed || 0) || null, role: s.role || '',
        narration_zh: s.narration_zh || '', lang: s.lang || '',
      };
    });
    try {
      await postJson('/api/session/' + S.sessionId + '/scene',
        { scene, order: order(), topic: S.topic });
    } catch (_) { /* 静默：不影响生成 */ }
    cloudSyncProject();
  }

  // ---------------------------------------------------------------- P18 版本历史
  let histIdx = 0;

  function histModeLabel(v) {
    return ({ auto: '自动', ref: '仅参考图', text: '仅提示词', both: '双通道对比' })[v] || v || '';
  }

  async function openHistory(idx) {
    if (!S.sessionId) { toast('还没有会话素材：先生成画面或镜头再来查看历史', true); return; }
    const m = $('histModal');
    if (!m) return;
    histIdx = idx;
    $('histTitle').textContent = '第 ' + idx + ' 幕 · 历史版本';
    $('histBody').innerHTML = '<div class="hist-empty">加载中…</div>';
    m.classList.remove('hidden');
    await loadHistory(idx);
  }

  function closeHistory() {
    const m = $('histModal');
    if (m) m.classList.add('hidden');
  }

  async function loadHistory(idx) {
    try {
      const d = await getJson('/api/shot/history?session_id=' + encodeURIComponent(S.sessionId) + '&index=' + idx);
      if (histIdx !== idx) return;
      paintHistory(d.items || []);
    } catch (e) {
      if (histIdx !== idx) return;
      $('histBody').innerHTML = '<div class="hist-empty">读取历史版本失败：' + esc(humanError(e)) + '</div>';
    }
  }

  function paintHistory(items) {
    const box = $('histBody');
    if (!box) return;
    if (!items.length) {
      box.innerHTML = '<div class="hist-empty">这一幕还没有历史版本。<br>重新生成画面 / 尾帧 / 镜头后，旧版本会自动留档在这里，可随时恢复。</div>';
      return;
    }
    box.innerHTML = '<div class="hist-grid">' + items.map((x) => {
      const when = x.t ? new Date(x.t * 1000).toLocaleString('zh-CN', { hour12: false }) : '';
      const tags = '<span class="hist-tag kind">' + esc(x.kind_label || x.kind) + '</span>' +
        (x.source_label ? '<span class="hist-tag">' + esc(x.source_label) + '</span>' : '') +
        (x.image_mode ? '<span class="hist-tag">' + esc(histModeLabel(x.image_mode)) + '</span>' : '') +
        (x.ref_applied === true ? '<span class="hist-tag on">参考图生效</span>' : '');
      const media = x.kind === 'video'
        ? '<video class="hist-thumb" controls preload="metadata" playsinline src="' + esc(x.url) + '"></video>'
        : '<img class="hist-thumb" src="' + esc(x.url) + '" alt="历史版本" loading="lazy">';
      return '<article class="hist-card' + (x.current ? ' current' : '') + '" data-hist-id="' + esc(x.id) + '">' +
        '<div class="hist-thumb-wrap">' + media + (x.current ? '<span class="hist-cur">当前</span>' : '') + '</div>' +
        '<div class="hist-info"><div class="hist-tags">' + tags + '</div>' +
        (x.prompt ? '<p class="hist-prompt" title="' + esc(x.prompt) + '">' + esc(x.prompt) + '</p>' : '') +
        '<div class="hist-when">' + esc(when) + '</div>' +
        (x.current ? '' : '<button class="btn mini hist-restore" data-hist-restore="' + esc(x.id) + '" type="button">恢复此版本</button>') +
        '</div></article>';
    }).join('') + '</div>';
  }

  async function restoreHistory(id) {
    if (!S.sessionId || !histIdx) return;
    const btn = document.querySelector('[data-hist-restore="' + id + '"]');
    if (btn) { btn.disabled = true; btn.textContent = '恢复中…'; }
    const idx = histIdx;
    try {
      const d = await postJson('/api/shot/history/restore', { session_id: S.sessionId, index: idx, id });
      if (d.image) S.shots.images[String(idx)] = d.image;
      if (d.endframe) S.shots.endframes[String(idx)] = d.endframe;
      if (d.video) {
        S.shots.videos[String(idx)] = d.video;
        S.shots.parts[String(idx)] = d.parts || [];
      }
      if (d.picked) S.shots.picked = d.picked;
      paintImage(idx); paintVideo(idx); paintRail(); paintBar();
      if (d.kind === 'image') {
        if (asset('videos', idx)) setCell(idx, 'video', 'stale', '首帧已恢复 · 建议重出');
        setCell(idx, 'image', 'ok', '已恢复');
      } else if (d.kind === 'video') {
        setCell(idx, 'video', 'ok', '已恢复');
      }
      logLine('第 ' + idx + ' 幕已恢复历史' + (d.kind === 'video' ? '镜头' : (d.kind === 'endframe' ? '尾帧' : '首帧')), 'ok');
      toast('已恢复历史版本');
      await loadHistory(idx);
    } catch (e) {
      toast('恢复失败：' + humanError(e), true);
      await loadHistory(idx);
    }
  }

  function bindHistory() {
    if (!$('histModal')) return;
    $('histClose').addEventListener('click', closeHistory);
    $('histModal').addEventListener('click', (e) => {
      if (e.target.closest('[data-hclose]')) { closeHistory(); return; }
      const rb = e.target.closest('[data-hist-restore]');
      if (rb) restoreHistory(rb.dataset.histRestore);
    });
  }

  function onBoardClick(ev) {
    const b = ev.target.closest('[data-act]');
    if (!b) return;
    const act = b.dataset.act;
    if (act === 'run-all') { runAll(); return; }
    if (act === 'clear-log') { S.ui.logs = []; paintLog(); return; }
    if (act === 'stop') { S.ui.stop = true; logLine('已请求暂停，当前这一步完成后停下', 'warn'); return; }
    if (act === 'compose') { composeFinal(false); return; }
    if (act === 'to-canvas') { importToCanvas(); return; }
    if (act === 'adv') { const i = b.dataset.i; S.ui.advOpen[i] = !S.ui.advOpen[i]; reRenderBoard(); return; }
    const idx = Number(b.closest('.shot').dataset.idx);
    if (act === 'ref') { openRefPicker(idx); return; }
    if (act === 'ref-clear') { clearSceneRef(idx); return; }
    if (act === 'history') { openHistory(idx); return; }
    const s = sceneByIndex(idx);
    if (!s) return;
    if (act === 'image') genImage(idx, 1);
    else if (act === 'draw') genImage(idx, 3);
    else if (act === 'audio') genAudio(idx, true);
    else if (act === 'video') genVideo(idx);
    else if (act === 'extend') extendShot(idx);
    else if (act === 'pick') pickCand(idx, Number(b.dataset.k));
    else if (act === 'enhance') enhancePrompt(idx, b.dataset.kind);
    else if (act === 'endframe') genEndFrame(idx);
    else if (act === 'dur') { s.duration_seconds = Number(b.dataset.d); reRenderBoard(); scheduleSaveScene(); }
    else if (act === 'up') moveShot(idx, -1);
    else if (act === 'down') moveShot(idx, 1);
    else if (act === 'dup') dupShot(idx);
    else if (act === 'del') delShot(idx);
  }

  function reRenderBoard() {
    const thread = $('thread');
    const top = thread.scrollTop;
    renderThread(false);
    thread.scrollTop = top;
  }

  // 媒体密钥留空时自动复用策划密钥，避免「填了 key 还是免费引擎」的坑
  function mediaKey() {
    return S.settings.mediaKey || S.settings.llmKey || '';
  }

  let freeNoticeShown = false;
  function noteEngine(d, label) {
    if (!d || !d.engine) return;
    const model = d.model ? String(d.model).split('/').pop() : '';
    if (d.engine === 'free') {
      logLine((label || '本次生成') + '：本地免费引擎（演示级画质，未产生额度）');
      if (!freeNoticeShown) {
        freeNoticeShown = true;
        toast('注意：本次走的是本地免费引擎（没读到媒体密钥）');
      }
    } else {
      logLine((label || '本次生成') + '：真实模型 ' + (model || '默认') + (d.model ? '（' + d.model + '）' : ''));
    }
  }

  function needKey() {
    // 不填密钥不再拦截：服务端自动用本地免费模型出片（演示级画质、不花额度）。
    return true;
  }

  async function ensureSession(fresh) {
    if (S.sessionId && !fresh) return S.sessionId;
    const d = await postJson('/api/session', {
      topic: S.topic || '', style: S.settings.style, ratio: S.settings.ratio,
    });
    S.sessionId = d.session_id;
    S.shots = { images: {}, candidates: {}, audios: {}, videos: {}, endframes: {}, refs: {},
                parts: {}, final: null, finalClean: null, picked: {}, srt: null, meta: {}, variants: {} };
    return S.sessionId;
  }

  async function reloadSession() {
    if (!S.sessionId) return;
    try {
      const d = await getJson('/api/session/' + encodeURIComponent(S.sessionId));
      S.shots = {
        images: d.images || {}, candidates: d.candidates || {},
        audios: d.audios || {}, videos: d.videos || {}, endframes: d.endframes || {},
        refs: d.refs || {}, parts: d.parts || {}, final: d.final || null,
        finalClean: d.final_clean || null, picked: d.picked || {},
        srt: d.srt || null, meta: d.meta || {}, variants: d.variants || {},
      };
      mergeSceneParams(d.meta && d.meta.scene);
    } catch (_) { /* 保持内存状态 */ }
  }

  function mergeSceneParams(scene) {
    if (!scene || !S.plan) return;
    Object.keys(scene).forEach((k) => {
      const idx = Number(k);
      const s = sceneByIndex(idx);
      if (!s) return;
      const v = scene[k] || {};
      ['image_prompt', 'motion_prompt', 'narration', 'camera', 'negative_prompt', 'end_prompt', 'voice', 'role', 'narration_zh', 'lang']
        .forEach((f) => { if (v[f] != null) s[f] = v[f]; });
      if (v.speed != null) s.speed = Number(v.speed) || 1;
      if (v.duration_seconds) s.duration_seconds = Number(v.duration_seconds);
      if (v.motion != null) s.motion = Number(v.motion);
      if (v.seed != null) s.seed = Number(v.seed);
    });
  }

  // 参考图生效顺序：本幕单独绑定的 ref-sN → 全局参考图 ref.png（都没有则为空）
  function sceneRef(idx) {
    const refs = (S.shots && S.shots.refs) || {};
    return refs['s' + idx] || refs.main || null;
  }
  function refFor(idx) { const r = sceneRef(idx); return r && r.name ? r.name : ''; }

  async function openRefPicker(idx) {
    if (!S.sessionId) { try { await ensureSession(); } catch (_) {} }
    if (!S.sessionId) { toast('先点「生成方案」创建创作会话，再来绑定参考图', true); return; }
    if (S.plan && !sceneByIndex(idx)) return;
    openAssets(idx);
  }

  async function clearSceneRef(idx) {
    try {
      await postJson('/api/session/' + encodeURIComponent(S.sessionId) + '/ref/clear', { scene: idx });
      const refs = Object.assign({}, S.shots.refs || {});
      delete refs['s' + idx];
      S.shots.refs = refs;
      toast('已取消第 ' + idx + ' 幕的独立参考图' + (refs.main ? '，自动回落到全局参考图' : ''));
      reRenderBoard();
    } catch (e) { toast('取消参考图失败：' + humanError(e), true); }
  }

  async function importToCanvas() {
    if (!S.sessionId) { toast('还没有可导入的会话，先生成方案和几幕画面', true); return; }
    try {
      const scenes = ((S.plan && S.plan.scenes) || []).map((scn, i) => ({
        index: i + 1,
        narration: (scn && scn.narration) || '',
        image_prompt: (scn && scn.image_prompt) || '',
        motion_prompt: (scn && scn.motion_prompt) || '',
      })).filter((scn) => scn.narration || scn.image_prompt || scn.motion_prompt);
      const d = await postJson('/api/canvas/import-session', {
        session_id: S.sessionId, title: (S.topic || '创作台').slice(0, 20) || '创作台',
        scenes,
      });
      const sc = new URLSearchParams(location.search).get('sharecode') || '';
      const url = d.url + (sc ? '&sharecode=' + encodeURIComponent(sc) : '');
      window.open(url, '_blank');
      toast('已转成画布（' + (d.nodes || 0) + ' 个节点含文案 · ' + d.videos + ' 段镜头）：新标签页打开，可拼接成片 / 精修 / 重生成');
      logLine('已把当前会话导入画布：' + d.canvas_id, 'ok');
    } catch (e) { toast('导入画布失败：' + humanError(e), true); }
  }

  function shotPayload(idx, extra) {
    const s = sceneByIndex(idx);
    return Object.assign({
      session_id: S.sessionId, index: idx, api_key: mediaKey(),
      ratio: S.settings.ratio, style: S.settings.style,
      resolution: S.settings.resolution, style_prefix: !!S.settings.stylePrefix,
      model: '',
      image_model: S.settings.imageModel || '',
      video_model: S.settings.videoModel || '',
      tts_model: S.settings.ttsModel || '',
      seed: s && s.seed ? Number(s.seed) : null,
      negative_prompt: (s && s.negative_prompt) || '',
      voice: (s && s.voice) || S.settings.voice || '',
      speed: Number((s && s.speed) || S.settings.speed || 1) || 1,
      ref_image: refFor(idx),
      image_mode: S.settings.imageMode || 'auto',
      cast: (S.settings.cast || []).filter((c) => c && String(c.name || '').trim() && c.voice)
        .map((c) => ({ name: String(c.name).trim().slice(0, 12), voice: c.voice })),
    }, extra || {});
  }

  async function genImage(idx, count) {
    if (!needKey()) return false;
    try { await ensureSession(); } catch (e) { toast('创建会话失败：' + humanError(e), true); return false; }
    const s = sceneByIndex(idx);
    if (!s) return false;
    const base = (s.image_prompt || '').trim();
    if (!base) { toast('第 ' + idx + ' 幕还没有画面提示词', true); return false; }
    // 抽卡：同一条提示词的三个变体角度，避免三张几乎一样
    const prompts = count > 1
      ? [base, base + ', alternate composition, different camera angle',
         base + ', close up detail, shallow depth of field']
      : null;
    S.ui.stageNote = '第 ' + idx + ' 幕 · 生成画面';
    setCell(idx, 'image', 'running', count > 1 ? '抽 3 张…' : '生成中…');
    paintBar();
    try {
      const d = await postJson('/api/shot/image', shotPayload(idx, { prompt: base, prompts }));
      S.shots.images[String(idx)] = d.image;
      S.shots.candidates[String(idx)] = d.candidates || [];
      S.shots.picked[String(idx)] = 0;
      (S.shots.variants || (S.shots.variants = {}))[String(idx)] = d.variants || [];
      paintImage(idx); paintCands(idx); paintRail(); paintBar();
      setCell(idx, 'image', 'ok', '已就绪');
      if (asset('videos', idx)) setCell(idx, 'video', 'stale', '首帧已换 · 建议重出');
      const vs = d.variants || [];
      if (vs.length) {
        const nr = vs.filter((v) => v.mode === 'ref' && v.applied).length;
        const nt = vs.filter((v) => v.mode === 'text').length;
        logLine('第 ' + idx + ' 幕生图通道：' + (d.image_mode || 'auto') +
          '（参考图 ' + nr + ' 张 / 纯提示词 ' + nt + ' 张' +
          (vs.some((v) => v.fallback) ? '，有候选已回退纯文生图' : '') + '）');
      }
      if (d.note) toast(d.note);
      track('image', idx, d.image, { image_prompt: base, camera: s.camera || '', seed: s.seed || null,
        image_mode: d.image_mode || 'auto', variants: vs }, '分镜首帧');
      refreshAssetBadge();
      (d.candidates || []).forEach((c, k) => {
        track('card', idx, c.url, { image_prompt: (prompts && prompts[k]) || base, k: c.k }, '抽卡 ' + (c.k + 1));
      });
      logLine('第 ' + idx + ' 幕首帧完成' + (count > 1 ? '（' + (d.candidates || []).length + ' 个候选）' : ''));
      noteEngine(d, '第 ' + idx + ' 幕首帧');
      return true;
    } catch (e) {
      setCell(idx, 'image', 'err', '失败');
      logLine('第 ' + idx + ' 幕首帧失败：' + humanError(e), 'err');
      toast('第 ' + idx + ' 幕画面失败：' + humanError(e), true);
      return false;
    }
  }

  async function genEndFrame(idx) {
    if (!needKey()) return false;
    const s = sceneByIndex(idx);
    if (!s) return false;
    const prompt = (s.end_prompt || '').trim() || ((s.image_prompt || '') + ', final frame, settled composition');
    await ensureSession();
    setCell(idx, 'image', 'running', '出尾帧…');
    try {
      const d = await postJson('/api/shot/endframe', shotPayload(idx, { prompt }));
      S.shots.endframes[String(idx)] = d.endframe;
      paintImage(idx);
      setCell(idx, 'image', 'ok', '已就绪');
      track('endframe', idx, d.endframe, { end_prompt: prompt }, '分镜尾帧');
      refreshAssetBadge();
      logLine('第 ' + idx + ' 幕尾帧完成，再生成镜头就会用首尾帧模式', 'ok');
      noteEngine(d, '第 ' + idx + ' 幕尾帧');
      return true;
    } catch (e) {
      setCell(idx, 'image', 'err', '尾帧失败');
      logLine('第 ' + idx + ' 幕尾帧失败：' + humanError(e), 'err');
      toast('尾帧失败：' + humanError(e), true);
      return false;
    }
  }

  async function pickCand(idx, k) {
    try {
      const d = await postJson('/api/shot/pick', { session_id: S.sessionId, index: idx, k });
      S.shots.images[String(idx)] = d.image;
      S.shots.picked[String(idx)] = k;
      paintImage(idx); paintCands(idx);
      if (asset('videos', idx)) setCell(idx, 'video', 'stale', '首帧已换 · 建议重出');
      logLine('第 ' + idx + ' 幕已选用候选 ' + (k + 1));
    } catch (e) {
      toast('选图失败：' + humanError(e), true);
    }
  }

  async function enhancePrompt(idx, kind) {
    const s = sceneByIndex(idx);
    if (!s) return;
    const cur = kind === 'motion' ? s.motion_prompt : s.image_prompt;
    if (!(cur || '').trim()) { toast('先写一点提示词再扩写', true); return; }
    toast('正在扩写…');
    try {
      const d = await postJson('/api/prompt/optimize', {
        session_id: S.sessionId || '', kind: kind || 'image', prompt: cur,
        style: S.settings.style, ratio: S.settings.ratio,
        api_key: S.settings.llmKey || mediaKey(),
        llm: { preset: S.settings.preset, base_url: S.settings.base, model: S.settings.model, api_key: S.settings.llmKey },
      });
      if (kind === 'motion') s.motion_prompt = d.prompt; else s.image_prompt = d.prompt;
      reRenderBoard();
      scheduleSaveScene();
      logLine('第 ' + idx + ' 幕提示词已扩写' + (d.fallback ? '（未配策划模型，用规则扩写）' : ''));
    } catch (e) {
      toast('扩写失败：' + humanError(e), true);
    }
  }

  async function genAudio(idx, manual) {
    if (!needKey()) return false;
    try { await ensureSession(); } catch (e) { toast('创建会话失败：' + humanError(e), true); return false; }
    const s = sceneByIndex(idx);
    if (!s) return false;
    if (!(s.narration || '').trim()) {
      if (manual) toast('第 ' + idx + ' 幕没有旁白文案', true);
      return false;
    }
    S.ui.stageNote = '第 ' + idx + ' 幕 · 合成旁白';
    setCell(idx, 'audio', 'running', '合成中…');
    paintBar();
    try {
      const d = await postJson('/api/shot/audio', shotPayload(idx, {
        text: s.narration, model: '', speed: Number((s && s.speed) || S.settings.speed || 1) || 1,
      }));
      S.shots.audios[String(idx)] = d.audio;
      // 旁白只用来「对齐」：镜头该多长还是按分镜预算（3/5/8/10s），
      // 只有旁白实在太长时才把这一幕加长，避免几秒钟的镜头被压成 2 秒。
      if (d.duration) {
        s.audio_duration = Number(d.duration);
        const budget = Number(s.duration_seconds) || 5;
        if (Number(d.duration) > budget + 0.3) s.duration_seconds = Math.min(12, Math.ceil(Number(d.duration)));
      }
      paintAudio(idx); paintRail(); paintBar();
      setCell(idx, 'audio', 'ok', '已就绪');
      track('audio', idx, d.audio, { text: s.narration, duration: d.duration, voice: s.voice || S.settings.voice }, '旁白');
      logLine('第 ' + idx + ' 幕旁白完成（' + Number(d.duration || 0).toFixed(1) + 's）');
      noteEngine(d, '第 ' + idx + ' 幕旁白');
      return true;
    } catch (e) {
      setCell(idx, 'audio', 'err', '失败');
      logLine('第 ' + idx + ' 幕旁白失败：' + humanError(e), 'err');
      toast('第 ' + idx + ' 幕旁白失败：' + humanError(e), true);
      return false;
    }
  }

  async function submitVideo(idx, extra) {
    const s = sceneByIndex(idx);
    if (!s) return null;
    const d = await postJson('/api/shot/video', shotPayload(idx, Object.assign({
      prompt: s.motion_prompt || '',
      duration: Number(s.duration_seconds) || 5,
      camera: s.camera || '', motion: Number(s.motion) || 0,
    }, extra || {})));
    noteEngine(d, '第 ' + idx + ' 幕镜头');
    return d.job_id;
  }

  async function genVideo(idx) {
    if (!needKey()) return false;
    try { await ensureSession(); } catch (e) { toast('创建会话失败：' + humanError(e), true); return false; }
    const s = sceneByIndex(idx);
    if (!s) return false;
    if (!asset('images', idx)) { toast('先给第 ' + idx + ' 幕生成首帧，再生成镜头', true); return false; }
    S.ui.stageNote = '第 ' + idx + ' 幕 · 生成镜头';
    setCell(idx, 'video', 'running', '提交中…');
    paintBar();
    try {
      const job = await submitVideo(idx);
      logLine('第 ' + idx + ' 幕镜头已提交，等待厂商出片…');
      const r = await pollJobs([{ job, idx, kind: 'video' }]);
      return Boolean(r[idx]);
    } catch (e) {
      setCell(idx, 'video', 'err', '失败');
      logLine('第 ' + idx + ' 幕镜头提交失败：' + humanError(e), 'err');
      toast('第 ' + idx + ' 幕镜头失败：' + humanError(e), true);
      return false;
    }
  }

  async function extendShot(idx) {
    if (!needKey()) return false;
    const s = sceneByIndex(idx);
    if (!s) return false;
    try { await ensureSession(); } catch (_) { return false; }
    setCell(idx, 'video', 'running', '延长中…');
    paintBar();
    logLine('第 ' + idx + ' 幕开始延长：抽上一段末帧续写 3 秒', 'warn');
    try {
      const d = await postJson('/api/shot/extend', shotPayload(idx, {
        prompt: s.motion_prompt || '', duration: 3,
        camera: s.camera || '', motion: Number(s.motion) || 0,
      }));
      const r = await pollJobs([{ job: d.job_id, idx, kind: 'extend' }]);
      return Boolean(r[idx]);
    } catch (e) {
      setCell(idx, 'video', 'err', '延长失败');
      logLine('第 ' + idx + ' 幕延长失败：' + humanError(e), 'err');
      return false;
    }
  }

  function paintParts(idx) {
    const head = document.querySelector('#shot-' + idx + ' [data-kind="video"] .cell-head');
    if (!head) return;
    const n = ((S.shots.parts || {})[String(idx)] || []).length;
    const old = head.querySelector('.tag-soft');
    if (n > 1) {
      if (old) old.textContent = n + ' 段';
      else head.insertAdjacentHTML('beforeend', '<span class="tag-soft">' + n + ' 段</span>');
    } else if (old) {
      old.remove();
    }
    const btn = document.querySelector('#shot-' + idx + ' [data-act="extend"]');
    if (btn) btn.disabled = !asset('videos', idx);
  }

  // 批量轮询：一屏多个镜头同时跑，只发一个请求
  function pollJobs(items) {
    return new Promise((resolve) => {
      const map = {};
      items.forEach((it) => { map[it.job] = it; });
      const results = {};
      const seen = {};   // 每条任务各自记「上一次的提示」，避免多任务互相刷日志
      const deadline = Date.now() + 20 * 60 * 1000;
      const tick = async () => {
        const ids = Object.keys(map);
        if (!ids.length) { resolve(results); return; }
        if (Date.now() > deadline) {
          ids.forEach((id) => { results[map[id].idx] = false; });
          resolve(results);
          return;
        }
        try {
          const d = await getJson('/api/jobs?ids=' + encodeURIComponent(ids.join(',')));
          const jobs = d.jobs || {};
          ids.forEach((id) => {
            const job = jobs[id] || { status: 'failed', error: '任务丢失' };
            const it = map[id];
            if (job.status === 'queued' || job.status === 'running') {
              const msg = job.message || '';
              setCell(it.idx, it.kind === 'video' ? 'video' : 'video', 'running',
                it.kind === 'extend' ? '延长中…' : (msg ? msg.replace(/第 \d+ 幕：?/, '') : '生成中…'));
              if (msg && msg !== seen[id]) {
                seen[id] = msg;
                logLine('第 ' + it.idx + ' 幕：' + msg);
              }
              return;
            }
            delete map[id];
            if (job.status === 'completed') {
              if (it.kind === 'extend') {
                const list = (S.shots.parts || {})[String(it.idx)] || [];
                const n = job.parts || list.length + 1;
                S.shots.parts[String(it.idx)] = new Array(n).fill({});
                S.shots.videos[String(it.idx)] = { url: job.url, t: Date.now(), duration: job.duration };
                logLine('第 ' + it.idx + ' 幕已延长到 ' + n + ' 段（全片 ' +
                        Number(job.duration || 0).toFixed(1) + 's）', 'ok');
              } else {
                S.shots.videos[String(it.idx)] = { url: job.url, t: Date.now(), duration: job.duration };
                logLine('第 ' + it.idx + ' 幕镜头完成（' + Number(job.duration || 5).toFixed(1) + 's）', 'ok');
              }
              const sc = sceneByIndex(it.idx) || {};
              track(it.kind === 'extend' ? 'extend' : 'video', it.idx, job.url, {
                motion_prompt: sc.motion_prompt || '', camera: sc.camera || '',
                motion: sc.motion || 0, duration: job.duration,
                narration: sc.narration || '', segments: job.parts || 1,
              }, it.kind === 'extend' ? '镜头延长' : '分镜镜头');
              paintVideo(it.idx); paintParts(it.idx); paintRail(); paintBar();
              setCell(it.idx, 'video', 'ok', '已就绪');
              results[it.idx] = true;
            } else {
              const lost = job.status === 'lost' || /重启/.test(job.error || '');
              setCell(it.idx, 'video', 'err', lost ? '已中断' : '失败');
              logLine('第 ' + it.idx + ' 幕' + (lost ? '因服务重启中断' : '失败') + '：' +
                      (job.error || '未知原因') +
                      (lost ? '（已出好的素材仍在会话里，重跑这一幕即可）' : ''),
                      lost ? 'warn' : 'err');
              results[it.idx] = false;
            }
          });
          if (!Object.keys(map).length) { resolve(results); return; }
        } catch (_) { /* 网络抖动继续 */ }
        setTimeout(tick, 1200);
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
    const o = order();
    logLine('开始并行推进：画面 → 旁白 → 镜头（已完成的不动）');
    try {
      // 1. 画面：并发提交，谁先好先显示
      S.ui.stageNote = '并行生成画面';
      paintBar();
      const imgs = o.filter((idx) => !asset('images', idx));
      if (imgs.length) {
        logLine('画面：' + imgs.length + ' 幕同时开始');
        await Promise.allSettled(imgs.map((idx) => genImage(idx, 1)));
      }
      if (S.ui.stop) { logLine('已暂停', 'warn'); return; }

      // 2. 旁白
      S.ui.stageNote = '并行合成旁白';
      paintBar();
      const auds = o.filter((idx) => !asset('audios', idx) && (sceneByIndex(idx) || {}).narration);
      if (auds.length) {
        logLine('旁白：' + auds.length + ' 幕同时开始');
        await Promise.allSettled(auds.map((idx) => genAudio(idx, false)));
      }
      if (S.ui.stop) { logLine('已暂停', 'warn'); return; }

      // 3. 镜头：一次全部提交，统一轮询
      S.ui.stageNote = '并行生成镜头';
      paintBar();
      const vids = o.filter((idx) => !asset('videos', idx) && asset('images', idx));
      if (vids.length) {
        const items = [];
        for (const idx of vids) {
          setCell(idx, 'video', 'running', '提交中…');
          try {
            const job = await submitVideo(idx);
            items.push({ job, idx, kind: 'video' });
          } catch (e) {
            setCell(idx, 'video', 'err', '失败');
            logLine('第 ' + idx + ' 幕提交失败：' + humanError(e), 'err');
          }
        }
        logLine('镜头：' + items.length + ' 幕已排队（服务端最多同时 2 路）');
        if (items.length) {
          const r = await pollJobs(items);
          const bad = items.filter((it) => r[it.idx] === false);
          if (bad.length) toast('有 ' + bad.length + ' 幕镜头失败，原因见日志', true);
        }
      }

      // 4. 合成
      const allVideos = o.every((idx) => asset('videos', idx));
      if (!S.ui.stop && allVideos) {
        logLine('全部镜头就绪，开始合成');
        await composeFinal(true);
      }
    } finally {
      S.ui.running = false;
      S.ui.stageNote = S.shots.final ? '成片已合成' : '等待开始';
      paintBar();
    }
  }

  function composePayload() {
    const o = order();
    return {
      session_id: S.sessionId, ratio: S.settings.ratio, subtitle: S.settings.subtitle,
      tone: S.settings.tone, api_key: mediaKey(), resolution: S.settings.resolution,
      subtitle_pos: S.settings.subtitle, subtitle_size: S.settings.subSize,
      subtitle_style: S.settings.subStyle || 'classic',
      label: !!S.settings.labelOn, transition: S.settings.transition,
      fit_audio: !!S.settings.fitAudio, bgm_volume: Number(S.settings.bgmVolume),
      clean_export: !!S.settings.cleanExport,
      subtitle_bi: !!S.settings.subBilingual,
      duck: S.settings.duck !== false,
      voice_volume: Number(S.settings.voiceVolume) || 0,
      intro_title: String(S.settings.introTitle || '').trim(),
      intro_subtitle: String(S.settings.introSub || '').trim(),
      outro_text: String(S.settings.outroText || '').trim(),
      scenes: o.map((idx) => {
        const s = sceneByIndex(idx) || {};
        return {
          index: idx, narration: s.narration || '', image_prompt: '', motion_prompt: '',
          duration_seconds: Number(s.duration_seconds) || 5,
        };
      }),
    };
  }

  async function composeFinal(auto) {
    if (!S.sessionId) { toast('还没有可合成的素材', true); return; }
    const o = order();
    const missing = o.filter((idx) => !asset('videos', idx));
    if (missing.length) { toast('第 ' + missing.join('、') + ' 幕还没有镜头', true); return; }
    S.ui.stageNote = '合成成片';
    paintBar();
    logLine('合成中：拼接镜头、对齐旁白与字幕…');
    try {
      const d = await postJson('/api/compose', composePayload());
      S.shots.final = { url: d.url, t: Date.now() };
      S.shots.finalClean = d.clean_url ? { url: d.clean_url, t: Date.now() } : null;
      S.shots.srt = d.srt_url || null;
      showFinal(d.url, d.duration, d);
      track('final', null, d.url, {
        duration: d.duration, mode: d.mode, note: d.note, size_text: d.size_text,
        topic: S.topic, clean_url: d.clean_url || null, srt_url: d.srt_url || null,
        scenes: o.map((idx) => { const sc = sceneByIndex(idx) || {}; return { idx, narration: sc.narration || '', image_prompt: sc.image_prompt || '' }; }),
      }, '成片');
      paintRail(); paintBar();
      logLine('成片完成（' + d.duration + 's · ' + d.mode + '）：' + (d.note || ''), 'ok');
      toast(auto ? '成片已生成，可在右侧播放' : '合成完成');
      loadGallery();
    } catch (e) {
      logLine('合成失败：' + humanError(e), 'err');
      toast('合成失败：' + humanError(e), true);
    }
  }

  function showFinal(url, duration, d) {
    $('player').src = url;
    $('videoBlock').classList.remove('hidden');
    const mode = d && d.mode ? (d.mode === 'copy' ? '无损直出（流拷贝）' : '编码一次 · crf 16') : 'H.264';
    $('videoSpec').textContent = (duration ? duration + ' 秒 · ' : '') + mode +
      (d && d.size_text ? ' · ' + d.size_text : '');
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
    const cleanBtn = $('cleanBtn');
    if (cleanBtn) {
      if (S.shots.finalClean) {
        cleanBtn.hidden = false;
        cleanBtn.classList.remove('hidden');
        $('cleanLink').href = S.shots.finalClean.url;
        $('cleanLink').setAttribute('download', 'aigc-clean-' + (S.sessionId || 'video') + '.mp4');
      } else {
        cleanBtn.hidden = true;
        cleanBtn.classList.add('hidden');
      }
    }
    const srtLink = $('srtLink');
    if (srtLink) {
      if (S.shots.srt) { srtLink.hidden = false; srtLink.classList.remove('hidden'); srtLink.href = S.shots.srt; }
      else { srtLink.hidden = true; srtLink.classList.add('hidden'); }
    }
  }

  // ---------------------------------------------------------------- 幕序操作
  function persistOrder(next) {
    S.shots.meta = S.shots.meta || {};
    S.shots.meta.order = next;
    if (S.sessionId) {
      postJson('/api/shot/order', { session_id: S.sessionId, order: next }).catch(() => {});
    }
  }

  function moveShot(idx, delta) {
    const o = order().slice();
    const pos = o.indexOf(idx);
    const to = pos + delta;
    if (pos < 0 || to < 0 || to >= o.length) return;
    o.splice(to, 0, o.splice(pos, 1)[0]);
    persistOrder(o);
    reRenderBoard();
    logLine('第 ' + idx + ' 幕已' + (delta < 0 ? '上移' : '下移'));
  }

  function dupShot(idx) {
    const src = sceneByIndex(idx);
    if (!src) return;
    const copy = JSON.parse(JSON.stringify(src));
    S.plan.scenes.push(copy);
    const n = S.plan.scenes.length;
    persistOrder(order().concat([n]));
    reRenderBoard();
    logLine('已复制第 ' + idx + ' 幕为新的一幕（第 ' + n + ' 幕，需重新出图出片）', 'warn');
    $('mainSub').textContent = '已复制一幕，记得给它生成画面与镜头';
  }

  function delShot(idx) {
    if ((S.plan.scenes || []).length <= 1) { toast('至少保留一幕', true); return; }
    if (!confirm('删除第 ' + idx + ' 幕？该幕的素材会留在会话里，但不再参与合成。')) return;
    const o = order().filter((x) => x !== idx);
    S.shots.meta = S.shots.meta || {};
    S.shots.meta.order = o;
    persistOrder(o);
    reRenderBoard();
    logLine('第 ' + idx + ' 幕已从成片顺序中移除', 'warn');
  }

  // ---------------------------------------------------------------- 方案生成
  function planPayload() {
    const s = S.settings;
    return {
      topic: S.brief.slice(0, 300), brief: S.brief, purpose: 'brand',
      style: s.style, ratio: s.ratio, scenes: s.scenes, tone: s.tone,
      subtitle: s.subtitle, voice: s.voice, api_key: s.mediaKey,
      llm: { preset: s.preset, base_url: s.base, model: s.model, api_key: s.llmKey },
      roles: Object.keys(S.roles).filter((k) => S.roles[k]),
    };
  }

  async function startPlan() {
    if (!S.brief.trim()) { toast('先写一句创意描述', true); return; }
    S.script = null; S.scriptText = '';
    if (S.backendOk === false) { toast(OFFLINE_MSG, true); return; }
    stopTimers();
    S.topic = S.brief.trim();
    S.plan = null; S.planId = null; S.planStatus = 'running'; S.steps = [];
    S.planT0 = Date.now();
    S.activeRole = 'director'; S.stepCount = -1;
    S.taskId = null; S.taskStatus = 'idle'; S.fallback = false;
    S.sessionId = null;
    // 已改名或刚新建的空白创作继续用同一个云端项目，避免作品库里留下空条目
    if (!S.cloudProjectId || (!S.projectTitle && !S.projectJustCreated)) {
      S.cloudProjectId = null; S.cloudProjectPromise = null;
    }
    S.shots = { images: {}, candidates: {}, audios: {}, videos: {}, endframes: {}, refs: {},
                parts: {}, final: null, finalClean: null, picked: {}, srt: null, meta: {}, variants: {} };
    S.ui = { running: false, stop: false, status: {}, logs: [], lastJobMsg: '',
             stageNote: '', advOpen: {}, saveTimer: null };
    $('player').removeAttribute('src');
    if ($('player').load) $('player').load();
    syncProjectTitle();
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
      const data = await postJson('/api/plan', planPayload());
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
        const d = await getJson('/api/plan/' + encodeURIComponent(S.planId));
        S.steps = d.steps || [];
        S.activeRole = d.active_role || '';
        if (d.status === 'completed') {
          S.planStatus = 'completed';
          S.plan = d.plan;
          S.stepCount = S.steps.length;
          if (d.degraded) toast('策划模型不可用，已自动改用内置模板：' + (d.error || '请检查密钥'), true);
          try { await ensureSession(true); await reloadSession(); } catch (_) {}
          await ensureCloudProject();
          // 新建的空白项目沿用同一个 id，方案就绪后把标题/brief/方案回写一遍
          if (S.cloudProjectId && cloudOn()) {
            try {
              await Cloud.saveProject({ id: S.cloudProjectId, topic: projectTitleText(), brief: S.brief,
                                        settings: S.settings, plan: S.plan });
            } catch (_) { /* 留痕失败不影响出片 */ }
          }
          S.projectJustCreated = false;
          renderRoles();
          renderThread(true);
          $('mainSub').textContent = '方案已就绪：可逐幕调参，也可一键跑完';
          $('taskPill').textContent = '待生成';
          $('taskPill').className = 'pill';
          updatePills();
          if (S.oneClick) {
            setTimeout(() => { if (S.planStatus === 'completed' && !S.ui.running) runAll(); }, 700);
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
        if (S.steps.length !== S.stepCount) {
          S.stepCount = S.steps.length;
          renderThread(true);
        }
        // 让「慢」看得见：显示累计耗时，避免被误判为卡死
        const local = Math.max(0, Math.round((Date.now() - (S.planT0 || Date.now())) / 1000));
        const sec = Number.isFinite(d.elapsed) ? Math.max(local, d.elapsed) : local;
        const meta = ROLE_META[S.activeRole];
        const who = meta ? meta.name : '创作团队';
        $('barStage').textContent = who + ' 正在工作 · 已 ' + sec + ' 秒';
        const spin = $('planSpin');
        if (spin) spin.textContent = sec ? ' 已 ' + sec + 's' : '';
        if (sec >= 60) {
          $('mainSub').textContent = '模型推理较慢（已 ' + sec + ' 秒）：单个角色最长 150 秒，超时会自动降级为内置模板';
        } else {
          $('mainSub').textContent = '团队正在接力策划…';
        }
        renderRoles();
      } catch (_) { /* 继续 */ }
      S.planTimer = setTimeout(pollPlan, 900);
    })();
  }

  async function rerunRole(role) {
    if (!S.plan) return;
    if (!S.settings.base || !S.settings.model) { toast('请先在右侧配置策划模型', true); return; }
    toast('正在重跑 ' + (ROLE_META[role] || {}).name + '…');
    try {
      const data = await postJson('/api/agent', {
        role, topic: S.topic, brief: S.brief, purpose: 'brand',
        style: S.settings.style, ratio: S.settings.ratio, scenes: S.settings.scenes,
        tone: S.settings.tone, plan: S.plan, api_key: S.settings.mediaKey,
        llm: { preset: S.settings.preset, base_url: S.settings.base, model: S.settings.model, api_key: S.settings.llmKey },
      });
      S.plan = data.plan;
      const i = S.steps.findIndex((x) => x.role === role);
      if (i >= 0) S.steps[i] = data.entry; else S.steps.push(data.entry);
      cloudSyncProject();
      renderThread(true);
      toast((ROLE_META[role] || {}).name + ' 已更新');
    } catch (e) {
      toast('重跑失败：' + humanError(e), true);
    }
  }

  function renderTaskStages(idx, status) {
    $('taskStages').innerHTML = STAGES.map((s, i) =>
      '<div class="task-stage' + (i < idx ? ' done' : (i === idx && status === 'running' ? ' active' : '')) + '">' +
      '<span class="dot"></span>' + esc(s.label) + '</div>'
    ).join('');
  }

  function stopTimers() {
    if (S.timer) { clearTimeout(S.timer); S.timer = null; }
    if (S.planTimer) { clearTimeout(S.planTimer); S.planTimer = null; }
    S.planStatus = S.planStatus === 'running' ? 'idle' : S.planStatus;
  }

  // ---------------------------------------------------------------- 我的创作库（云端 · 按账号隔离）
  let galleryDelTimer = null;
  const LIB_LABEL = {
    image: '分镜首帧', endframe: '分镜尾帧', card: '抽卡候选', audio: '旁白',
    video: '分镜镜头', extend: '镜头延长', final: '成片', pick: '选用候选',
  };

  function libRecordHtml(r, url) {
    const p = r.payload || {};
    const text = [p.image_prompt, p.end_prompt, p.narration, p.motion_prompt]
      .filter(Boolean).join(' · ').slice(0, 200);
    let media = '';
    if (url && /^(image|endframe|card|pick)$/.test(r.kind)) {
      media = '<img src="' + esc(url) + '" alt="' + esc(r.label || '素材') + '" loading="lazy">';
    } else if (url && r.kind === 'audio') {
      media = '<audio controls preload="none" src="' + esc(url) + '"></audio>';
    } else if (url) {
      media = '<video controls playsinline preload="none" src="' + esc(url) + '"></video>';
    }
    const meta = r.scene_idx != null ? '第 ' + r.scene_idx + ' 幕' : '';
    return '<div class="lib-rec">' +
      '<div class="lib-rec-head"><b>' + esc(r.label || LIB_LABEL[r.kind] || r.kind) + '</b>' +
      '<span>' + esc(meta) + ' · ' + fmtTime(r.created_at) + '</span></div>' +
      (text ? '<p>' + esc(text) + '</p>' : '') + media + '</div>';
  }

  async function loadGallery() {
    const list = $('galleryList');
    if (!list) return;
    const btn = $('galleryRefresh');
    if (btn) btn.disabled = true;
    try {
      if (!cloudOn()) {
        $('galleryCount').textContent = '';
        list.innerHTML = '<span class="empty">登录后才能看到你自己的创作记录</span>';
        return;
      }
      const projects = await Cloud.listProjects(50);
      const records = await Cloud.listRecords();
      const grouped = {};
      records.forEach((r) => { (grouped[r.project_id] = grouped[r.project_id] || []).push(r); });
      const paths = records.filter((r) => r.storage_path).map((r) => r.storage_path);
      const urls = paths.length ? await Cloud.signedUrls(paths, 3600) : [];
      const urlOf = (r) => r.storage_path ? (urls[paths.indexOf(r.storage_path)] || '') : '';

      $('galleryCount').textContent = projects.length ? String(projects.length) : '';
      if (!projects.length) {
        list.innerHTML = '<span class="empty">还没有创作记录。出片后这里只显示你自己的项目。</span>';
        return;
      }
      list.innerHTML = projects.map((p) => {
        const rs = grouped[p.id] || [];
        const finals = rs.filter((r) => r.kind === 'final');
        const fin = finals[finals.length - 1];
        const others = rs.filter((r) => r !== fin);
        const furl = fin ? urlOf(fin) : '';
        const brief = String(p.topic || (p.brief || '').slice(0, 60) || '未命名创作');
        return '<div class="gallery-item cloud-item">' +
          '<button type="button" class="gallery-del" data-gdel="' + esc(p.id) + '" title="删除这条创作及其全部记录">删除</button>' +
          (furl ? '<video src="' + esc(furl) + '" controls playsinline preload="metadata"></video>'
                : '<div class="gallery-ph">尚未合成成片 · 可展开查看分镜与素材</div>') +
          '<div class="gallery-topic">' + esc(brief) +
          (fin && fin.payload && fin.payload.mode === 'copy' ? ' <span class="tag-soft">无损</span>' : '') + '</div>' +
          '<div class="gallery-foot"><span>' + fmtTime(p.created_at) + ' · ' + rs.length + ' 条记录</span>' +
          (fin && fin.payload && fin.payload.duration ? '<b>' + Number(fin.payload.duration).toFixed(1) + 's</b>' : '') + '</div>' +
          '<details class="lib-details"><summary>分镜 / 抽卡 / 旁白 / 镜头（' + others.length + '）</summary>' +
          '<div class="lib-records">' + (others.length
            ? others.map((r) => libRecordHtml(r, urlOf(r))).join('')
            : '<span class="empty">暂无过程记录</span>') + '</div></details></div>';
      }).join('');
    } catch (e) {
      list.innerHTML = '<span class="empty">创作库加载失败：' + esc(humanError(e)) + '</span>';
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  function loadLibrary() { return loadGallery(); }

  // 作品库删除：第一次点进入确认态（4 秒后自动复位），第二次点才真删
  async function deleteGalleryProject(id, btn) {
    if (!id || !cloudOn()) { toast('请先登录，再管理自己的创作', true); return; }
    const card = btn.closest('.gallery-item');
    if (btn.dataset.confirm !== '1') {
      document.querySelectorAll('#galleryList [data-gdel]').forEach((b) => {
        b.dataset.confirm = '';
        b.textContent = '删除';
        const c = b.closest('.gallery-item');
        if (c) c.classList.remove('confirm-del');
      });
      btn.dataset.confirm = '1';
      btn.textContent = '确认删除？';
      if (card) card.classList.add('confirm-del');
      clearTimeout(galleryDelTimer);
      galleryDelTimer = setTimeout(() => {
        btn.dataset.confirm = '';
        btn.textContent = '删除';
        if (card) card.classList.remove('confirm-del');
      }, 4000);
      return;
    }
    clearTimeout(galleryDelTimer);
    btn.disabled = true;
    btn.textContent = '删除中…';
    try {
      await Cloud.deleteProject(id);
      // 删的正是当前创作：断开引用，避免后续把新内容写进已删除的项目
      if (S.cloudProjectId === id) {
        S.cloudProjectId = null; S.cloudProjectPromise = null;
        S.projectJustCreated = false;
        S.projectTitle = ''; store.set('aigc.project.title', '');
        syncProjectTitle();
      }
      toast('已删除这条创作及其全部记录');
      await loadGallery();
    } catch (e) {
      toast('删除失败：' + humanError(e), true);
      btn.disabled = false;
      btn.dataset.confirm = '';
      btn.textContent = '删除';
      if (card) card.classList.remove('confirm-del');
    }
  }

  window.onCloudSignOut = function () {
    clearStoredKeys();
    S.cloudProjectId = null;
    S.plan = null; S.sessionId = null;
    location.reload();
  };

  // ---------------------------------------------------------------- 资产库（生成图沉淀）
  const MEDIA_FILTERS = [['all', '全部'], ['image', '图片'], ['video', '视频'], ['audio', '音频']];
  const ASSET_FILTERS = [['all', '全部分类'], ['image', '分镜首帧'], ['card', '抽卡候选'],
    ['endframe', '分镜尾帧'], ['canvas', '画布出图'], ['video', '分镜镜头'], ['extend', '延长镜头'],
    ['canvas_video', '画布视频'], ['audio', '旁白配音'], ['final', '成片'], ['upload', '手动上传']];
  const AST = { items: [], total: 0, counts: {}, mediaCounts: {}, catMedia: {},
    media: 'all', cat: 'all', q: '', timer: null, confirmDel: '', pickScene: null,
    usage: { bytes: 0, count: 0, max: 300 }, selected: new Set() };

  async function refreshAssetBadge() {
    try {
      const d = await getJson('/api/library?limit=1');
      AST.total = d.all_total || 0; AST.counts = d.counts || {};
      const b = $('assetCount');
      if (b) b.textContent = AST.total ? String(AST.total) : '';
    } catch (_) { /* 离线或旧后端时忽略 */ }
  }

  function assetCardHtml(a) {
    const media = a.media || 'image';
    const tags = [a.category_name || ({ video: '视频', audio: '音频' }[media] || '图片')];
    if (media !== 'audio') {
      if (a.engine === 'free') tags.push('免费引擎');
      else if (a.model) tags.push(a.model);
      else if (a.engine === 'vendor') tags.push('真实模型');
    } else if (a.model) tags.push(a.model);
    if (a.ratio) tags.push(a.ratio);
    const del = AST.confirmDel === a.id;
    const ext = media === 'video' ? '.mp4' : (media === 'audio' ? '.mp3' : '.png');
    let thumb;
    if (media === 'video') {
      thumb = '<a class="asset-thumb video" href="' + esc(a.url) + '" target="_blank" rel="noopener" title="新标签播放 / 悬停预览">' +
        '<video src="' + esc(a.url) + '" muted loop playsinline preload="metadata"></video>' +
        '<span class="asset-play">▶</span>' +
        (a.favorite ? '<span class="asset-star" title="已收藏">★</span>' : '') + '</a>';
    } else if (media === 'audio') {
      thumb = '<a class="asset-thumb audio" href="' + esc(a.url) + '" target="_blank" rel="noopener" title="新标签播放音频">' +
        '<span class="asset-aud">♪</span><span class="asset-aud-t">音频素材</span>' +
        (a.favorite ? '<span class="asset-star" title="已收藏">★</span>' : '') + '</a>';
    } else {
      thumb = '<a class="asset-thumb" href="' + esc(a.url) + '" target="_blank" rel="noopener" title="新标签查看原图">' +
        '<img src="' + esc(a.url) + '" alt="' + esc(a.label || '资产') + '" loading="lazy" />' +
        (a.favorite ? '<span class="asset-star" title="已收藏">★</span>' : '') + '</a>';
    }
    const acts = [];
    if (media === 'image') {
      acts.push('<button class="asset-act primary" data-aact="ref" title="' +
        (AST.pickScene ? '只绑定给第 ' + AST.pickScene + ' 幕，再出图/尾帧会参考它的角色与风格' : '设为全局参考图，之后出图会参考它的角色与风格') + '">' +
        (AST.pickScene ? '设为第 ' + AST.pickScene + ' 幕参考图' : '设为参考图') + '</button>');
    }
    if (media === 'audio') {
      acts.push('<button class="asset-act primary" data-aact="bgm" title="复制为当前创作台的背景音乐，合成时自动压低并闪避旁白">设为 BGM</button>');
    }
    acts.push('<a class="asset-act" href="' + esc(a.url) + '" download="' + esc((a.label || 'asset') + '-' + a.id + ext) + '">下载</a>');
    if (a.prompt) acts.push('<button class="asset-act" data-aact="copy">复制词</button>');
    acts.push('<button class="asset-act" data-aact="fav" title="收藏后不会被自动清理">' + (a.favorite ? '取消收藏' : '收藏') + '</button>');
    acts.push('<button class="asset-act danger' + (del ? ' confirm' : '') + '" data-aact="del">' + (del ? '确认删除？' : '删除') + '</button>');
    const picked = AST.selected.has(a.id);
    return '<article class="asset-card' + (picked ? ' picked' : '') + '" data-id="' + esc(a.id) + '" data-media="' + esc(media) + '">' +
      '<label class="asset-pick" title="勾选后可批量删除"><input type="checkbox" data-apick' + (picked ? ' checked' : '') + ' /><span>选</span></label>' +
      thumb +
      '<div class="asset-body">' +
        '<div class="asset-tags">' + tags.filter(Boolean).map((t) => '<span>' + esc(t) + '</span>').join('') + '</div>' +
        '<p class="asset-prompt" title="' + esc(a.prompt || a.label || '') + '">' + esc(a.prompt || a.label || '无提示词') + '</p>' +
        '<div class="asset-meta"><span>' + esc(a.source || '') + (a.scene_index ? ' · 第 ' + a.scene_index + ' 幕' : '') +
          '</span><span>' + esc(fmtTime(a.created_at)) + '</span></div>' +
        '<div class="asset-acts">' + acts.join('') + '</div>' +
      '</div></article>';
  }

  function renderAssetFilters() {
    const mediaBox = $('assetMedia');
    if (mediaBox) {
      mediaBox.innerHTML = MEDIA_FILTERS.map(([k, t]) => {
        const n = k === 'all' ? AST.total : (AST.mediaCounts[k] || 0);
        return '<button class="asset-chip' + (AST.media === k ? ' on' : '') + '" data-amedia="' + k + '">' +
          esc(t) + '<b>' + n + '</b></button>';
      }).join('');
    }
    const box = $('assetFilters');
    if (!box) return;
    const list = ASSET_FILTERS.filter(([k]) => {
      if (k === 'all') return true;
      if (AST.media !== 'all' && AST.catMedia[k] && AST.catMedia[k] !== AST.media) return false;
      return (AST.counts[k] || 0) > 0;
    });
    box.innerHTML = list.map(([k, t]) => {
      const n = k === 'all'
        ? (AST.media === 'all' ? AST.total : (AST.mediaCounts[AST.media] || 0))
        : (AST.counts[k] || 0);
      return '<button class="asset-chip' + (AST.cat === k ? ' on' : '') + '" data-acat="' + k + '">' +
        esc(t) + (n ? '<b>' + n + '</b>' : '') + '</button>';
    }).join('');
  }

  function updateAssetBulk() {
    const n = AST.selected.size;
    const del = $('assetBatchDel');
    if (del) {
      del.textContent = '批量删除' + (n ? ' (' + n + ')' : '');
      del.disabled = !n;
    }
    const all = $('assetSelAll');
    if (all) {
      const every = AST.items.length > 0 && AST.items.every((a) => AST.selected.has(a.id));
      all.textContent = every ? '取消全选' : '全选本页';
    }
    const usage = $('assetUsage');
    if (usage) {
      const u = AST.usage || {};
      const mb = (Number(u.bytes || 0) / 1048576).toFixed(1);
      usage.textContent = '已用 ' + mb + ' MB · ' + Number(u.count || AST.total || 0) + '/' + Number(u.max || 300) + ' 个' +
        (n ? (' · 已勾选 ' + n + ' 个') : '');
    }
  }

  function renderAssets() {
    renderAssetFilters();
    const grid = $('assetGrid');
    if (!grid) return;
    const sum = $('assetSummary');
    const mname = (MEDIA_FILTERS.find(([k]) => k === AST.media) || [])[1] || '素材';
    if (sum) sum.textContent = AST.pickScene
      ? '为第 ' + AST.pickScene + ' 幕选择参考图：点任意图片上的「设为第 ' + AST.pickScene + ' 幕参考图」'
      : (AST.total
        ? ('共 ' + AST.total + (AST.media === 'all' ? ' 个素材' : ' 个' + mname) + '（图 / 视频 / 配音 / 成片），可设参考图、设 BGM、下载或删除')
        : '生成过的图 / 视频 / 配音 / 成片会自动储存在这里，跨会话、重启后仍在');
    updateAssetBulk();
    if (!AST.items.length) {
      grid.innerHTML = '<div class="asset-empty">' + (AST.q || AST.cat !== 'all' || AST.media !== 'all'
        ? '这个筛选下没有素材，换个类型或关键词试试'
        : '资产库还是空的。生成一张首帧 / 抽卡 / 尾帧 / 画布出图，或跑一个镜头 / 配音 / 成片，就会自动储存在这里。') + '</div>';
      return;
    }
    grid.innerHTML = AST.items.map(assetCardHtml).join('');
  }

  async function loadAssets(showLoading) {
    const grid = $('assetGrid');
    if (!grid) return;
    if (showLoading !== false) grid.innerHTML = '<div class="asset-empty">加载中…</div>';
    AST.confirmDel = '';
    try {
      const qs = new URLSearchParams({ category: AST.cat, media: AST.media, q: AST.q, limit: '150' });
      const d = await getJson('/api/library?' + qs.toString());
      AST.items = d.items || [];
      AST.total = d.all_total || 0;
      AST.counts = d.counts || {};
      AST.mediaCounts = d.media_counts || {};
      AST.catMedia = d.category_media || {};
      AST.usage = d.usage || { bytes: 0, count: AST.total, max: 300 };
      const b = $('assetCount'); if (b) b.textContent = AST.total ? String(AST.total) : '';
      renderAssets();
    } catch (e) {
      const raw = String((e && e.message) || '');
      const hint = /接口不存在（404）|Failed to fetch|NetworkError|load failed/i.test(raw)
        ? '服务正在重启或网络抖动，稍等片刻点重试' : '';
      grid.innerHTML = '<div class="asset-empty">资产库加载失败：' + esc(humanError(e)) +
        (hint ? '<br><small>' + esc(hint) + '</small>' : '') +
        '<br><button class="asset-act primary" data-alib="retry" style="margin-top:10px">重新加载</button></div>';
    }
  }

  function openAssets(pickScene) {
    const m = $('assetModal'); if (!m) return;
    AST.pickScene = pickScene || null;
    m.classList.remove('hidden');
    const a = $('assetAuto'); if (a) a.checked = libAutoOn();
    const imp = $('assetImport'); if (imp) imp.classList.toggle('hidden', !S.sessionId);
    if (pickScene) {
      const sum = $('assetSummary');
      if (sum) sum.textContent = '为第 ' + pickScene + ' 幕选择参考图：点任意图片上的「设为第 ' + pickScene + ' 幕参考图」';
    }
    loadAssets();
  }
  function closeAssets() {
    const m = $('assetModal'); if (m) m.classList.add('hidden');
    AST.pickScene = null;
  }

  async function assetApplyRef(id) {
    try {
      if (!S.sessionId) await ensureSession();
      const idx = AST.pickScene || 0;
      const d = await postJson('/api/library/apply', { id, session_id: S.sessionId, kind: 'ref', scene: idx });
      if (idx) {
        S.shots.refs = Object.assign({}, S.shots.refs, { ['s' + idx]: { name: d.file, url: d.url, t: Date.now() } });
        toast('第 ' + idx + ' 幕已绑定参考图：再出首帧 / 尾帧都会参考它，跨镜头不换脸');
        logLine('第 ' + idx + ' 幕绑定参考图（来自资产库）');
        closeAssets();
        if (typeof reRenderBoard === 'function') reRenderBoard();
        return;
      }
      S.shots.refs = Object.assign({}, S.shots.refs, { main: { name: d.file, url: d.url, t: Date.now() } });
      if (typeof reRenderBoard === 'function') reRenderBoard();
      toast('已设为全局参考图：之后生成的每一幕都会参考这张图（单幕可再单独覆盖）');
      logLine('从资产库设为全局参考图');
      loadAssets(false);
    } catch (e) { toast('设为参考图失败：' + humanError(e), true); }
  }

  async function assetApplyBgm(id) {
    try {
      if (!S.sessionId) await ensureSession();
      const d = await postJson('/api/library/apply', { id, session_id: S.sessionId, kind: 'audio' });
      const nm = $('bgmName'); if (nm) nm.textContent = d.file || 'bgm.mp3';
      toast('已设为当前创作台的背景音乐，合成时会自动压低并闪避旁白');
      logLine('从资产库设为背景音乐');
      loadAssets(false);
    } catch (e) { toast('设为 BGM 失败：' + humanError(e), true); }
  }

  async function assetClick(id, act) {
    const it = AST.items.find((x) => x.id === id);
    if (!it) return;
    if (act === 'ref') { assetApplyRef(id); return; }
    if (act === 'bgm') { assetApplyBgm(id); return; }
    if (act === 'copy') {
      const txt = it.prompt || it.label || '';
      try { await navigator.clipboard.writeText(txt); toast('提示词已复制'); }
      catch (_) { toast('复制失败，请手动复制提示词', true); }
      return;
    }
    if (act === 'fav') {
      try {
        const d = await postJson('/api/library/favorite', { id });
        it.favorite = Boolean(d.item && d.item.favorite);
        renderAssets();
        toast(it.favorite ? '已收藏，不会被自动清理' : '已取消收藏');
      } catch (e) { toast('操作失败：' + humanError(e), true); }
      return;
    }
    if (act === 'del') {
      if (AST.confirmDel !== id) {
        AST.confirmDel = id; renderAssets();
        toast('再点一次「确认删除？」才会删除');
        return;
      }
      try {
        await postJson('/api/library/delete', { id });
        AST.confirmDel = '';
        toast('已从资产库删除');
        loadAssets(false);
      } catch (e) { toast('删除失败：' + humanError(e), true); }
    }
  }

  async function assetImportSession() {
    if (!S.sessionId) { toast('当前还没有生成过图片', true); return; }
    try {
      const d = await postJson('/api/library/import-session?session_id=' + encodeURIComponent(S.sessionId), {});
      toast(d.added ? ('已补存 ' + d.added + ' 张到资产库') : '当前会话的图都已在资产库里');
      loadAssets(false);
    } catch (e) { toast('补存失败：' + humanError(e), true); }
  }

  async function assetUploadFiles(files) {
    const list = Array.from(files || []);
    if (!list.length) return;
    let ok = 0;
    for (const f of list) {
      try {
        const fd = new FormData(); fd.append('file', f);
        const res = await fetch('/api/library/upload', { method: 'POST', body: fd, headers: apiHeaders() });
        await readJson(res, '上传失败');
        ok += 1;
      } catch (e) { toast('上传 ' + f.name + ' 失败：' + humanError(e), true); }
    }
    if (ok) { toast('已存入资产库 ' + ok + ' 张'); loadAssets(false); }
  }

  function bindAssets() {
    if (!$('assetModal')) return;
    $('openAssets').addEventListener('click', () => openAssets());
    $('assetClose').addEventListener('click', closeAssets);
    $('assetModal').addEventListener('click', (e) => { if (e.target.closest('[data-aclose]')) closeAssets(); });
    $('assetMedia').addEventListener('click', (e) => {
      const b = e.target.closest('[data-amedia]'); if (!b) return;
      AST.media = b.dataset.amedia; AST.cat = 'all'; loadAssets();
    });
    $('assetFilters').addEventListener('click', (e) => {
      const b = e.target.closest('[data-acat]'); if (!b) return;
      AST.cat = b.dataset.acat; loadAssets();
    });
    // 视频素材：鼠标悬停静音预览，移开暂停复位
    const grid = $('assetGrid');
    grid.addEventListener('mouseover', (e) => {
      const v = e.target.closest('.asset-thumb.video');
      const vid = v && v.querySelector('video');
      if (vid && vid.paused) { const p = vid.play(); if (p && p.catch) p.catch(() => {}); }
    });
    grid.addEventListener('mouseout', (e) => {
      const v = e.target.closest('.asset-thumb.video');
      const vid = v && v.querySelector('video');
      if (vid && !v.contains(e.relatedTarget)) { vid.pause(); try { vid.currentTime = 0; } catch (_) {} }
    });
    $('assetSearch').addEventListener('input', (e) => {
      clearTimeout(AST.timer);
      AST.timer = setTimeout(() => { AST.q = e.target.value.trim(); loadAssets(); }, 260);
    });
    $('assetAuto').addEventListener('change', (e) => {
      store.set('aigc.assets.auto', e.target.checked ? '1' : '0');
      toast(e.target.checked ? '已开启：生成图片会自动存入资产库' : '已关闭自动存入：可在资产库里手动补存当前会话图片');
    });
    $('assetImport').addEventListener('click', assetImportSession);
    $('assetUpload').addEventListener('change', (e) => { assetUploadFiles(e.target.files); e.target.value = ''; });
    $('assetGrid').addEventListener('click', (e) => {
      if (e.target.closest('[data-alib="retry"]')) { loadAssets(); return; }
      const btn = e.target.closest('[data-aact]'); if (!btn) return;
      const card = btn.closest('.asset-card'); if (!card) return;
      assetClick(card.dataset.id, btn.dataset.aact);
    });
    const gridBox = $('assetGrid');
    gridBox.addEventListener('change', (e) => {
      const cb = e.target.closest('[data-apick]'); if (!cb) return;
      const card = cb.closest('.asset-card'); if (!card) return;
      if (cb.checked) AST.selected.add(card.dataset.id); else AST.selected.delete(card.dataset.id);
      card.classList.toggle('picked', cb.checked);
      updateAssetBulk();
    });
    const selAll = $('assetSelAll');
    if (selAll) selAll.addEventListener('click', () => {
      const every = AST.items.length > 0 && AST.items.every((a) => AST.selected.has(a.id));
      AST.items.forEach((a) => { if (every) AST.selected.delete(a.id); else AST.selected.add(a.id); });
      renderAssets();
    });
    const batchDel = $('assetBatchDel');
    if (batchDel) batchDel.addEventListener('click', async () => {
      const ids = Array.from(AST.selected);
      if (!ids.length) { toast('先勾选要删除的素材', true); return; }
      batchDel.disabled = true;
      try {
        const d = await postJson('/api/library/delete-batch', { ids });
        AST.selected.clear();
        const cnt = Number(d && (d.count != null ? d.count : (Array.isArray(d.deleted) ? d.deleted.length : d.deleted))) || ids.length;
        toast('已批量删除 ' + cnt + ' 个素材');
        loadAssets(false);
        refreshAssetBadge();
      } catch (e) {
        toast('批量删除失败：' + humanError(e), true);
        updateAssetBulk();
      }
    });
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && $('assetModal') && !$('assetModal').classList.contains('hidden')) closeAssets();
    });
  }

  // ---------------------------------------------------------------- P7 角色库 / 分镜助手 / 素材库 / 多语言
  function renderRolesLib() {
    const box = $('rolesBox'); if (!box) return;
    const list = S.rolesLib || [];
    const cnt = $('roleCount'); if (cnt) cnt.textContent = list.length + ' 个';
    if (!list.length) {
      box.innerHTML = '<p class="pnote">还没有角色卡：填好名称、音色、语速后保存，写旁白时可一键套用（形象参考图/描述可选）。</p>';
      return;
    }
    box.innerHTML = list.map((r) => {
      const refs = Array.isArray(r.refs) && r.refs.length ? r.refs : (r.ref ? [{ url: r.ref, weight: 0.8 }] : []);
      const avatar = refs.length
        ? '<span class="role-avas">' + refs.slice(0, 3).map((x) =>
            '<img src="' + esc(x.url || x) + '" alt="' + esc(r.name) + '" title="一致性权重 ' + Number(x.weight || 0.8).toFixed(1) + '" />').join('') + '</span>'
        : '<span class="role-ava">' + esc((r.name || '角').slice(0, 1)) + '</span>';
      return '<div class="role-card" data-rid="' + esc(r.id) + '">' +
        '<div class="role-card-main">' + avatar +
          '<div><b>' + esc(r.name) + '</b><span>' + esc(r.voice) + ' · ' + Number(r.speed || 1).toFixed(2) + '×' +
            (r.prompt ? ' · ' + esc(String(r.prompt).slice(0, 34)) : '') + '</span></div>' +
        '</div>' +
        '<div class="role-card-ops">' +
          '<button class="mini" type="button" data-role-apply="' + esc(r.id) + '" title="套用音色/语速/形象到创作台">套用</button>' +
          '<button class="mini" type="button" data-role-del="' + esc(r.id) + '" title="删除角色卡">删除</button>' +
        '</div></div>';
    }).join('');
  }

  async function loadRolesLib() {
    try {
      const d = await getJson('/api/roles');
      S.rolesLib = Array.isArray(d.items) ? d.items : [];
    } catch (_) { S.rolesLib = S.rolesLib || []; }
    renderRolesLib();
    if (S.plan) reRenderBoard();
  }

  async function loadRoleAssets() {
    try {
      const d = await getJson('/api/library?media=image&limit=40');
      S.roleAssets = Array.isArray(d.items) ? d.items : [];
    } catch (_) { S.roleAssets = S.roleAssets || []; }
    const sel = $('roleRefAsset');
    const multi = $('roleRefAssets');
    const optsHtml = (S.roleAssets || []).map((a) => {
      const label = String(a.label || a.prompt || '资产图片').replace(/\s+/g, ' ').slice(0, 22);
      return '<option value="' + esc(a.id) + '">' + esc(label) + '</option>';
    }).join('');
    if (sel) {
      const cur = sel.value;
      sel.innerHTML = '<option value="">不设形象参考图</option>' + optsHtml;
      if (cur && Array.from(sel.options).some((o) => o.value === cur)) sel.value = cur;
    }
    if (multi) multi.innerHTML = optsHtml;
  }

  async function saveRoleFromPanel() {
    const name = (($('roleName') && $('roleName').value) || '').trim().slice(0, 16);
    if (!name) { toast('先给角色起个名字，如：小美', true); if ($('roleName')) $('roleName').focus(); return; }
    const voice = (($('roleVoice') && $('roleVoice').value) || S.settings.voice || '').trim();
    if (!voice) { toast('先选择角色音色', true); return; }
    const speed = Math.max(0.5, Math.min(2, Number(($('roleSpeed') && $('roleSpeed').value) || S.settings.speed || 1) || 1));
    const prompt = (($('roleDesc') && $('roleDesc').value) || '').trim().slice(0, 200);
    const ref_asset = ($('roleRefAsset') && $('roleRefAsset').value) || '';
    const multiSel = $('roleRefAssets');
    let ref_assets = [];
    if (multiSel) ref_assets = Array.from(multiSel.selectedOptions || []).map((o) => o.value).filter(Boolean).slice(0, 4);
    const wtRaw = (($('roleRefWeights') && $('roleRefWeights').value) || '').trim();
    const ref_weights = wtRaw ? wtRaw.split(/[,，\s]+/).map((x) => Number(x)).filter((x) => Number.isFinite(x)).slice(0, 4) : [];
    const btn = $('roleSaveBtn'); if (btn) btn.disabled = true;
    try {
      const d = await postJson('/api/roles/save', { name, voice, speed, prompt, ref_asset, ref_assets, ref_weights });
      const item = (d && d.item) || { name, voice, speed, prompt };
      toast('已保存角色「' + item.name + '」：写旁白/配音时可一键套用');
      if ($('roleName')) $('roleName').value = '';
      if ($('roleDesc')) $('roleDesc').value = '';
      logLine('角色库已保存角色「' + item.name + '」：' + voice + ' · ' + speed.toFixed(2) + '×');
      await loadRolesLib();
    } catch (e) { toast('保存角色失败：' + humanError(e), true); }
    finally { if (btn) btn.disabled = false; }
  }

  async function applyRoleById(rid) {
    const r = (S.rolesLib || []).find((x) => x.id === rid);
    if (!r) return;
    S.settings.voice = r.voice || S.settings.voice;
    S.settings.speed = Number(r.speed || 1) || 1;
    saveSetting('voice', S.settings.voice);
    saveSetting('speed', S.settings.speed);
    const vs = $('voiceSelect'); if (vs && r.voice) vs.value = r.voice;
    const vsp = $('voiceSpeed'); if (vsp) vsp.value = String(S.settings.speed);
    if (S.plan && Array.isArray(S.plan.scenes)) {
      S.plan.scenes.forEach((sc) => {
        if (!sc) return;
        sc.voice = r.voice || sc.voice;
        sc.speed = Number(r.speed || 1) || 1;
        sc.role = r.name;
        if (r.prompt) {
          const tag = String(r.prompt).slice(0, 12);
          if (!String(sc.image_prompt || '').includes(tag)) {
            sc.image_prompt = ((sc.image_prompt || '').trim() ? String(sc.image_prompt).trim() + ', ' : '') + r.prompt;
          }
        }
      });
      reRenderBoard();
      scheduleSaveScene();
    }
    if (r.ref) {
      try {
        if (!S.sessionId) await ensureSession();
        const res = await fetch(r.ref, { cache: 'no-store' });
        if (res.ok) {
          const blob = await res.blob();
          const fd = new FormData();
          fd.append('file', blob, 'role-' + String(r.id || 'x') + '.png');
          const up = await fetch('/api/upload/' + encodeURIComponent(S.sessionId) + '?kind=ref', {
            method: 'POST', body: fd, headers: apiHeaders(),
          });
          const d = await readJson(up, '角色参考图上传失败');
          if (d && d.file) {
            S.shots.refs = Object.assign({}, S.shots.refs, { main: Object.assign({}, d.file, { t: Date.now() }) });
            if (S.plan) reRenderBoard();
          }
        }
      } catch (_) { /* 形象参考图失败不影响角色音色套用 */ }
    }
    toast('已套用角色「' + r.name + '」：音色 ' + esc(r.voice) + ' · 语速 ' + Number(r.speed || 1).toFixed(2) + '×' +
      (r.ref ? ' · 已设形象参考图' : '') + (r.prompt && S.plan ? ' · 形象描述已追加到画面提示词' : ''));
    logLine('已套用角色卡「' + r.name + '」：' + r.voice + ' · ' + Number(r.speed || 1).toFixed(2) + '×');
  }

  async function deleteRoleById(rid) {
    const r = (S.rolesLib || []).find((x) => x.id === rid);
    try {
      await postJson('/api/roles/delete', { id: rid });
      toast('已删除角色「' + ((r && r.name) || '角色') + '」');
      await loadRolesLib();
    } catch (e) { toast('删除角色失败：' + humanError(e), true); }
  }

  // ---------------------------------------------------------------- P13 剧本级 Agent
  function scriptCard(d) {
    if (!d) return '';
    const chars = d.characters || [];
    const scenes = d.scenes || [];
    const chips = chars.map((c) => {
      const st = c.matched ? '<em>' + (c.created ? '已建卡' : '已匹配角色卡') + (c.ref ? ' · 带形象图' : '') + '</em>'
        : '<em>未建卡</em>';
      return '<span class="char-chip ' + (c.matched ? 'matched' : 'new') + '" title="' + esc(c.description || c.appearance || '') + '">' +
        '<b>' + esc(c.name) + '</b>' + esc(c.voice_hint || '') + st + '</span>';
    }).join('');
    const items = scenes.map((sc, i) => {
      const who = (sc.characters || []).map((n) => '<span class="script-scene-who">' + esc(n) + '</span>').join('');
      const tuned = (sc._tuned || 0) > 0 ? '<span class="script-scene-tuned" title="本幕已精修">精修 ×' + sc._tuned + '</span>' : '';
      return '<div class="script-scene" data-script-scene="' + (i + 1) + '">' +
        '<div class="script-scene-head"><span class="script-scene-no">' + (i + 1) + '</span>' +
        '<span class="script-scene-tag">' + esc(sc.shot || '中景') + ' · ' + esc(sc.camera || '') + ' · ' + Number(sc.duration_seconds || 5) + 's</span>' + who + tuned +
        '<button class="btn ghost mini-btn script-scene-alt" type="button" data-script-alt="' + i + '" title="保留台词与角色，只换一套构图与运镜">换个画面</button></div>' +
        '<p class="script-speech">' + esc(sc.narration || '（无台词，按画面叙事）') + '</p>' +
        '<div class="script-prompt" contenteditable="true" spellcheck="false" data-script-prompt="' + i + '" title="点击直接编辑画面提示词">' + esc(sc.image_prompt || '') + '</div></div>';
    }).join('');
    const tunedCount = scenes.reduce((n, x) => n + ((x._tuned || 0) > 0 ? 1 : 0), 0);
    return '<div class="msg bot"><div class="avatar">剧</div><div class="bubble"><div class="script-card" id="scriptCard">' +
      '<div class="script-head"><span class="agent-tag">SCRIPT</span>' +
      '<span class="script-title">' + esc(d.title || '剧本拆解') + '</span>' +
      '<span class="pill ok">' + esc(d.engine || '内置模板') + '</span>' +
      '<span class="agent-cost">' + scenes.length + ' 幕 · ' + chars.length + ' 角色' +
        (tunedCount ? ' · 已精修 ' + tunedCount + ' 幕' : '') + '</span></div>' +
      '<div class="script-meta"><b>内核：</b>' + esc(d.logline || '—') + '<br>' +
      '<b>风格 / 画幅：</b>' + esc(d.style || '') + ' · ' + esc(d.ratio || '') +
      '　<b>对白：</b>' + scenes.reduce((n, x) => n + ((x.dialogue || []).length), 0) + ' 句</div>' +
      '<div class="script-chars">' + (chips || '<span class="pnote">未识别到明确角色，将按旁白叙事处理</span>') + '</div>' +
      '<div class="script-acts">' +
        '<button class="btn primary" id="scriptApplyRun" type="button">套用并开始生成</button>' +
        '<button class="btn ghost" id="scriptApply" type="button">仅套用分镜</button>' +
        '<button class="btn ghost" id="scriptToCanvas" type="button">生成到画布</button>' +
        '<button class="btn ghost" id="scriptRetry" type="button">重新拆解</button>' +
      '</div>' +
      '<div class="script-scenes">' + items + '</div>' +
      '</div></div></div>';
  }

  // P15 剧本分镜逐幕精修：换个画面（保留台词/角色，只换构图与运镜）+ 直接编辑画面提示词
  function bindScriptCard() {
    const card = $('scriptCard');
    if (!card) return;
    if ($('scriptApplyRun')) $('scriptApplyRun').addEventListener('click', () => scriptApply(true));
    if ($('scriptApply')) $('scriptApply').addEventListener('click', () => scriptApply(false));
    if ($('scriptToCanvas')) $('scriptToCanvas').addEventListener('click', scriptToCanvas);
    if ($('scriptRetry')) $('scriptRetry').addEventListener('click', () => { setComposerMode('script'); runScriptBreakdown(); });
    card.querySelectorAll('[data-script-alt]').forEach((b) => {
      b.addEventListener('click', () => rewriteScriptScene(Number(b.dataset.scriptAlt), b));
    });
    card.querySelectorAll('[data-script-prompt]').forEach((el) => {
      const i = Number(el.dataset.scriptPrompt);
      el.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); el.blur(); }
      });
      const markTuned = () => {
        const d = S.script;
        const sc = d && d.scenes && d.scenes[i];
        if (!sc) return;
        sc._tuned = (sc._tuned || 0) + 1;
        const box = el.closest('.script-scene');
        if (box) {
          box.classList.add('tuned', 'flash');
          box.dataset.tuned = String(sc._tuned);
          setTimeout(() => box.classList.remove('flash'), 900);
          const head = box.querySelector('.script-scene-head');
          const altBtn = head && head.querySelector('[data-script-alt]');
          if (head) {
            let tag = head.querySelector('.script-scene-tuned');
            if (!tag) {
              tag = document.createElement('span');
              tag.className = 'script-scene-tuned';
              tag.title = '本幕已精修';
              head.insertBefore(tag, altBtn || null);
            }
            tag.textContent = '精修 ×' + sc._tuned;
          }
        }
        updateScriptCost();
      };
      const commit = (silent) => {
        const d = S.script;
        const sc = d && d.scenes && d.scenes[i];
        if (!sc) return;
        const val = (el.textContent || '').replace(/\s+/g, ' ').trim();
        if (!val || val === String(sc.image_prompt || '').trim()) return;
        sc.image_prompt = val;
        if (!el.dataset.counted) {
          el.dataset.counted = '1';
          markTuned();
          logLine('第 ' + (i + 1) + ' 幕画面提示词已手动修改', 'ok');
          if (!silent) toast('第 ' + (i + 1) + ' 幕提示词已更新');
        }
      };
      el.addEventListener('focus', () => {
        el.dataset.orig = (el.textContent || '').trim();
        el.dataset.counted = '';
      });
      el.addEventListener('input', () => { commit(false); });
      el.addEventListener('blur', () => {
        const d = S.script;
        const sc = d && d.scenes && d.scenes[i];
        if (!sc) return;
        const val = (el.textContent || '').replace(/\s+/g, ' ').trim();
        if (!val) { el.textContent = String(sc.image_prompt || el.dataset.orig || ''); return; }
        el.textContent = val;
        commit(true);
      });
    });
  }

  function updateScriptCost() {
    const d = S.script;
    const card = $('scriptCard');
    if (!d || !card) return;
    const scenes = d.scenes || [];
    const tuned = scenes.reduce((n, x) => n + ((x._tuned || 0) > 0 ? 1 : 0), 0);
    const cost = card.querySelector('.agent-cost');
    if (cost) {
      cost.textContent = scenes.length + ' 幕 · ' + (d.characters || []).length + ' 角色' +
        (tuned ? ' · 已精修 ' + tuned + ' 幕' : '');
    }
  }

  function reRenderScriptCard(focusIdx) {
    const old = $('scriptCard');
    if (!old || !S.script) return;
    const tmp = document.createElement('div');
    tmp.innerHTML = scriptCard(S.script);
    const node = tmp.querySelector('#scriptCard');
    if (!node) return;
    old.replaceWith(node);
    bindScriptCard();
    if (typeof focusIdx === 'number') {
      const box = node.querySelector('[data-script-scene="' + (focusIdx + 1) + '"]');
      if (box) {
        box.classList.add('flash');
        try { box.scrollIntoView({ block: 'nearest' }); } catch (_) {}
        setTimeout(() => box.classList.remove('flash'), 900);
      }
    }
  }

  async function rewriteScriptScene(i, btn) {
    const d = S.script;
    const sc = d && d.scenes && d.scenes[i];
    if (!sc || (btn && btn.disabled)) return;
    if (S.backendOk === false) { toast(OFFLINE_MSG, true); return; }
    const label = btn ? btn.textContent : '';
    if (btn) { btn.disabled = true; btn.textContent = '换画面中…'; }
    try {
      const r = await postJson('/api/script/rewrite-scene', {
        scene: sc, script: S.scriptText || '', style: d.style || S.settings.style,
        ratio: d.ratio || S.settings.ratio, tone: S.settings.tone || 'warm', instruction: '',
        api_key: S.settings.mediaKey,
        llm: { preset: S.settings.preset, base_url: S.settings.base, model: S.settings.model, api_key: S.settings.llmKey },
      });
      const next = (r && r.scene) || {};
      if (!next.image_prompt) throw new Error('未返回新的画面方案');
      d.scenes[i] = Object.assign({}, sc, next, { _tuned: (sc._tuned || 0) + 1 });
      reRenderScriptCard(i);
      logLine('第 ' + (i + 1) + ' 幕已换画面：' + (next.shot || '') + ' · ' + (next.camera || '') + '（' + ((r && r.engine) || '内置模板') + '）', 'ok');
      toast('第 ' + (i + 1) + ' 幕已换画面：' + (next.shot || '') + ' · ' + (next.camera || ''));
    } catch (e) {
      if (btn && btn.isConnected) { btn.disabled = false; btn.textContent = label || '换个画面'; }
      toast('换画面失败：' + humanError(e), true);
    }
  }

  function setComposerMode(mode) {
    S.mode = mode === 'script' ? 'script' : 'topic';
    const comp = $('composer');
    if (comp) comp.classList.toggle('script-mode', S.mode === 'script');
    const tb = $('topicBox'), sb = $('scriptBox'), tags = $('topicTags');
    if (tb) tb.classList.toggle('hidden', S.mode === 'script');
    if (sb) sb.classList.toggle('hidden', S.mode !== 'script');
    if (tags) tags.classList.toggle('hidden', S.mode === 'script');
    document.querySelectorAll('.mode-tab').forEach((b) => b.classList.toggle('active', b.dataset.mode === S.mode));
    const hint = $('modeHint');
    if (hint) hint.textContent = S.mode === 'script' ? '长文本 → 自动拆幕 · 识别角色 · 保留对白' : '一句话创意，团队接力出方案';
    if (S.mode === 'script') {
      const st = $('scriptText');
      if (st) { st.dispatchEvent(new Event('input')); st.focus(); }
    } else {
      const br = $('brief');
      if (br) br.dispatchEvent(new Event('input'));
    }
  }

  async function runScriptBreakdown() {
    const ta = $('scriptText');
    const text = ((ta && ta.value) || '').trim();
    if (!text) { toast('先粘贴剧本或文案', true); if (ta) ta.focus(); return; }
    if (S.scriptBusy) return;
    if (S.backendOk === false) { toast(OFFLINE_MSG, true); return; }
    S.scriptBusy = true;
    stopTimers();
    S.scriptText = text; S.brief = text; S.topic = text.replace(/\s+/g, ' ').slice(0, 18) || '剧本拆解';
    S.script = null; S.plan = null; S.planId = null; S.steps = []; S.planStatus = 'idle';
    S.taskId = null; S.taskStatus = 'idle'; S.sessionId = null;
    const btn = $('scriptGo');
    if (btn) { btn.disabled = true; btn.textContent = '拆解中'; }
    $('mainSub').textContent = '剧本 Agent 正在拆幕、提取角色与对白…';
    renderThread(true);
    try {
      const d = await postJson('/api/script/breakdown', {
        script: text, title: '', style: S.settings.style, ratio: S.settings.ratio,
        scenes: S.settings.scenes, tone: S.settings.tone,
        auto_roles: !!($('scriptAutoRoles') && $('scriptAutoRoles').checked),
        api_key: S.settings.mediaKey,
        llm: { preset: S.settings.preset, base_url: S.settings.base, model: S.settings.model, api_key: S.settings.llmKey },
      });
      S.script = d;
      S.topic = d.title || '剧本创作';
      S.planStatus = 'idle';
      $('mainSub').textContent = '剧本已拆成 ' + (d.scenes || []).length + ' 幕：确认后套用到创作台或画布';
      renderThread(true);
      logLine('剧本拆解完成：' + (d.scenes || []).length + ' 幕 · ' + (d.characters || []).length + ' 角色（' + (d.engine || '内置模板') + '）', 'ok');
      toast('已拆解 ' + (d.scenes || []).length + ' 幕' + (d.roles_created ? '，自动新建 ' + d.roles_created + ' 个角色卡' : ''));
      if (d.roles_created) { loadRolesLib(); loadRoleAssets(); }
    } catch (e) {
      $('mainSub').textContent = '剧本拆解失败';
      toast('剧本拆解失败：' + humanError(e), true);
    } finally {
      S.scriptBusy = false;
      if (btn) { btn.disabled = false; btn.textContent = '拆解'; }
    }
  }

  async function uploadScriptRoleRefs(d, scenes) {
    const byName = {};
    (d.characters || []).forEach((c) => { if (c && c.name) byName[c.name] = c; });
    const uploads = scenes.filter((s) => s.role && byName[s.role] && byName[s.role].ref);
    for (const s of uploads) {
      const c = byName[s.role];
      try {
        const res = await fetch(c.ref, { cache: 'no-store' });
        if (!res.ok) continue;
        const blob = await res.blob();
        const fd = new FormData();
        fd.append('file', blob, 'role-' + String(c.role_id || 'x') + '.png');
        const up = await fetch('/api/upload/' + encodeURIComponent(S.sessionId) + '?kind=ref&scene=' + s.index, {
          method: 'POST', body: fd, headers: apiHeaders(),
        });
        const out = await readJson(up, '角色参考图上传失败');
        if (out && out.file) {
          S.shots.refs = Object.assign({}, S.shots.refs, { ['s' + s.index]: Object.assign({}, out.file, { t: Date.now() }) });
        }
      } catch (_) { /* 单个角色参考图失败不影响套用 */ }
    }
  }

  function scriptToPlan(d) {
    const camMap = { '缓慢推近': 'push', '缓慢拉远': 'pull', '横向跟拍': 'pan_r', '向右横摇': 'pan_r',
      '左摇': 'pan_l', '环绕主体': 'orbit', '轻微环绕': 'orbit', '跟随': 'follow', '手持轻晃': 'handheld',
      '上摇跟拍': 'tilt_up', '下摇': 'tilt_down', '固定机位': 'static', '升降': 'crane' };
    const byName = {};
    (d.characters || []).forEach((c) => { if (c && c.name) byName[c.name] = c; });
    const scenes = (d.scenes || []).map((sc, i) => {
      const roleName = sc.role || ((sc.characters || [])[0] || '');
      const ch = byName[roleName] || null;
      let prompt = String(sc.image_prompt || '').trim();
      if (ch && ch.role_prompt) {
        const tag = String(ch.role_prompt).slice(0, 12);
        if (tag && prompt.indexOf(tag) < 0) prompt = (prompt ? prompt + ', ' : '') + ch.role_prompt;
      }
      return {
        index: i + 1, narration: sc.narration || '', image_prompt: prompt,
        motion_prompt: sc.motion_prompt || '', duration_seconds: Number(sc.duration_seconds) || 5,
        camera: sc.camera_key || camMap[sc.camera] || 'push', motion: 0, shot: sc.shot || '',
        emotion: sc.emotion || '', role: roleName || '', voice: sc.voice || ((ch || {}).voice) || '',
        speed: 1, characters: sc.characters || [], dialogue: sc.dialogue || [], variants: [], variant: 0,
      };
    });
    return { scenes, byName };
  }

  async function scriptApply(andRun) {
    const d = S.script;
    if (!d) { toast('先生成一份剧本拆解结果', true); return; }
    stopTimers();
    const title = String(d.title || '剧本创作').slice(0, 40);
    const built = scriptToPlan(d);
    const scenes = built.scenes;
    S.topic = title; S.brief = S.scriptText || S.brief;
    // 已有别的项目且不是刚新建的空项目时，另起一个云端项目，避免覆盖旧作品
    if (!S.projectJustCreated && S.cloudProjectId && S.projectTitle && S.projectTitle !== title) {
      S.cloudProjectId = null; S.cloudProjectPromise = null;
    }
    S.projectTitle = title;
    store.set('aigc.project.title', title);
    syncProjectTitle();
    S.planStatus = 'completed'; S.planT0 = Date.now(); S.fallback = d.engine !== '模型拆解';
    S.qc = { busy: false, data: null };
    S.sessionId = null; S.taskId = null; S.taskStatus = 'idle';
    S.shots = { images: {}, candidates: {}, audios: {}, videos: {}, endframes: {}, refs: {},
                parts: {}, final: null, finalClean: null, picked: {}, srt: null, meta: {}, variants: {} };
    S.ui = { running: false, stop: false, status: {}, logs: [], lastJobMsg: '',
             stageNote: '', advOpen: {}, saveTimer: null };
    const primaryVoice = (scenes.find((s) => s.voice) || {}).voice || S.settings.voice || '';
    S.plan = {
      topic: title, brief: S.brief, style: d.style || S.settings.style, ratio: d.ratio || S.settings.ratio,
      scenes,
      director: { logline: d.logline || '', visual_tone: d.style || '',
        structure: scenes.map((s, i) => '第 ' + (i + 1) + ' 幕：' + (s.shot || '')), audience_hook: '' },
      screenwriter: { scenes: scenes.map((s) => ({ index: s.index, narration: s.narration, emotion: s.emotion })) },
      casting: {}, audio: { voice_id: primaryVoice },
      script: { title, logline: d.logline || '', characters: d.characters || [], engine: d.engine || '内置模板' },
      trace: [],
    };
    const cast = (d.characters || []).filter((c) => c && c.name && c.voice).slice(0, 4)
      .map((c) => ({ name: String(c.name).slice(0, 12), voice: c.voice }));
    if (cast.length) { S.settings.cast = cast; saveSetting('cast', cast); renderCastRows(); }
    S.steps = [
      { role: 'screenwriter', title: '剧本拆解（' + (d.engine || '内置模板') + '）',
        text: '片名：' + title + '\n内核：' + (d.logline || '—') + '\n角色：' +
          ((d.characters || []).map((c) => c.name + (c.matched ? '（角色卡）' : '')).join('、') || '无') +
          '\n共 ' + scenes.length + ' 幕，对白已按「角色名：台词」保留。', data: d },
      { role: 'storyboard', title: '分镜设计（' + scenes.length + ' 幕）',
        text: scenes.map((s) => s.index + '. [' + (s.shot || '') + ' · ' + (s.camera || '') + '] ' +
          (s.image_prompt || '').slice(0, 90) + '…').join('\n'), data: { scenes } },
    ];
    renderRoles(); renderThread(true); updatePills(); paintBar();
    $('mainSub').textContent = '剧本已拆成 ' + scenes.length + ' 幕：可逐幕调整，也可一键生成';
    $('taskPill').textContent = '待生成'; $('taskPill').className = 'pill';
    $('videoBlock').classList.add('hidden');
    try { await ensureSession(true); await reloadSession(); } catch (_) {}
    await uploadScriptRoleRefs(d, scenes);
    scheduleSaveScene();
    try { await ensureCloudProject(); } catch (_) {}
    if (S.cloudProjectId && cloudOn()) {
      try {
        await Cloud.saveProject({ id: S.cloudProjectId, topic: projectTitleText(), brief: S.brief,
                                  settings: S.settings, plan: S.plan });
      } catch (_) { /* 留痕失败不影响出片 */ }
    }
    S.projectJustCreated = false;
    updateGenerateBtn();
    reRenderBoard();
    const refCount = scenes.filter((s) => S.shots.refs && S.shots.refs['s' + s.index]).length;
    logLine('剧本「' + title + '」套用到创作台：' + scenes.length + ' 幕' +
      (cast.length ? '，' + cast.length + ' 个角色音色' : '') + (refCount ? '，' + refCount + ' 幕绑定角色形象图' : ''), 'ok');
    toast('已套用剧本分镜：' + scenes.length + ' 幕' + (cast.length ? '，' + cast.length + ' 个角色已同步配音' : ''));
    if (andRun) setTimeout(() => { if (!S.ui.running) runAll(); }, 350);
  }

  async function scriptToCanvas() {
    const d = S.script;
    if (!d) { toast('先生成一份剧本拆解结果', true); return; }
    const btn = $('scriptToCanvas');
    if (btn) { btn.disabled = true; btn.textContent = '正在生成画布…'; }
    let win = null;
    try { win = window.open('', '_blank'); } catch (_) {}
    try {
      const r = await postJson('/api/script/to-canvas', {
        title: d.title || '剧本分镜', style: d.style || S.settings.style, ratio: d.ratio || S.settings.ratio,
        scenes: d.scenes || [], characters: d.characters || [],
      });
      window.__lastScriptCanvas = r;
      if (win && r.url) { try { win.location.href = r.url; } catch (_) {} }
      else if (r.url) { try { window.open(r.url, '_blank'); } catch (_) {} }
      toast('已生成剧本画布：' + r.scenes + ' 幕 / ' + r.nodes + ' 个节点' + (r.refs_bound ? ' / 绑定 ' + r.refs_bound + ' 张角色图' : ''));
      logLine('剧本已落到画布：' + r.nodes + ' 个节点，' + r.refs_bound + ' 张角色参考图', 'ok');
    } catch (e) {
      if (win) { try { win.close(); } catch (_) {} }
      toast('生成画布失败：' + humanError(e), true);
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = '生成到画布'; }
    }
  }

  // ---------------------------------------------------------------- P14 成片质检
  const QC_LABEL = { error: '问题', warn: '注意', ok: '通过', idle: '未生成' };

  function renderQc() {
    const box = $('qcResult'), pill = $('qcPill');
    if (!box) return;
    const d = S.qc.data;
    if (!d) {
      if (pill) { pill.textContent = '未检查'; pill.className = 'pill'; }
      box.innerHTML = '<p class="pnote">生成画面 / 配音 / 镜头后点检查：自动识别黑屏、长时间静止、无声、音画时长不匹配与未绑角色参考图；只读分析，不改动素材。</p>';
      return;
    }
    const sm = d.summary || {};
    const grade = d.grade || 'N/A';
    if (pill) {
      pill.textContent = grade === 'N/A' ? '无素材' : ('评级 ' + grade + ' · ' + d.score + ' 分');
      pill.className = 'pill ' + (grade === 'A' ? 'ok' : (grade === 'B' ? 'run' : (grade === 'N/A' ? '' : 'low')));
    }
    let html = '<div class="qc-top"><div class="qc-score ' + esc(grade) + '"><b>' + (grade === 'N/A' ? '—' : esc(String(d.score))) + '</b><span>' + esc(grade) + '</span></div>' +
      '<div class="qc-top-main"><p>' + esc(d.message || '') + '</p><div class="qc-stats">' +
      '<span class="qc-stat">镜头 ' + (sm.videos || 0) + '</span>' +
      '<span class="qc-stat">配音 ' + (sm.audios || 0) + '</span>' +
      '<span class="qc-stat err">问题 ' + (sm.errors || 0) + '</span>' +
      '<span class="qc-stat warn">注意 ' + (sm.warns || 0) + '</span>' +
      (d.final ? '<span class="qc-stat">含成片检查</span>' : '') +
      '</div></div></div>';
    if (d.suggestions && d.suggestions.length) {
      html += '<ul class="qc-sugs">' + d.suggestions.map((x) => '<li>' + esc(x) + '</li>').join('') + '</ul>';
    }
    if (sm.errors > 0) {
      html += '<div class="qc-acts"><button class="btn primary" id="qcFixAll" type="button">重做全部标红幕</button></div>';
    }
    if (d.final) {
      const f = d.final;
      const fi = (f.issues || []).map((x) => '<div class="qc-issue ' + esc(x.level) + '">' + esc(x.message) + '</div>').join('');
      html += '<div class="qc-final"><b>成片检查</b>：' + esc(f.duration || 0) + 's · ' + esc(f.width || 0) + '×' + esc(f.height || 0) +
        ' · ' + esc(f.fps || 0) + 'fps' + (f.mean_volume != null ? ' · 平均 ' + esc(f.mean_volume) + 'dB' : '') +
        (fi ? '<div class="qc-issues" style="margin-top:5px">' + fi + '</div>' : '<div class="pnote-inline">未发现画面/音量硬伤</div>') + '</div>';
    }
    const rows = d.scenes || [];
    if (!rows.length) {
      html += '<p class="pnote">还没有可检查的镜头或配音。</p>';
    } else {
      html += '<div class="qc-list">' + rows.map((r) => {
        const v = r.video || null;
        const head = '<div class="qc-scene-head"><b>第 ' + r.index + ' 幕</b>' +
          '<span class="qc-badge ' + esc(r.status) + '">' + esc(QC_LABEL[r.status] || r.status) + '</span>' +
          (v ? '<span class="qc-scene-tag">' + esc(v.duration) + 's · ' + esc(v.width) + '×' + esc(v.height) + ' · ' + esc(v.fps) + 'fps</span>' :
               (r.has_image ? '<span class="qc-scene-tag">仅首帧</span>' : '')) +
          ((r.audio || {}).duration ? '<span class="qc-scene-tag">配音 ' + esc(r.audio.duration) + 's</span>' : '') +
          '</div>';
        const iss = (r.issues || []).length
          ? '<div class="qc-issues">' + r.issues.map((x) => '<div class="qc-issue ' + esc(x.level) + '">' + esc(x.message) + '</div>').join('') + '</div>'
          : '<div class="pnote-inline">没有发现问题</div>';
        const acts = (r.actions || []).length
          ? '<div class="qc-acts">' + r.actions.map((a) => '<button class="mini go" type="button" data-qc-fix="' + r.index + '" data-qc-act="' + esc(a.act) + '">' + esc(a.label) + '</button>').join('') + '</div>'
          : '';
        return '<div class="qc-scene ' + esc(r.status) + '" data-qc-scene="' + r.index + '">' + head + iss + acts + '</div>';
      }).join('') + '</div>';
    }
    box.innerHTML = html;
  }

  async function runQc(silent) {
    if (!S.sessionId) { if (!silent) toast('还没有会话素材，先套用方案并生成画面/配音/镜头再质检', true); return; }
    if (S.qc.busy) return;
    S.qc.busy = true;
    const pill = $('qcPill');
    if (pill) { pill.textContent = '检查中…'; pill.className = 'pill run'; }
    try {
      const d = await getJson('/api/session/' + encodeURIComponent(S.sessionId) + '/qc');
      S.qc.data = d;
      renderQc();
      if (!silent) toast('质检完成：' + (d.grade === 'N/A' ? '暂无可检查素材' : ('评级 ' + d.grade + ' · ' + d.score + ' 分')));
      logLine('成片质检完成：' + d.grade + ' · ' + d.score + ' 分（问题 ' + ((d.summary || {}).errors || 0) + ' / 注意 ' + ((d.summary || {}).warns || 0) + '）', 'ok');
    } catch (e) {
      if (pill) { pill.textContent = '失败'; pill.className = 'pill low'; }
      if (!silent) toast('质检失败：' + humanError(e), true);
    } finally {
      S.qc.busy = false;
    }
  }

  async function fixQcScene(idx, act) {
    const s = sceneByIndex(idx);
    if (!s || !S.sessionId) return false;
    if (act === 'ref') {
      const r = (S.rolesLib || []).find((x) => x.name === s.role);
      if (!r) { toast('未找到角色卡「' + (s.role || '') + '」，请先在右侧角色库创建并绑定形象图', true); return false; }
      await applyRoleById(r.id);
      return true;
    }
    if (act === 'extend') { await extendShot(idx); return true; }
    if (act === 'audio') return await genAudio(idx, true);
    if (act === 'video' || act === 'redo') {
      if (act === 'redo' || !asset('images', idx)) {
        const okImg = await genImage(idx, 1);
        if (!okImg) return false;
      }
      if (act === 'redo' && (s.narration || '').trim()) {
        const okA = await genAudio(idx, false);
        if (!okA) return false;
      }
      return await genVideo(idx);
    }
    return false;
  }

  async function fixAllQc() {
    const d = S.qc.data;
    if (!d) return;
    const bad = (d.scenes || []).filter((r) => r.status === 'error');
    if (!bad.length) { toast('没有标红镜头需要重做'); return; }
    if (!confirm('将按顺序重做 ' + bad.length + ' 个标红镜头（每个镜头会重新出图/配音/出片，可能消耗额度），继续？')) return;
    toast('开始重做 ' + bad.length + ' 个标红镜头…');
    for (const r of bad) {
      const seen = {};
      for (const a of (r.actions || [])) {
        const act = a.act === 'audio' ? 'audio' : (a.act === 'video' ? 'redo' : a.act);
        if (seen[act]) continue;
        seen[act] = 1;
        await fixQcScene(r.index, act);
      }
    }
    await runQc(true);
    toast('标红镜头已按建议重做，质检结果已刷新');
  }

  // 分镜 AI 助手
  function sbRender() {
    const box = $('sbResult'); if (!box) return;
    const list = S.sb.scenes || [];
    if (!list.length) {
      box.innerHTML = '<p class="pnote">输入主题后点「生成分镜」，会给出每镜的台词、画面描述与运镜；可单镜重写后套用到创作台分镜。</p>';
      return;
    }
    box.innerHTML = '<div class="sb-toolbar">' +
      '<button class="btn primary" type="button" id="sbApplyAll" data-sb-apply-all="1">全部套用到分镜方案</button>' +
      '<button class="btn" type="button" id="sbCopy" data-sb-copy="1">复制脚本</button>' +
      '<button class="btn" type="button" data-sb-regen="1">换一批</button>' +
      '</div>' +
      list.map((sc, i) =>
        '<div class="sb-item" data-sbi="' + i + '">' +
          '<div class="sb-head"><b>第 ' + (i + 1) + ' 镜</b>' +
            '<span class="tag-soft">' + esc(sc.shot || '中景') + (sc.camera ? ' · ' + esc(sc.camera) : '') +
            ' · ' + Number(sc.duration_seconds || 5) + 's</span>' +
            '<button class="mini" type="button" data-sb-rewrite="' + (i + 1) + '">重写这一镜</button>' +
          '</div>' +
          '<p class="sb-line"><b>台词：</b>' + esc(sc.narration || '（无）') + '</p>' +
          '<p class="sb-line"><b>画面：</b>' + esc(sc.image_prompt || '') + '</p>' +
          '<p class="sb-line"><b>运镜：</b>' + esc(sc.motion_prompt || '') + '</p>' +
        '</div>').join('');
  }

  async function sbGenerate(rewriteIndex) {
    const topic = (($('sbTopic') && $('sbTopic').value) || '').trim() || (S.topic || '').trim();
    if (!topic) { toast('先输入一个主题，如：雨夜霓虹街道的赛博猫', true); if ($('sbTopic')) $('sbTopic').focus(); return; }
    if (S.sb.busy) return;
    S.sb.busy = true;
    const rewrite = Number(rewriteIndex) || 0;
    const nReq = Math.max(1, Math.min(8, Number(($('sbScenes') && $('sbScenes').value) || 3) || 3));
    const n = rewrite ? Math.max(nReq, (S.sb.scenes || []).length || nReq) : nReq;
    const style = ($('sbStyle') && $('sbStyle').value) || S.settings.style || 'cinematic';
    const pill = $('sbPill');
    if (pill) { pill.textContent = rewrite ? '重写第 ' + rewrite + ' 镜…' : '生成中…'; pill.className = 'pill run'; }
    try {
      const body = {
        topic, brief: S.brief || '', style, ratio: S.settings.ratio, scenes: n,
        tone: S.settings.tone, rewrite_index: rewrite,
      };
      if (rewrite) body.existing = S.sb.scenes || [];
      const d = await postJson('/api/storyboard/assist', body);
      const got = Array.isArray(d.scenes) ? d.scenes : [];
      if (rewrite && got.length) {
        // 单镜重写：把重写结果合并回当前列表
        const list = (S.sb.scenes || []).slice();
        const hit = got.find((x) => Number(x.index) === rewrite) || got[0];
        if (hit) {
          if (list.length >= rewrite) list[rewrite - 1] = hit;
          else list.push(hit);
          S.sb.scenes = list;
        } else S.sb.scenes = got;
      } else {
        S.sb.scenes = got;
        S.sb.topic = topic;
      }
      if (pill) { pill.textContent = d.engine || '内置模板'; pill.className = 'pill ok'; }
      sbRender();
      toast(rewrite ? ('已重写第 ' + rewrite + ' 镜（' + (d.engine || '内置模板') + '）')
        : ('已生成 ' + S.sb.scenes.length + ' 镜分镜（' + (d.engine || '内置模板') + '）'));
      logLine('分镜助手' + (rewrite ? ('重写第 ' + rewrite + ' 镜') : ('生成 ' + S.sb.scenes.length + ' 镜')));
    } catch (e) {
      if (pill) { pill.textContent = '失败'; pill.className = 'pill low'; }
      toast('分镜助手失败：' + humanError(e), true);
    } finally { S.sb.busy = false; }
  }

  function sbApplyAll() {
    const list = S.sb.scenes || [];
    if (!list.length) { toast('先生成一份分镜脚本', true); return; }
    const topic = (S.sb.topic || (($('sbTopic') && $('sbTopic').value) || '').trim() || S.topic || '分镜脚本').slice(0, 40);
    if (!S.plan) {
      S.topic = S.topic || topic;
      S.plan = { topic, scenes: [] };
      if (!S.planStatus || S.planStatus === 'idle') S.planStatus = 'completed';
      syncProjectTitle();
    }
    const camMap = { '缓慢推近': 'push', '缓慢拉远': 'pull', '横向跟拍': 'pan_r', '轻微环绕': 'orbit' };
    S.plan.scenes = list.map((sc) => ({
      narration: sc.narration || '', image_prompt: sc.image_prompt || '', motion_prompt: sc.motion_prompt || '',
      duration_seconds: Number(sc.duration_seconds) || 5,
      camera: camMap[sc.camera] || sc.camera || 'push',
      shot: sc.shot || '',
    }));
    S.sb.topic = topic;
    renderThread(true);
    updatePills();
    scheduleSaveScene();
    toast('已套用分镜助手脚本：' + S.plan.scenes.length + ' 幕（可逐幕再改提示词 / 台词 / 运镜）');
    logLine('已把分镜助手脚本套用到创作台分镜方案（' + S.plan.scenes.length + ' 幕）', 'ok');
  }

  async function sbCopyScript() {
    const list = S.sb.scenes || [];
    if (!list.length) { toast('先生成分镜', true); return; }
    const text = list.map((sc, i) => '第 ' + (i + 1) + ' 镜（' + (sc.shot || '') + ' / ' + (sc.camera || '') + '）\n' +
      '台词：' + (sc.narration || '') + '\n画面：' + (sc.image_prompt || '') + '\n运镜：' + (sc.motion_prompt || '')).join('\n\n');
    try { await navigator.clipboard.writeText(text); toast('分镜脚本已复制'); }
    catch (_) { toast('复制失败，请手动选择文本复制', true); }
  }

  // 内置 BGM / 音效素材库
  function renderAudioLibrary() {
    const bgm = (S.audioLib && S.audioLib.bgm) || [];
    const sfx = (S.audioLib && S.audioLib.sfx) || [];
    const sel = $('bgmPresetSel');
    if (sel) {
      const cur = sel.value;
      sel.innerHTML = bgm.length
        ? bgm.map((b) => '<option value="' + esc(b.key) + '">' + esc(b.name) + '</option>').join('')
        : '<option value="">无内置 BGM</option>';
      if (cur && bgm.some((b) => b.key === cur)) sel.value = cur;
    }
    const chips = $('sfxChips');
    if (chips) {
      chips.innerHTML = sfx.map((x) =>
        '<button type="button" class="chip' + (S.sfxSel === x.key ? ' active' : '') + '" data-sfx="' + esc(x.key) +
        '" title="' + esc(x.desc || '') + '">♪ ' + esc(x.name) + '</button>').join('');
    }
    const desc = $('sfxDesc');
    if (desc) {
      const x = sfx.find((z) => z.key === S.sfxSel) || sfx[0];
      desc.textContent = x ? (x.name + '：' + (x.desc || '')) : '内置音效素材';
    }
  }

  async function loadAudioLibrary() {
    let lib = (S.config && S.config.audio_library) || null;
    if (!lib || (!(lib.bgm || []).length && !(lib.sfx || []).length)) {
      try {
        const d = await getJson('/api/audio/library');
        lib = { bgm: d.bgm || [], sfx: d.sfx || [] };
        if (S.config) S.config.audio_library = lib;
      } catch (_) { lib = lib || { bgm: [], sfx: [] }; }
    }
    S.audioLib = lib;
    renderAudioLibrary();
  }

  async function bgmPreview() {
    const k = ($('bgmPresetSel') && $('bgmPresetSel').value) || 'calm';
    const btn = $('bgmPresetTry'); if (btn) btn.disabled = true;
    try {
      const d = await postJson('/api/audio/library/generate', { kind: 'bgm', style: k, duration: 12, save: false });
      const au = $('bgmPresetAudio');
      if (au) { au.src = d.url + '?t=' + Date.now(); const p = au.play(); if (p && p.catch) p.catch(() => {}); }
      toast('试听内置 BGM：' + (d.name || k));
    } catch (e) { toast('试听 BGM 失败：' + humanError(e), true); }
    finally { if (btn) btn.disabled = false; }
  }

  async function bgmApplyPreset() {
    const k = ($('bgmPresetSel') && $('bgmPresetSel').value) || 'calm';
    const btn = $('bgmPresetApply'); if (btn) btn.disabled = true;
    try {
      if (!S.sessionId) await ensureSession();
      const gen = await postJson('/api/audio/library/generate', { kind: 'bgm', style: k, duration: 12, save: true });
      const d = await postJson('/api/canvas/apply-audio', { session_id: S.sessionId, kind: 'bgm', style: k, duration: 12 });
      S.shots.meta = S.shots.meta || {};
      S.shots.meta.bgm = d.file;
      const nm = $('bgmName'); if (nm) nm.textContent = d.file || 'bgm.mp3';
      refreshAssetBadge();
      const item = (S.config.audio_library && S.config.audio_library.bgm || []).find((b) => b.key === k);
      toast('已应用内置 BGM「' + ((item && item.name) || k) + '」：合成时自动混入并按音量压低，有旁白会闪避');
      logLine('已应用素材库 BGM：' + ((item && item.name) || k) + (gen && gen.item ? '（已存入资产库）' : ''));
    } catch (e) { toast('应用 BGM 失败：' + humanError(e), true); }
    finally { if (btn) btn.disabled = false; }
  }

  async function sfxPreview(style) {
    const k = style || S.sfxSel || 'ding';
    S.sfxSel = k;
    renderAudioLibrary();
    try {
      const d = await postJson('/api/audio/library/generate', { kind: 'sfx', style: k, save: false });
      const au = $('sfxAudio');
      if (au) { au.src = d.url + '?t=' + Date.now(); const p = au.play(); if (p && p.catch) p.catch(() => {}); }
      toast('试听音效：' + (d.name || k));
    } catch (e) { toast('试听音效失败：' + humanError(e), true); }
  }

  async function sfxSave() {
    const k = S.sfxSel || 'ding';
    try {
      const d = await postJson('/api/audio/library/generate', { kind: 'sfx', style: k, save: true });
      refreshAssetBadge();
      toast('音效已存入资产库：' + (d.name || k));
      logLine('内置音效已存入资产库：' + (d.name || k));
    } catch (e) { toast('存入资产库失败：' + humanError(e), true); }
  }

  // 多语言版本
  function renderLangResult(engine) {
    const box = $('langResult'); if (!box) return;
    const lines = S.langLines || [];
    if (!lines.length) { box.innerHTML = ''; return; }
    const target = S.langTarget || 'en';
    const label = target === 'ja' ? '日文' : target === 'en' ? '英文' : '中文';
    box.innerHTML = '<div class="lang-note">' + esc(engine || '内置翻译') + ' · 目标：' + label + '</div>' +
      lines.map((t, i) => '<div class="lang-line"><b>第 ' + (i + 1) + ' 幕</b><span>' + esc(t || '（空）') + '</span></div>').join('') +
      '<div class="lang-ops">' +
        '<button class="mini go" type="button" data-lang-apply="1">应用为分镜旁白（' + label + '版）</button>' +
        '<button class="mini" type="button" data-lang-restore="1">恢复中文原稿</button>' +
        '<button class="mini" type="button" data-lang-copy="1">复制译文</button>' +
      '</div>';
  }

  async function translateNarrations() {
    const scenes = (S.plan && S.plan.scenes) || [];
    if (!scenes.length) { toast('先生成方案（有旁白文案）再生成多语言版本', true); return; }
    const lines = scenes.map((s) => String((s && s.narration) || '').trim());
    if (!lines.some(Boolean)) { toast('当前各幕还没有旁白文案，先写旁白再翻译', true); return; }
    const target = ($('langTarget') && $('langTarget').value) || S.settings.langTarget || 'en';
    const btn = $('langGenBtn'); if (btn) btn.disabled = true;
    try {
      const d = await postJson('/api/translate', {
        lines, target, text: '', api_key: mediaKey(),
        llm: { preset: S.settings.preset, base_url: S.settings.base, model: S.settings.model, api_key: S.settings.llmKey },
      });
      S.langLines = Array.isArray(d.lines) ? d.lines : [];
      S.langTarget = target;
      saveSetting('langTarget', target);
      renderLangResult(d.engine || '内置翻译');
      toast('已生成 ' + (target === 'ja' ? '日文' : target === 'en' ? '英文' : '中文') + '译文（' + (d.engine || '内置翻译') + '）：可应用为分镜旁白或复制');
      logLine('多语言版本已生成：' + target + '（' + (d.engine || '内置翻译') + '）');
    } catch (e) { toast('翻译失败：' + humanError(e), true); }
    finally { if (btn) btn.disabled = false; }
  }

  function applyLangVersion() {
    const scenes = (S.plan && S.plan.scenes) || [];
    const lines = S.langLines || [];
    if (!scenes.length || !lines.length) { toast('先生成翻译结果', true); return; }
    const target = S.langTarget || 'en';
    let n = 0;
    scenes.forEach((s, i) => {
      if (!s || lines[i] == null) return;
      if (s.narration_zh == null) s.narration_zh = s.narration || '';
      s.narration = String(lines[i] || '');
      s.lang = target;
      n += 1;
    });
    reRenderBoard();
    scheduleSaveScene();
    toast('已应用 ' + (target === 'ja' ? '日文' : target === 'en' ? '英文' : '中文') + '版旁白（' + n + ' 幕）：重新合成配音/成片后生效，原中文可随时恢复');
    logLine('已应用多语言旁白：' + target + ' 版（' + n + ' 幕）');
  }

  function restoreLangVersion() {
    const scenes = (S.plan && S.plan.scenes) || [];
    let n = 0;
    scenes.forEach((s) => {
      if (s && s.narration_zh != null && s.narration_zh !== '') {
        s.narration = s.narration_zh;
        delete s.narration_zh; delete s.lang;
        n += 1;
      }
    });
    if (!n) { toast('没有可恢复的中文原稿', true); return; }
    reRenderBoard();
    scheduleSaveScene();
    toast('已恢复中文原稿（' + n + ' 幕）');
  }

  async function copyLangLines() {
    const text = (S.langLines || []).join('\n');
    if (!text) { toast('还没有译文', true); return; }
    try { await navigator.clipboard.writeText(text); toast('译文已复制'); }
    catch (_) { toast('复制失败，请手动复制', true); }
  }

  function bindStudioExtras() {
    const rs = $('roleSpeed');
    if (rs) rs.addEventListener('input', () => { const lab = $('roleSpeedVal'); if (lab) lab.textContent = Number(rs.value).toFixed(2) + '×'; });
    const rb = $('roleSaveBtn'); if (rb) rb.addEventListener('click', saveRoleFromPanel);
    const rr = $('roleReloadBtn');
    if (rr) rr.addEventListener('click', () => { loadRolesLib(); loadRoleAssets(); toast('已刷新角色库'); });
    const rbox = $('rolesBox');
    if (rbox) rbox.addEventListener('click', (e) => {
      const ap = e.target.closest('[data-role-apply]');
      if (ap) { applyRoleById(ap.dataset.roleApply); return; }
      const dl = e.target.closest('[data-role-del]');
      if (dl) deleteRoleById(dl.dataset.roleDel);
    });

    const dk = $('duckOn');
    if (dk) dk.addEventListener('change', (e) => {
      saveSetting('duck', !!e.target.checked);
      toast(e.target.checked ? '已开启：有旁白时自动压低 BGM（闪避）' : '已关闭 BGM 自动闪避（合成时生效）');
    });
    const vv = $('voiceVol');
    if (vv) vv.addEventListener('input', (e) => {
      const n = Math.max(0, Math.min(200, Number(e.target.value) || 0));
      saveSetting('voiceVolume', n / 100);
      const lab = $('voiceVolVal'); if (lab) lab.textContent = n + '%';
    });
    const bi = $('subBi');
    if (bi) bi.addEventListener('change', (e) => {
      saveSetting('subBilingual', !!e.target.checked);
      toast(e.target.checked ? '已开启中英双语字幕：每句字幕下附英文译文（合成时生效）' : '已关闭中英双语字幕');
    });
    const vsp = $('voiceSpeed');
    if (vsp) vsp.addEventListener('change', (e) => {
      const v = Math.max(0.5, Math.min(2, Number(e.target.value) || 1));
      saveSetting('speed', v);
      if (S.plan && Array.isArray(S.plan.scenes)) {
        S.plan.scenes.forEach((sc) => { if (sc) sc.speed = v; });
        reRenderBoard();
        scheduleSaveScene();
      }
      toast('旁白语速已统一为 ' + v.toFixed(2) + '×（重新合成旁白后生效）');
    });

    const sbg = $('sbGenBtn'); if (sbg) sbg.addEventListener('click', () => sbGenerate(0));
    const sbt = $('sbTopic');
    if (sbt) sbt.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); sbGenerate(0); }
    });
    const sbr = $('sbResult');
    if (sbr) sbr.addEventListener('click', (e) => {
      const rw = e.target.closest('[data-sb-rewrite]');
      if (rw) { sbGenerate(Number(rw.dataset.sbRewrite)); return; }
      if (e.target.closest('[data-sb-apply-all]')) { sbApplyAll(); return; }
      if (e.target.closest('[data-sb-copy]')) { sbCopyScript(); return; }
      if (e.target.closest('[data-sb-regen]')) { sbGenerate(0); return; }
    });

    const btry = $('bgmPresetTry'); if (btry) btry.addEventListener('click', bgmPreview);
    const bap = $('bgmPresetApply'); if (bap) bap.addEventListener('click', bgmApplyPreset);
    const sfc = $('sfxChips');
    if (sfc) sfc.addEventListener('click', (e) => {
      const b = e.target.closest('[data-sfx]'); if (!b) return;
      sfxPreview(b.dataset.sfx);
    });
    const sfs = $('sfxSaveBtn'); if (sfs) sfs.addEventListener('click', sfxSave);

    const lt = $('langTarget');
    if (lt) lt.addEventListener('change', (e) => {
      S.langTarget = e.target.value || 'en';
      saveSetting('langTarget', S.langTarget);
      if (S.langLines && S.langLines.length) renderLangResult('已切换目标语言');
    });
    const lgb = $('langGenBtn'); if (lgb) lgb.addEventListener('click', translateNarrations);
    const lgr = $('langResult');
    if (lgr) lgr.addEventListener('click', (e) => {
      if (e.target.closest('[data-lang-apply]')) { applyLangVersion(); return; }
      if (e.target.closest('[data-lang-restore]')) { restoreLangVersion(); return; }
      if (e.target.closest('[data-lang-copy]')) { copyLangLines(); }
    });
  }

  function initStudioExtras() {
    const sbSc = $('sbScenes');
    if (sbSc) sbSc.innerHTML = [1, 2, 3, 4, 5, 6].map((n) =>
      '<option value="' + n + '"' + (n === 3 ? ' selected' : '') + '>' + n + ' 镜</option>').join('');
    const sbSt = $('sbStyle');
    if (sbSt) {
      const styles = (S.config && S.config.styles) || [];
      sbSt.innerHTML = styles.length
        ? styles.map((x) => '<option value="' + esc(x.v) + '">' + esc(x.t) + '</option>').join('')
        : '<option value="cinematic">电影感</option>';
      if (S.settings.style) sbSt.value = S.settings.style;
    }
    const rs = $('roleSpeed');
    if (rs) {
      rs.value = String(S.settings.speed || 1);
      const lab = $('roleSpeedVal'); if (lab) lab.textContent = Number(rs.value).toFixed(2) + '×';
    }
    loadRolesLib();
    loadRoleAssets();
    loadAudioLibrary();
  }

  // ---------------------------------------------------------------- 面板
  function openTab(name) {
    document.querySelectorAll('.panel-tab').forEach((b) => b.classList.toggle('active', b.dataset.tab === name));
    $('tabSetup').classList.toggle('hidden', name !== 'setup');
    $('tabProgress').classList.toggle('hidden', name !== 'progress');
  }

  function showPanel(on) {
    $('sidePanel').classList.toggle('open', on);
    $('panelMask').classList.toggle('show', on);
  }

  function syncSceneDefaults() {
    if (!S.plan || !S.plan.scenes) return;
    // 未手动选过运镜的幕，跟随右侧风格提示（不覆盖用户已选的）
    renderParamChips();
  }

  // ---------------------------------------------------------------- 上传
  async function uploadFile(kind, input) {
    const f = input.files && input.files[0];
    if (!f) return;
    if (!S.sessionId) { try { await ensureSession(); } catch (_) {} }
    if (!S.sessionId) { toast('请先生成方案', true); return; }
    const fd = new FormData();
    fd.append('file', f);
    try {
      const res = await fetch('/api/upload/' + S.sessionId + '?kind=' + kind, { method: 'POST', body: fd, headers: apiHeaders() });
      const d = await readJson(res, '上传失败');
      if (kind === 'bgm') {
        S.shots.meta = S.shots.meta || {};
        S.shots.meta.bgm = d.file && d.file.name;
        $('bgmName').textContent = f.name;
        logLine('BGM 已上传：' + f.name);
      } else {
        S.shots.refs = { main: d.file };
        logLine('参考图已上传，之后生成画面会带上它');
        reRenderBoard();
      }
      toast(kind === 'bgm' ? 'BGM 已上传，合成时会自动压低闪避' : '参考图已上传');
    } catch (e) {
      toast('上传失败：' + humanError(e), true);
    } finally {
      input.value = '';
    }
  }

  // ---------------------------------------------------------------- 账号门禁
  function bindAuthUI() {
    document.querySelectorAll('.auth-tab').forEach((tab) => {
      tab.addEventListener('click', () => {
        document.querySelectorAll('.auth-tab').forEach((x) => x.classList.toggle('active', x === tab));
        const wechat = tab.dataset.authtab === 'wechat';
        const p1 = $('authPanePhone'), p2 = $('authPaneWechat');
        if (p1) p1.classList.toggle('hidden', wechat);
        if (p2) p2.classList.toggle('hidden', !wechat);
      });
    });
    if ($('authCodeBtn')) $('authCodeBtn').addEventListener('click', () => window.Cloud.sendPhoneCode());
    if ($('authSubmit')) $('authSubmit').addEventListener('click', () => window.Cloud.submitPhoneCode());
    if ($('authInvite')) $('authInvite').addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); if (window.Cloud.retryBackend) window.Cloud.retryBackend(); }
    });
    if ($('authInviteRetry')) $('authInviteRetry').addEventListener('click', () => {
      if (window.Cloud.retryBackend) window.Cloud.retryBackend();
    });
    if ($('authWechat')) $('authWechat').addEventListener('click', () => window.Cloud.signInWithWechat());
    if ($('authCode')) $('authCode').addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); window.Cloud.submitPhoneCode(); }
    });
    if ($('authPhone')) $('authPhone').addEventListener('input', () => {
      const v = $('authPhone').value.replace(/\D/g, '').slice(0, 11);
      $('authPhone').value = v;
    });
    if ($('userOut')) $('userOut').addEventListener('click', () => window.Cloud.signOut());
  }

  // ---------------------------------------------------------------- 初始化
  // 画布入口要带上分享码：线上分享链接首次访问靠 ?sharecode=xxx 过门禁，
  // 新标签页直接开 /canvas 不带参数会被平台挡成 403，所以这里把当前 sharecode 透传过去。
  function syncCanvasEntry() {
    const sc = new URLSearchParams(location.search).get('sharecode');
    if (!sc) return;
    document.querySelectorAll('a.canvas-entry').forEach((a) => {
      a.href = '/canvas?sharecode=' + encodeURIComponent(sc);
    });
  }

  async function boot() {
    syncCanvasEntry();
    loadSettings();
    syncProjectTitle();
    const BUILD = '20261227k';
    const bt = $('buildTag');
    if (bt) bt.textContent = 'v' + BUILD;

    // 账号门禁：未登录停在登录页，登录后才加载创作数据
    bindAuthUI();
    window.Cloud.init({
      onAuthChange: (sess) => {
        const u = sess && sess.user;
        const n = $('userName');
        if (n) n.textContent = u ? (u.name || u.phone || u.email || '创作者') : '';
        if (u && u.id) store.set('aigc.owner', String(u.id));
        if (u) { loadLibrary(); refreshAssetBadge(); }
      }
    });
    const sess = await window.Cloud.whenReady();
    if (!sess) return; // 未登录：登录页保持可见，创作台不初始化
    if (sess.user && sess.user.id) store.set('aigc.owner', String(sess.user.id));

    const online = await backendAlive();
    S.backendOk = online;
    try {
      S.config = await getJson('/api/config');
    } catch (_) {
      S.config = { presets: [], roles: [], voices: [], cascades: [] };
    }

    $('llmBase').value = S.settings.base;
    $('llmModel').value = S.settings.model;
    $('llmKey').value = S.settings.llmKey;
    $('mediaKey').value = S.settings.mediaKey;
    if ($('rememberKeys')) $('rememberKeys').checked = !!S.settings.rememberKeys;
    const dm = (S.config.default_models || {});
    $('imageModel').value = S.settings.imageModel || '';
    $('videoModel').value = S.settings.videoModel || '';
    $('ttsModel').value = S.settings.ttsModel || '';
    $('oneClick').checked = S.oneClick;

    renderModelLists();
    renderPresets();
    renderRoles();
    renderStageList();
    renderParamChips();
    renderVoices();
    renderTaskStages(-1, '');
    updatePills();
    renderThread(true);
    bindStudioExtras();
    initStudioExtras();
    refreshAssetBadge();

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
    if ($('rememberKeys')) $('rememberKeys').addEventListener('change', (e) => {
      S.settings.rememberKeys = !!e.target.checked;
      saveSetting('rememberKeys', !!e.target.checked);
      // 切换后把当前已填密钥按新策略重写一遍（勾选才落 localStorage，取消则只留 sessionStorage）
      setKey(LS.llmKey, S.settings.llmKey || '');
      setKey(LS.mediaKey, S.settings.mediaKey || '');
      toast(e.target.checked ? '已开启：密钥将保存在此设备浏览器' : '已关闭：密钥只在本次标签页有效');
    });
    $('imageModel').addEventListener('input', (e) => saveSetting('imageModel', e.target.value.trim()));
    $('videoModel').addEventListener('input', (e) => saveSetting('videoModel', e.target.value.trim()));
    $('ttsModel').addEventListener('input', (e) => saveSetting('ttsModel', e.target.value.trim()));
    // datalist 选中后 input 事件不一定触发，change 事件补一刀
    ['llmModel', 'imageModel', 'videoModel', 'ttsModel'].forEach((id) => {
      $(id).addEventListener('change', (e) => {
        const key = { llmModel: 'model', imageModel: 'imageModel', videoModel: 'videoModel', ttsModel: 'ttsModel' }[id];
        saveSetting(key, e.target.value.trim());
        updatePills();
      });
    });

    const toggleShow = (input, btn) => {
      btn.addEventListener('click', () => {
        const show = input.type === 'password';
        input.type = show ? 'text' : 'password';
        btn.textContent = show ? '隐藏' : '显示';
      });
    };
    toggleShow($('llmKey'), $('llmKeyShow'));
    toggleShow($('mediaKey'), $('mediaKeyShow'));

    $('sceneRange').addEventListener('input', (e) => {
      saveSetting('scenes', Number(e.target.value));
      $('sceneValue').textContent = e.target.value;
    });
    $('voiceSelect').addEventListener('change', (e) => saveSetting('voice', e.target.value));
    const castAdd = $('castAdd');
    if (castAdd) castAdd.addEventListener('click', () => {
      const list = S.settings.cast = Array.isArray(S.settings.cast) ? S.settings.cast : [];
      if (list.length >= 4) { toast('最多添加 4 个角色配音', true); return; }
      const voices = (S.config && S.config.voices) || [];
      list.push({ name: '', voice: (voices[list.length % Math.max(1, voices.length)] || {}).id || '' });
      saveSetting('cast', list);
      renderCastRows();
      const rows = document.querySelectorAll('#castRows .cast-row');
      const inp = rows.length && rows[rows.length - 1].querySelector('[data-cast-name]');
      if (inp) inp.focus();
    });
    const castBox = $('castRows');
    if (castBox) {
      castBox.addEventListener('input', (e) => {
        const row = e.target.closest('[data-cast]'); if (!row) return;
        const i = Number(row.dataset.cast);
        const list = S.settings.cast || [];
        if (!list[i]) return;
        if (e.target.matches('[data-cast-name]')) list[i].name = e.target.value.slice(0, 12);
        saveSetting('cast', list);
      });
      castBox.addEventListener('change', (e) => {
        const row = e.target.closest('[data-cast]'); if (!row) return;
        const i = Number(row.dataset.cast);
        const list = S.settings.cast || [];
        if (!list[i]) return;
        if (e.target.matches('[data-cast-voice]')) {
          list[i].voice = e.target.value;
          saveSetting('cast', list);
          return;
        }
        if (e.target.matches('[data-cast-name]')) {
          list[i].name = e.target.value.trim().slice(0, 12);
          if (list[i].name) {
            const dup = list.some((c, j) => j !== i && String(c.name || '').trim() === list[i].name);
            toast(dup ? ('角色名「' + list[i].name + '」重复了，请换一个')
              : ('已记录角色「' + list[i].name + '」：旁白里写「' + list[i].name + '：台词」就用这个音色'), dup ? true : false);
          }
          saveSetting('cast', list);
          renderCastRows();
        }
      });
      castBox.addEventListener('click', (e) => {
        const del = e.target.closest('[data-cast-del]'); if (!del) return;
        const row = del.closest('[data-cast]'); if (!row) return;
        const list = S.settings.cast || [];
        list.splice(Number(row.dataset.cast), 1);
        saveSetting('cast', list);
        renderCastRows();
      });
    }
    $('labelOn').addEventListener('change', (e) => saveSetting('labelOn', e.target.checked));
    $('fitAudio').addEventListener('change', (e) => saveSetting('fitAudio', e.target.checked));
    $('cleanExport').addEventListener('change', (e) => saveSetting('cleanExport', e.target.checked));
    $('stylePrefix').addEventListener('change', (e) => saveSetting('stylePrefix', e.target.checked));
    $('subSize').addEventListener('input', (e) => {
      saveSetting('subSize', Number(e.target.value));
      $('subSizeVal').textContent = Number(e.target.value).toFixed(1) + '×';
    });
    $('bgmVolume').addEventListener('input', (e) => {
      saveSetting('bgmVolume', Number(e.target.value) / 100);
      $('bgmVolumeVal').textContent = e.target.value + '%';
    });
    const bindPack = (id, key) => { const el = $(id); if (!el) return; el.addEventListener('input', () => { S.settings[key] = el.value; saveSetting(key, el.value); }); };
    bindPack('introTitle', 'introTitle'); bindPack('introSub', 'introSub'); bindPack('outroText', 'outroText');
    $('bgmFile').addEventListener('change', (e) => uploadFile('bgm', e.target));
    $('refFile').addEventListener('change', (e) => uploadFile('ref', e.target));

    $('oneClick').addEventListener('change', (e) => {
      S.oneClick = e.target.checked;
      store.set(LS.oneClick, e.target.checked ? '1' : '0');
      toast(S.oneClick ? '已开启一键生成：方案完成自动跑' : '已关闭：方案完成后手动开始');
    });

    document.querySelectorAll('.panel-tab').forEach((b) => b.addEventListener('click', () => openTab(b.dataset.tab)));
    $('projectTitle').addEventListener('click', openTitleEdit);
    $('projectTitleEdit').addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); commitTitleEdit(true); }
      else if (e.key === 'Escape') { e.preventDefault(); commitTitleEdit(false); }
    });
    $('projectTitleEdit').addEventListener('blur', () => commitTitleEdit(true));
    $('btnPanel').addEventListener('click', () => showPanel(!$('sidePanel').classList.contains('open')));
    $('panelClose').addEventListener('click', () => showPanel(false));
    $('panelMask').addEventListener('click', () => showPanel(false));

    $('sideOpen').addEventListener('click', () => { $('sideBar').classList.add('open'); $('sideMask').classList.add('show'); });
    $('sideClose').addEventListener('click', () => { $('sideBar').classList.remove('open'); $('sideMask').classList.remove('show'); });
    $('sideMask').addEventListener('click', () => { $('sideBar').classList.remove('open'); $('sideMask').classList.remove('show'); });

    $('newProject').addEventListener('click', async () => {
      stopTimers();
      S.topic = ''; S.brief = ''; S.plan = null; S.steps = []; S.planStatus = 'idle';
      S.sessionId = null; S.taskId = null; S.taskStatus = 'idle';
      S.cloudProjectId = null; S.cloudProjectPromise = null;
      S.projectTitle = ''; S.projectJustCreated = false;
      S.script = null; S.scriptText = ''; S.scriptBusy = false;
      S.qc = { busy: false, data: null };
      store.set('aigc.project.title', '');
      S.shots = { images: {}, candidates: {}, audios: {}, videos: {}, endframes: {}, refs: {},
                  parts: {}, final: null, finalClean: null, picked: {}, srt: null, meta: {}, variants: {} };
      S.ui = { running: false, stop: false, status: {}, logs: [], lastJobMsg: '',
               stageNote: '', advOpen: {}, saveTimer: null };
      $('brief').value = '';
      if ($('scriptText')) $('scriptText').value = '';
      if ($('scriptCount')) $('scriptCount').textContent = '0 / 8000 · 按右侧分镜数量拆解';
      if ($('scriptGo')) $('scriptGo').disabled = true;
      syncProjectTitle();
      $('mainSub').textContent = '描述创意，让导演、编剧、分镜、抽卡、音频一起把它做成视频';
      $('videoBlock').classList.add('hidden');
      $('taskPill').textContent = '待机'; $('taskPill').className = 'pill';
      $('barFill').style.width = '0%'; $('barPct').textContent = '0%'; $('barStage').textContent = '尚未开始';
      markStages(-1, '');
      renderThread(true);
      updateGenerateBtn();
      // 真正落一条新创作到云端，作品库立即出现空项目；点顶部标题即可改名
      if (cloudOn()) {
        try {
          const p = await ensureCloudProject();
          if (p) {
            S.projectJustCreated = true;
            await loadGallery();
            toast('已新建创作「未命名创作」：点顶部标题可改名');
          } else {
            toast('已新建创作，但云端登记失败：仅本次会话有效', true);
          }
        } catch (e) {
          toast('已新建创作，但云端登记失败：' + humanError(e), true);
        }
      } else {
        toast('已新建创作：点顶部标题可改名');
      }
    });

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

    // 剧本拆解模式
    document.querySelectorAll('.mode-tab').forEach((b) => {
      b.addEventListener('click', () => setComposerMode(b.dataset.mode));
    });
    const sTa = $('scriptText');
    const sCount = () => {
      const n = ((sTa && sTa.value) || '').length;
      if ($('scriptCount')) $('scriptCount').textContent = n + ' / 8000 · ' + (n > 6000 ? '较长，建议分次拆解' : '按右侧分镜数量拆解');
      if ($('scriptGo')) $('scriptGo').disabled = !n;
    };
    if (sTa) {
      sTa.addEventListener('input', sCount);
      sTa.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' && (e.ctrlKey || e.metaKey) && !e.isComposing) {
          e.preventDefault();
          if (sTa.value.trim()) runScriptBreakdown();
        }
      });
    }
    if ($('scriptGo')) {
      $('scriptGo').disabled = true;
      $('scriptGo').addEventListener('click', runScriptBreakdown);
    }
    document.querySelectorAll('.tag-btn').forEach((b) => {
      b.addEventListener('click', () => {
        brief.value = b.dataset.fill;
        brief.dispatchEvent(new Event('input'));
        brief.focus();
      });
    });

    $('btnGenerate').addEventListener('click', runAll);
    $('openSettings').addEventListener('click', () => {
      $('sideBar').classList.remove('open'); $('sideMask').classList.remove('show');
      showPanel(true);
    });
    $('openGallery').addEventListener('click', () => { openTab('progress'); showPanel(true); loadGallery(); });
    const openQcPanel = () => {
      $('sideBar').classList.remove('open'); $('sideMask').classList.remove('show');
      openTab('progress'); showPanel(true); runQc();
    };
    if ($('btnQc')) $('btnQc').addEventListener('click', openQcPanel);
    if ($('openQc')) $('openQc').addEventListener('click', openQcPanel);
    if ($('qcRunBtn')) $('qcRunBtn').addEventListener('click', () => runQc());
    if ($('qcResult')) $('qcResult').addEventListener('click', (e) => {
      if (e.target.closest('#qcFixAll')) { fixAllQc(); return; }
      const b = e.target.closest('[data-qc-fix]');
      if (!b) return;
      if (b.disabled) return;
      const idx = Number(b.dataset.qcFix), act = b.dataset.qcAct || 'redo';
      b.disabled = true;
      const oldTxt = b.textContent; b.textContent = '处理中…';
      Promise.resolve(fixQcScene(idx, act)).then((ok) => {
        if (ok) setTimeout(() => runQc(true), 500);
      }).finally(() => { b.disabled = false; b.textContent = oldTxt; });
    });
    $('galleryRefresh').addEventListener('click', loadGallery);
    $('galleryList').addEventListener('click', (e) => {
      const btn = e.target.closest && e.target.closest('[data-gdel]');
      if (btn) deleteGalleryProject(btn.dataset.gdel, btn);
    });
    bindAssets();
    bindHistory();

    // 空格：成片播放/暂停；Esc：收起面板
    document.addEventListener('keydown', (e) => {
      const tag = (e.target.tagName || '').toLowerCase();
      if (tag === 'input' || tag === 'textarea' || tag === 'select') return;
      if (e.code === 'Space') {
        const v = $('player');
        if (v && v.src) { e.preventDefault(); v.paused ? v.play() : v.pause(); }
      }
      if (e.key === 'Escape') {
        if ($('histModal') && !$('histModal').classList.contains('hidden')) { closeHistory(); return; }
        showPanel(false);
      }
    });
  }

  document.addEventListener('DOMContentLoaded', boot);
})();
