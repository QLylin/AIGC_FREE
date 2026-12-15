/* 画布工作流（对标即梦画布）
 * 纯原生实现：可拖拽节点、连线、缩放平移、拓扑执行、撤销重做、自动保存。
 * 节点执行复用创作台后端：/api/canvas/new + /api/canvas/node（免费引擎或真实模型）。
 */
(function () {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const stage = $('cvStage');
  const world = $('cvWorld');
  const edgeLayer = $('cvEdgeLayer');
  const LS_KEY = 'aigc.canvas.v1';
  const KEY_STORE = 'aigc.media.key';
  const LLM_KEY_STORE = 'aigc.llm.key';

  const TYPES = {
    text:  { title: '文本 · 灵感', badge: '文', cls: 'b-text',  color: '#6b7280', ins: false, outs: true },
    image: { title: '图像生成',   badge: '图', cls: 'b-image', color: '#5b5bd6', ins: true,  outs: true },
    video: { title: '视频生成',   badge: '影', cls: 'b-video', color: '#e0724a', ins: true,  outs: true },
    audio: { title: '配音',       badge: '音', cls: 'b-audio', color: '#2f86c9', ins: true,  outs: true },
    out:   { title: '输出预览',   badge: '出', cls: 'b-out',   color: '#12855b', ins: true,  outs: false },
  };

  const S = {
    canvasId: '', title: '未命名画布',
    nodes: [], edges: [],
    view: { x: 80, y: 60, k: 1 },
    sel: null, selEdge: null,
    running: false,
    runFail: [],
    undoStack: [], redoStack: [],
    cfg: null,
    seq: 1,
    savedAt: 0,
    timeline: null,
  };

  // ---------------------------------------------------------------- 工具
  let toastTimer = null;
  function toast(msg, isErr) {
    const t = $('cvToast');
    t.textContent = msg;
    t.className = 'cv-toast show' + (isErr ? ' err' : '');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { t.className = 'cv-toast'; }, isErr ? 4200 : 2600);
  }
  function uid(p) { S.seq += 1; return (p || 'n') + Date.now().toString(36).slice(-4) + S.seq; }
  function clamp(v, a, b) { return Math.max(a, Math.min(b, v)); }
  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, (c) => (
      { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }
  function mediaKey() {
    return (($('cvKey').value || '').trim()) ||
      (localStorage.getItem(KEY_STORE) || '') || (localStorage.getItem(LLM_KEY_STORE) || '');
  }

  // 与创作台共用一套归属/自动入库设置：归属 uid 由创作台登录后写入 localStorage.aigc.owner
  function libHeaders(extra) {
    let owner = 'local', auto = '1';
    try {
      owner = localStorage.getItem('aigc.owner') || 'local';
      auto = localStorage.getItem('aigc.assets.auto') === '0' ? '0' : '1';
    } catch (_) { /* 无痕 */ }
    return Object.assign({ 'X-Owner-Id': owner, 'X-Lib-Autosave': auto }, extra || {});
  }

  // 网关/沙箱重启窗口里可能返回纯文本 404/502/503，退避重试，避免把瞬断当成接口不存在
  function cvTransient(res) {
    if (!res || !(res.status === 404 || res.status === 502 || res.status === 503 || res.status === 504)) return false;
    return !((res.headers.get('content-type') || '').toLowerCase().includes('json'));
  }
  async function cvFetch(path, opts, retries) {
    const left = retries == null ? 2 : retries;
    let res = null, lastErr = null;
    for (let i = 0; i <= left; i++) {
      try { res = await fetch(path, opts); lastErr = null; } catch (e) { res = null; lastErr = e; }
      if (res && !cvTransient(res)) return res;
      if (res && res.body && res.body.cancel) { try { res.body.cancel(); } catch (_) {} }
      if (i < left) await new Promise((r) => setTimeout(r, 500 * (i + 1)));
    }
    if (res) return res;
    throw lastErr || new Error('网络请求失败');
  }

  async function api(path, body) {
    const res = await cvFetch(path, {
      method: 'POST', headers: libHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify(body || {}),
    }, 1);
    let data = {};
    try { data = await res.json(); } catch (_) { /* 忽略非 JSON */ }
    if (!res.ok) {
      throw new Error(data.detail || data.message || ('请求失败 ' + res.status));
    }
    return data;
  }

  // ---------------------------------------------------------------- 存储
  function statePayload() {
    return {
      canvasId: S.canvasId, title: S.title, view: S.view,
      nodes: S.nodes.map((n) => ({ id: n.id, type: n.type, x: n.x, y: n.y, data: n.data, out: n.out,
                                   vers: n.vers || [], vidx: n.vidx || 0,
                                   status: n.status || 'idle', note: n.note || '' })),
      edges: S.edges, seq: S.seq, savedAt: Date.now(),
      timeline: S.timeline || null,
    };
  }

  // 载入时规范化节点的历史版本：老数据只有 out，补成 [out]；当前版本以 vidx 为准
  function normNodes(list) {
    return (list || []).filter((n) => n && TYPES[n.type]).map((n) => {
      if (Array.isArray(n.vers) && n.vers.length) {
        if (typeof n.vidx !== 'number' || n.vidx < 0 || n.vidx >= n.vers.length) n.vidx = 0;
        n.out = n.vers[n.vidx];
      } else if (n.out) {
        n.vers = [n.out]; n.vidx = 0;
      } else {
        n.vers = []; n.vidx = 0;
      }
      return n;
    });
  }

  function writeLocal() {
    try { localStorage.setItem(LS_KEY, JSON.stringify(statePayload())); } catch (_) { /* 配额满忽略 */ }
  }

  // 服务端按账号保存（换设备/换浏览器/清缓存后仍可恢复）；失败自动降级为只存本地
  let cloudTimer = null;
  async function pushCloud(retried) {
    if (!S.canvasId) return;
    const p = statePayload();
    const body = JSON.stringify({ canvas_id: S.canvasId, title: S.title, nodes: p.nodes,
                                  edges: p.edges, seq: p.seq, view: p.view, timeline: p.timeline });
    const tag = $('cvSaved');
    try {
      const res = await cvFetch('/api/canvas/save', {
        method: 'POST', headers: libHeaders({ 'Content-Type': 'application/json' }), body, keepalive: true,
      }, 1);
      if (res && res.ok) {
        if (tag) { tag.textContent = '已保存 · 云端'; tag.title = '已保存到云端：可在「我的画布」或换设备继续'; }
        return;
      }
      if (res && res.status === 404 && !retried) {
        // 云端目录丢了（比如工作目录被清理）：重建一个画布再存，至少把节点保住
        try {
          const nd = await api('/api/canvas/new', {});
          S.canvasId = nd.canvas_id;
          writeLocal();
          return pushCloud(true);
        } catch (_) { /* 落到下面按本地处理 */ }
      }
      if (tag) tag.textContent = '已保存 · 本地';
    } catch (_) {
      if (tag) tag.textContent = '已保存 · 本地';
    }
  }
  function scheduleCloud(now) {
    clearTimeout(cloudTimer);
    if (now && S.canvasId) { pushCloud(); return; }
    cloudTimer = setTimeout(() => {
      if (!S.canvasId) { ensureCanvas().then(() => pushCloud()).catch(() => {}); return; }
      pushCloud();
    }, now ? 0 : 900);
  }

  function save(now) {
    writeLocal();
    const tag = $('cvSaved');
    if (now) { tag.textContent = '已保存'; scheduleCloud(true); return; }
    tag.textContent = '保存中…';
    clearTimeout(save._t);
    save._t = setTimeout(() => { if (tag.textContent === '保存中…') tag.textContent = '已保存'; }, 300);
    scheduleCloud();
  }

  function load() {
    let raw = null;
    try { raw = localStorage.getItem(LS_KEY); } catch (_) { /* 无痕模式 */ }
    if (!raw) return false;
    try {
      const d = JSON.parse(raw);
      S.canvasId = d.canvasId || '';
      S.title = d.title || '未命名画布';
      S.nodes = normNodes(d.nodes);
      S.edges = d.edges || [];
      S.view = d.view || S.view;
      S.seq = d.seq || S.nodes.length + 1;
      S.savedAt = Number(d.savedAt) || 0;
      S.timeline = d.timeline || null;
      return S.nodes.length > 0;
    } catch (_) { return false; }
  }

  // 把云端/导入的画布状态接管到当前页面
  function adoptState(st) {
    S.canvasId = st.canvas_id || '';
    S.title = String(st.title || '未命名画布').slice(0, 40) || '未命名画布';
    S.nodes = normNodes(st.nodes);
    S.edges = (st.edges || []).filter((e) => e && e.from && e.to);
    S.view = (st.view && typeof st.view.k === 'number') ? st.view : { x: 80, y: 60, k: 1 };
    S.seq = Number(st.seq) || S.nodes.length + 1;
    S.timeline = st.timeline || null;
    S.undoStack = []; S.redoStack = []; S.sel = null; S.selEdge = null;
    S.savedAt = Math.round(Number(st.updated_at || 0) * 1000) || Date.now();
    writeLocal();
    renderAll();
    fitsSoon();
  }

  async function loadCloudCanvas(cid) {
    try {
      const res = await cvFetch('/api/canvas/state/' + encodeURIComponent(cid), { cache: 'no-store', headers: libHeaders() }, 2);
      if (!res.ok) return false;
      const st = await res.json();
      if (!st || !Array.isArray(st.nodes)) return false;
      adoptState(st);
      const tag = $('cvSaved'); if (tag) { tag.textContent = '已保存 · 云端'; tag.title = '已保存到云端'; }
      return true;
    } catch (_) { return false; }
  }

  async function loadLatestCloud() {
    try {
      const res = await cvFetch('/api/canvas/list', { cache: 'no-store', headers: libHeaders() }, 2);
      if (!res.ok) return false;
      const d = await res.json();
      const first = (d.items || [])[0];
      if (!first) return false;
      return await loadCloudCanvas(first.canvas_id);
    } catch (_) { return false; }
  }

  function syncCanvasUrl() {
    const sc = new URLSearchParams(location.search).get('sharecode') || '';
    const q = 'c=' + encodeURIComponent(S.canvasId) + (sc ? '&sharecode=' + encodeURIComponent(sc) : '');
    try { history.replaceState(null, '', '/canvas?' + q); } catch (_) { /* 忽略 */ }
  }

  async function newBlankCanvas() {
    try {
      const d = await api('/api/canvas/new', {});
      S.canvasId = d.canvas_id; S.nodes = []; S.edges = []; S.title = '未命名画布';
      S.undoStack = []; S.redoStack = []; S.sel = null; S.selEdge = null; S.seq = 1;
      S.timeline = null; S.runFail = []; updateRetryBtn();
      S.view = { x: 80, y: 60, k: 1 };
      writeLocal(); renderAll(); syncHint(); syncCanvasUrl();
      await pushCloud();
      closeBoardModal();
      toast('已新建空白画布');
    } catch (e) { toast('新建画布失败：' + (e.message || '未知错误'), true); }
  }

  async function openBoardModal() {
    const m = $('cvBoardModal'); if (!m) return;
    m.classList.remove('hidden');
    const list = $('cvBoardList');
    list.innerHTML = '<div class="cv-lib-empty">加载中…</div>';
    try {
      if (S.canvasId) await pushCloud();
      const res = await cvFetch('/api/canvas/list', { cache: 'no-store', headers: libHeaders() }, 2);
      let d = {};
      try { d = await res.json(); } catch (_) { d = {}; }
      if (!res.ok) throw new Error(d.detail || ('读取失败 ' + res.status));
      const items = d.items || [];
      if (!items.length) { list.innerHTML = '<div class="cv-lib-empty">还没有云端画布。搭好后会自动保存到这里，换设备也能继续。</div>'; return; }
      list.innerHTML = items.map((it) => {
        const when = it.updated_at ? new Date(Number(it.updated_at) * 1000).toLocaleString('zh-CN', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' }) : '';
        const cover = it.cover
          ? (/\.(mp4|webm)(\?|$)/i.test(it.cover)
              ? '<video src="' + esc(it.cover) + '" muted preload="metadata"></video>'
              : '<img src="' + esc(it.cover) + '" alt="" loading="lazy" />')
          : '空画布';
        return '<button class="cv-board-item" data-bid="' + esc(it.canvas_id) + '">' +
          '<span class="cv-board-thumb">' + cover + '</span>' +
          '<span class="cv-board-info"><b>' + esc(it.title || '未命名画布') + '</b>' +
          '<span>' + Number(it.node_count || 0) + ' 个节点 · ' + esc(when) + '</span></span>' +
          (it.canvas_id === S.canvasId ? '<span class="cv-board-cur">当前</span>' : '') +
          '</button>';
      }).join('');
    } catch (e) {
      list.innerHTML = '<div class="cv-lib-empty">读取云端画布失败：' + esc(e.message || '未知错误') +
        '<br><button class="cv-lib-add" id="cvBoardRetry" style="margin-top:8px;display:inline-block">重新加载</button></div>';
      const r = $('cvBoardRetry'); if (r) r.addEventListener('click', openBoardModal);
    }
  }
  function closeBoardModal() { const m = $('cvBoardModal'); if (m) m.classList.add('hidden'); }

  // ---------------------------------------------------------------- 工程文件导出 / 导入（JSON 备份与迁移）
  function exportProject() {
    const payload = {
      app: 'zhihui-canvas', version: 1, exported_at: new Date().toISOString(),
      title: S.title, view: S.view, seq: S.seq, timeline: S.timeline || null,
      nodes: S.nodes, edges: S.edges,
    };
    let text = '';
    try { text = JSON.stringify(payload, null, 2); } catch (_) {
      toast('导出失败：画布数据无法序列化', true); return false;
    }
    const blob = new Blob([text], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = ((S.title || '未命名画布').replace(/[\\/:*?"<>|\s]+/g, '_').slice(0, 24) || '未命名画布') + '-工程.json';
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => { try { URL.revokeObjectURL(url); } catch (_) {} }, 3000);
    toast('已导出工程 JSON：' + S.nodes.length + ' 个节点 · ' + S.edges.length + ' 条连线');
    return true;
  }

  function importProjectText(text) {
    let d = null;
    try { d = JSON.parse(text); } catch (_) { toast('导入失败：文件不是有效的 JSON', true); return false; }
    if (!d || typeof d !== 'object' || !Array.isArray(d.nodes)) { toast('导入失败：不是画布工程文件（缺少 nodes）', true); return false; }
    if (!d.nodes.length) { toast('导入失败：工程文件里没有节点', true); return false; }
    if (d.nodes.length > 80 || (Array.isArray(d.edges) && d.edges.length > 200)) {
      toast('导入失败：工程过大（上限 80 节点 / 200 连线）', true); return false;
    }
    let nodes = [];
    try {
      nodes = normNodes(d.nodes.filter((n) => n && typeof n === 'object' && TYPES[n.type])
        .map((n) => JSON.parse(JSON.stringify(n))));
    } catch (_) { nodes = []; }
    if (!nodes.length) { toast('导入失败：没有可识别的节点类型', true); return false; }
    const ids = new Set(nodes.map((n) => n.id));
    const edges = (Array.isArray(d.edges) ? d.edges : [])
      .filter((e) => e && typeof e === 'object' && ids.has(e.from) && ids.has(e.to))
      .map((e) => ({ id: e.id || uid('e'), from: e.from, to: e.to }));
    snapshot();
    S.title = String(d.title || '导入的画布').trim().slice(0, 40) || '导入的画布';
    S.nodes = nodes;
    S.edges = edges;
    S.seq = Math.max(Number(d.seq) || 0, S.nodes.length + S.edges.length + 1);
    S.view = (d.view && typeof d.view.k === 'number') ? d.view : { x: 80, y: 60, k: 1 };
    S.timeline = (d.timeline && typeof d.timeline === 'object') ? d.timeline : null;
    S.sel = null; S.selEdge = null;
    renderAll(); fitsSoon(); save();
    closeBoardModal();
    toast('已导入工程「' + S.title + '」：' + S.nodes.length + ' 个节点（可撤销）');
    return true;
  }

  // ---------------------------------------------------------------- 画布预览图（PNG 导出）
  function pngRound(ctx, x, y, w, h, r) {
    const rr = Math.min(r, w / 2, h / 2);
    ctx.beginPath();
    ctx.moveTo(x + rr, y);
    ctx.arcTo(x + w, y, x + w, y + h, rr);
    ctx.arcTo(x + w, y + h, x, y + h, rr);
    ctx.arcTo(x, y + h, x, y, rr);
    ctx.arcTo(x, y, x + w, y, rr);
    ctx.closePath();
  }
  function pngWrap(ctx, text, maxW, maxLines) {
    const s = String(text || '').replace(/\s+/g, ' ').trim();
    if (!s) return [];
    const lines = [];
    let cur = '';
    let used = 0;
    for (const ch of s) {
      if (ctx.measureText(cur + ch).width > maxW && cur) {
        lines.push(cur);
        used += cur.length;
        cur = ch;
        if (lines.length >= maxLines) break;
      } else { cur += ch; }
    }
    if (cur && lines.length < maxLines) { lines.push(cur); used += cur.length; }
    if (lines.length >= maxLines && used < s.length) {
      let last = lines[maxLines - 1] || '';
      while (last && ctx.measureText(last + '…').width > maxW) last = last.slice(0, -1);
      lines[maxLines - 1] = last + '…';
    }
    return lines;
  }
  function pngLoadImage(url, ms) {
    return new Promise((resolve) => {
      let done = false;
      const finish = (v) => { if (done) return; done = true; resolve(v); };
      const timer = setTimeout(() => finish(null), ms || 2200);
      const img = new Image();
      img.onload = () => { clearTimeout(timer); finish(img); };
      img.onerror = () => { clearTimeout(timer); finish(null); };
      img.src = url;
    });
  }
  function pngPreviewText(n) {
    const d = n.data || {};
    if (n.type === 'text') return d.text || '（还没写文案）';
    if (n.type === 'audio') return d.text || '旁白配音 · TTS 合成';
    if (n.type === 'image') return d.prompt || (d.ref ? '带参考图生图' : '文生图 / 首帧画面');
    if (n.type === 'video') {
      const meta = [d.duration ? d.duration + 's' : '', d.resolution || ''].filter(Boolean).join(' · ');
      return (d.prompt || '图生视频') + (meta ? '（' + meta + '）' : '');
    }
    if (n.type === 'out') {
      if (n.out) return n.note || '已连接上游产物';
      return '把视频 / 图片 / 配音连过来，这里显示预览';
    }
    return '';
  }
  async function renderCanvasPng() {
    const items = [];
    S.nodes.forEach((n) => {
      const el = document.querySelector('[data-node="' + n.id + '"]');
      const w = (el && el.offsetWidth) || 264;
      const h = (el && el.offsetHeight) || 170;
      items.push({ n, x: n.x, y: n.y, w, h, img: null });
    });
    const imageJobs = items.map(async (it) => {
      const n = it.n;
      if (n.type !== 'image' || !n.out || n.out.kind !== 'image' || !n.out.url) return;
      try {
        const u = new URL(n.out.url, location.href);
        if (u.origin !== location.origin) return;
        const img = await pngLoadImage(u.href, 2200);
        if (img && img.naturalWidth) it.img = img;
      } catch (_) { /* 跨域或加载失败就不画缩略图 */ }
    });
    await Promise.all(imageJobs).catch(() => {});

    const PAD = 48, TOP = 74;
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    items.forEach((it) => {
      minX = Math.min(minX, it.x); minY = Math.min(minY, it.y);
      maxX = Math.max(maxX, it.x + it.w); maxY = Math.max(maxY, it.y + it.h);
    });
    const contentW = Math.max(1, maxX - minX), contentH = Math.max(1, maxY - minY);
    const W = Math.max(760, contentW + PAD * 2);
    const H = contentH + TOP + PAD;
    let scale = 2;
    if (W * scale > 4096) scale = 4096 / W;
    if (H * scale > 4096) scale = Math.min(scale, 4096 / H);
    scale = Math.max(0.5, Math.min(2, scale));
    const cw = Math.max(1, Math.round(W * scale)), ch = Math.max(1, Math.round(H * scale));
    const cvs = document.createElement('canvas');
    cvs.width = cw; cvs.height = ch;
    const ctx = cvs.getContext('2d');
    if (!ctx) throw new Error('浏览器不支持画布渲染');
    const FONT = '"PingFang SC", "Microsoft YaHei", "Segoe UI", -apple-system, sans-serif';
    ctx.scale(scale, scale);

    // 背景与标题栏
    ctx.fillStyle = '#f2f3f8';
    ctx.fillRect(0, 0, W, H);
    ctx.textBaseline = 'middle';
    ctx.textAlign = 'left';
    ctx.fillStyle = '#1b1e26';
    ctx.font = '700 22px ' + FONT;
    const title = String(S.title || '未命名画布').slice(0, 40);
    ctx.fillText(title, PAD, 38, W - PAD * 2 - 240);
    ctx.textAlign = 'right';
    ctx.fillStyle = '#767c8c';
    ctx.font = '400 12.5px ' + FONT;
    ctx.fillText(S.nodes.length + ' 个节点 · ' + S.edges.length + ' 条连线 · 智绘工坊画布工作流', W - PAD, 40);

    const ox = (W - contentW) / 2, oy = TOP;
    const px = (x) => x - minX + ox;
    const py = (y) => y - minY + oy;
    const byId = {};
    items.forEach((it) => { byId[it.n.id] = it; });

    // 连线（贝塞尔 + 箭头）
    ctx.lineWidth = 2;
    ctx.strokeStyle = '#b8bdd8';
    ctx.fillStyle = '#b8bdd8';
    S.edges.forEach((e) => {
      const a = byId[e.from], b = byId[e.to];
      if (!a || !b) return;
      const sx = px(a.x) + a.w, sy = py(a.y) + 25;
      const tx = px(b.x) - 2, ty = py(b.y) + 25;
      const dx = Math.max(36, Math.abs(tx - sx) * 0.5);
      ctx.beginPath();
      ctx.moveTo(sx, sy);
      ctx.bezierCurveTo(sx + dx, sy, tx - dx, ty, tx, ty);
      ctx.stroke();
      ctx.beginPath();
      ctx.moveTo(tx - 9, ty - 5.2);
      ctx.lineTo(tx, ty);
      ctx.lineTo(tx - 9, ty + 5.2);
      ctx.closePath();
      ctx.fill();
    });

    // 节点卡片
    items.forEach((it) => {
      const n = it.n, x = px(it.x), y = py(it.y), w = it.w, h = it.h;
      const meta = TYPES[n.type] || { title: n.type, badge: '?', color: '#6b7280' };
      ctx.save();
      ctx.shadowColor = 'rgba(20,24,40,.12)';
      ctx.shadowBlur = 16;
      ctx.shadowOffsetY = 6;
      pngRound(ctx, x, y, w, h, 14);
      ctx.fillStyle = '#ffffff';
      ctx.fill();
      ctx.restore();
      pngRound(ctx, x, y, w, h, 14);
      ctx.strokeStyle = n.status === 'err' ? '#f0c9c9' : '#e3e6f0';
      ctx.lineWidth = 1;
      ctx.stroke();

      // 头部：类型徽标 + 标题
      pngRound(ctx, x + 10, y + 9, 22, 22, 7);
      ctx.fillStyle = meta.color;
      ctx.fill();
      ctx.fillStyle = '#ffffff';
      ctx.font = '700 11px ' + FONT;
      ctx.textAlign = 'center';
      ctx.fillText(meta.badge, x + 21, y + 20.5);
      ctx.textAlign = 'left';
      ctx.fillStyle = '#1b1e26';
      ctx.font = '650 12.5px ' + FONT;
      ctx.fillText(meta.title, x + 40, y + 20.5, w - 50);
      ctx.strokeStyle = '#eef0f6';
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(x + 10, y + 40.5);
      ctx.lineTo(x + w - 10, y + 40.5);
      ctx.stroke();

      const bodyY = y + 48;
      const bodyH = h - 56;
      if (it.img && bodyH >= 52) {
        const th = Math.min(124, bodyH - 26);
        const tw = w - 20;
        ctx.save();
        pngRound(ctx, x + 10, bodyY, tw, th, 9);
        ctx.clip();
        const ir = it.img.naturalWidth / it.img.naturalHeight;
        const tr = tw / th;
        let sw = it.img.naturalWidth, sh = it.img.naturalHeight, sx0 = 0, sy0 = 0;
        if (ir > tr) { sw = sh * tr; sx0 = (it.img.naturalWidth - sw) / 2; }
        else { sh = sw / tr; sy0 = (it.img.naturalHeight - sh) / 2; }
        ctx.drawImage(it.img, sx0, sy0, sw, sh, x + 10, bodyY, tw, th);
        ctx.restore();
        ctx.fillStyle = '#767c8c';
        ctx.font = '400 11px ' + FONT;
        ctx.fillText(n.note || '画面已生成', x + 10, bodyY + th + 13, w - 20);
      } else {
        const maxLines = Math.max(1, Math.min(4, Math.floor((bodyH - 4) / 17)));
        ctx.fillStyle = n.type === 'text' ? '#3c4150' : '#5b6070';
        ctx.font = '400 11.5px ' + FONT;
        const lines = pngWrap(ctx, pngPreviewText(n), w - 22, maxLines);
        lines.forEach((ln, i) => ctx.fillText(ln, x + 11, bodyY + 9 + i * 17));
      }
    });

    let dataUrl = '';
    try { dataUrl = cvs.toDataURL('image/png'); } catch (_) { dataUrl = ''; }
    return { dataUrl, width: cw, height: ch };
  }

  async function openCanvasPng() {
    if (!S.nodes.length) { toast('画布还没有节点，先搭好再导出预览图'); return; }
    const btn = $('cvBoardPng'); if (btn) btn.disabled = true;
    try {
      const out = await renderCanvasPng();
      if (!out || !out.dataUrl) throw new Error('生成图片失败');
      const img = $('cvPngImg'); if (img) img.src = out.dataUrl;
      const safeName = ((S.title || '未命名画布').replace(/[\\/:*?"<>|\s]+/g, '_').slice(0, 24) || '画布') + '-画布预览.png';
      const dl = $('cvPngDl');
      if (dl) { dl.href = out.dataUrl; dl.setAttribute('download', safeName); }
      const meta = $('cvPngMeta');
      if (meta) meta.textContent = out.width + '×' + out.height + ' PNG · ' + S.nodes.length + ' 个节点 · ' + S.edges.length + ' 条连线';
      closeBoardModal();
      const m = $('cvPngModal'); if (m) m.classList.remove('hidden');
      toast('已生成画布预览图，可下载 PNG 分享');
    } catch (e) {
      toast('导出预览图失败：' + (e.message || '未知错误'), true);
    } finally { if (btn) btn.disabled = false; }
  }
  function closePngModal() { const m = $('cvPngModal'); if (m) m.classList.add('hidden'); }

  function bindCloudUI() {
    const bb = $('cvBoardBtn'); if (bb) bb.addEventListener('click', openBoardModal);
    const bc = $('cvBoardClose'); if (bc) bc.addEventListener('click', closeBoardModal);
    const bm = $('cvBoardModal');
    if (bm) bm.addEventListener('click', (e) => {
      if (e.target.closest('[data-bclose]')) { closeBoardModal(); return; }
      const it = e.target.closest('[data-bid]');
      if (!it) return;
      (async () => {
        const ok = await loadCloudCanvas(it.dataset.bid);
        if (!ok) { toast('打开失败：画布不存在或属于其他账号', true); return; }
        syncCanvasUrl();
        closeBoardModal();
        toast('已打开：' + S.title);
      })();
    });
    const bn = $('cvBoardNew'); if (bn) bn.addEventListener('click', newBlankCanvas);
    const be = $('cvBoardExport'); if (be) be.addEventListener('click', exportProject);
    const bp = $('cvBoardPng'); if (bp) bp.addEventListener('click', openCanvasPng);
    const pc = $('cvPngClose'); if (pc) pc.addEventListener('click', closePngModal);
    const pm = $('cvPngModal');
    if (pm) pm.addEventListener('click', (e) => { if (e.target.closest('[data-pngclose]')) closePngModal(); });
    const bf = $('cvBoardImportFile');
    if (bf) bf.addEventListener('change', async () => {
      const f = bf.files && bf.files[0];
      if (!f) return;
      if (f.size > 3 * 1024 * 1024) { toast('导入失败：工程文件过大（上限 3MB）', true); bf.value = ''; return; }
      try {
        const txt = await f.text();
        importProjectText(txt);
      } catch (e) {
        toast('读取工程文件失败：' + (e.message || '未知错误'), true);
      }
      bf.value = '';
    });
    const ec = $('cvExportClose');
    if (ec) ec.addEventListener('click', () => { $('cvExportModal').classList.add('hidden'); $('cvExportVideo').pause(); });
    const em = $('cvExportModal');
    if (em) em.addEventListener('click', (e) => {
      if (e.target.closest('[data-eclose]')) { em.classList.add('hidden'); $('cvExportVideo').pause(); }
    });
  }

  function snapshot() {
    S.undoStack.push(JSON.stringify({
      nodes: S.nodes, edges: S.edges, title: S.title, timeline: S.timeline || null,
    }));
    if (S.undoStack.length > 50) S.undoStack.shift();
    S.redoStack.length = 0;
  }
  function undo() {
    if (!S.undoStack.length) return toast('没有可撤销的操作');
    S.redoStack.push(JSON.stringify({
      nodes: S.nodes, edges: S.edges, title: S.title, timeline: S.timeline || null,
    }));
    const d = JSON.parse(S.undoStack.pop());
    S.nodes = d.nodes; S.edges = d.edges; S.sel = null; S.selEdge = null;
    if (typeof d.title === 'string' && d.title) S.title = d.title;
    if ('timeline' in d) S.timeline = d.timeline || null;
    S.runFail = []; renderAll(); save();
  }
  function redo() {
    if (!S.redoStack.length) return toast('没有可重做的操作');
    S.undoStack.push(JSON.stringify({
      nodes: S.nodes, edges: S.edges, title: S.title, timeline: S.timeline || null,
    }));
    const d = JSON.parse(S.redoStack.pop());
    S.nodes = d.nodes; S.edges = d.edges; S.sel = null; S.selEdge = null;
    if (typeof d.title === 'string' && d.title) S.title = d.title;
    if ('timeline' in d) S.timeline = d.timeline || null;
    S.runFail = []; renderAll(); save();
  }

  // ---------------------------------------------------------------- 视图
  function applyView() {
    const v = S.view;
    world.style.transform = `translate(${v.x}px, ${v.y}px) scale(${v.k})`;
    edgeLayer.setAttribute('transform', `translate(${v.x},${v.y}) scale(${v.k})`);
    $('cvZoomVal').textContent = Math.round(v.k * 100) + '%';
  }

  function toWorld(clientX, clientY) {
    const r = stage.getBoundingClientRect();
    return {
      x: (clientX - r.left - S.view.x) / S.view.k,
      y: (clientY - r.top - S.view.y) / S.view.k,
    };
  }

  function zoomAt(clientX, clientY, factor) {
    const r = stage.getBoundingClientRect();
    const px = clientX - r.left;
    const py = clientY - r.top;
    const before = { x: (px - S.view.x) / S.view.k, y: (py - S.view.y) / S.view.k };
    S.view.k = clamp(S.view.k * factor, 0.25, 2.2);
    S.view.x = px - before.x * S.view.k;
    S.view.y = py - before.y * S.view.k;
    applyView(); save();
  }

  function fitView() {
    if (!S.nodes.length) { S.view = { x: 80, y: 60, k: 1 }; applyView(); return; }
    const r = stage.getBoundingClientRect();
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    // 优先用节点真实渲染尺寸（节点高度随图片/视频预览变化），拿不到再退回估算值
    const els = world.querySelectorAll('.cv-node');
    if (els.length === S.nodes.length) {
      els.forEach((el) => {
        minX = Math.min(minX, el.offsetLeft); minY = Math.min(minY, el.offsetTop);
        maxX = Math.max(maxX, el.offsetLeft + el.offsetWidth);
        maxY = Math.max(maxY, el.offsetTop + el.offsetHeight);
      });
    } else {
      S.nodes.forEach((n) => {
        minX = Math.min(minX, n.x); minY = Math.min(minY, n.y);
        maxX = Math.max(maxX, n.x + 264); maxY = Math.max(maxY, n.y + 220);
      });
    }
    // 左侧节点栏是浮层，会盖住画布左缘，计算可用区域时把它让出来
    const dock = document.querySelector('.cv-dock');
    const dockW = dock ? dock.getBoundingClientRect().width : 0;
    const leftPad = dockW > 120 ? dockW + 34 : 96;   // 桌面展开 196px → 让出 230px；移动端收成图标 → 让出 96px
    const rightPad = 48, topPad = 28, botPad = 40;
    const usableW = Math.max(240, r.width - leftPad - rightPad);
    const usableH = Math.max(200, r.height - topPad - botPad);
    const k = clamp(Math.min(usableW / (maxX - minX), usableH / (maxY - minY)), 0.35, 1.15);
    S.view = {
      k,
      x: leftPad + (usableW - (maxX - minX) * k) / 2 - minX * k,
      y: topPad + (usableH - (maxY - minY) * k) / 2 - minY * k,
    };
    fitView._w = r.width; fitView._h = r.height;
    applyView(); save();
  }

  // 窗口尺寸变化（含首次打开后再最大化、平板旋转）时重新适应，避免节点缩在角落或被侧栏压住
  let resizeTimer = null;
  function onResize() {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => {
      if (!S.nodes.length) return;
      const r = stage.getBoundingClientRect();
      if (!fitView._w || Math.abs(r.width - fitView._w) > 40 || Math.abs(r.height - fitView._h) > 40) fitView();
    }, 180);
  }

  // ---------------------------------------------------------------- 节点
  function nodeById(id) { return S.nodes.find((n) => n.id === id) || null; }

  function addNode(type, x, y, data, noSnap) {
    const n = {
      id: uid(type[0]),
      type,
      x: Math.round(x || 120 + S.nodes.length * 40),
      y: Math.round(y || 120 + (S.nodes.length % 3) * 60),
      data: Object.assign({
        prompt: '', text: '', model: '', ratio: '16:9', duration: 5,
        resolution: '720p', voice: '', camera: 'push',
      }, data || {}),
      out: null,
      status: 'idle', note: '',
    };
    // 先记下操作前的画布再入栈，撤销才能退回添加之前；模板批量建节点时由外层统一记一次
    if (!noSnap) snapshot();
    S.nodes.push(n);
    renderNode(n);
    drawEdges();
    syncHint();
    save();
    return n;
  }

  // 空画布时才显示引导文案：模板/拖入/恢复节点后都要立即收起，避免盖在节点上
  function syncHint() {
    const h = $('cvHint');
    if (h) h.classList.toggle('hidden', S.nodes.length > 0);
  }

  function removeNode(id) {
    snapshot();
    S.nodes = S.nodes.filter((n) => n.id !== id);
    S.edges = S.edges.filter((e) => e.from !== id && e.to !== id);
    const el = document.querySelector('[data-node="' + id + '"]');
    if (el) el.remove();
    S.sel = null;
    drawEdges(); syncHint(); save();
  }

  function selectNode(id) {
    S.sel = id; S.selEdge = null;
    document.querySelectorAll('.node').forEach((el) => {
      el.classList.toggle('sel', el.dataset.node === id);
    });
    document.querySelectorAll('.edge').forEach((el) => el.classList.remove('sel'));
  }

  function nodeTemplate(n) {
    const t = TYPES[n.type];
    const d = n.data;
    const head = `
      <div class="node-head">
        <span class="node-badge ${t.cls}">${t.badge}</span>
        <span class="node-title">${esc(t.title)}</span>
        <span class="node-status" data-status>${n.out ? '已完成' : '待运行'}</span>
        ${n.type === 'text' ? '' : '<button class="node-run" data-run title="单独运行">▶</button>'}
        <button class="node-dup" data-dup title="复制节点（也可 Ctrl+C / Ctrl+V）">⧉</button>
        <button class="node-del" data-del title="删除">×</button>
      </div>`;

    let body = '';
    if (n.type === 'text') {
      body = `<div class="node-body">
        <textarea data-f="text" placeholder="写画面描述 / 灵感，例如：雨夜霓虹街道，一只赛博朋克猫缓缓走过">${esc(d.text)}</textarea>
        <div class="node-foot"><span>输出文本，连到图像/视频节点即成为提示词</span></div>
      </div>`;
    } else if (n.type === 'image') {
      body = `<div class="node-body">
        <textarea data-f="prompt" placeholder="画面提示词（留空则用上游文本）">${esc(d.prompt)}</textarea>
        <div class="row2">
          <label class="mini-field"><span>模型</span>
            <input type="text" data-f="model" list="cvImageModels" placeholder="留空默认" value="${esc(d.model)}" />
          </label>
          <label class="mini-field"><span>画幅</span>
            <select data-f="ratio">${ratioOptions(d.ratio)}</select>
          </label>
        </div>
        <div class="node-ref" data-refbox>${refBoxHtml(d)}</div>
        <div class="node-thumb empty" data-thumb>未生成</div>
      </div>`;
    } else if (n.type === 'video') {
      body = `<div class="node-body">
        <textarea data-f="prompt" placeholder="运镜与动作（留空则用上游文本）">${esc(d.prompt)}</textarea>
        <div class="row2">
          <label class="mini-field"><span>模型</span>
            <input type="text" data-f="model" list="cvVideoModels" placeholder="留空默认" value="${esc(d.model)}" />
          </label>
          <label class="mini-field"><span>运镜</span>
            <select data-f="camera">${cameraOptions(d.camera)}</select>
          </label>
        </div>
        <div class="row2">
          <label class="mini-field"><span>时长</span>
            <select data-f="duration">${durationOptions(d.duration)}</select>
          </label>
          <label class="mini-field"><span>清晰度</span>
            <select data-f="resolution">${resOptions(d.resolution)}</select>
          </label>
        </div>
        <div class="node-thumb empty" data-thumb>未生成</div>
      </div>`;
    } else if (n.type === 'audio') {
      body = `<div class="node-body">
        <textarea data-f="text" placeholder="旁白文案（留空则用上游文本）">${esc(d.text)}</textarea>
        <label class="mini-field"><span>音色</span>
          <input type="text" data-f="voice" list="cvVoices" placeholder="female / male…" value="${esc(d.voice)}" />
        </label>
        <div class="node-thumb audio empty" data-thumb>未生成</div>
      </div>`;
    } else {
      body = `<div class="node-body">
        <div class="node-thumb empty" data-thumb>把图像/视频连到这里预览</div>
        <div class="node-foot"><span>成片可直接下载；连接多个上游时优先展示视频</span></div>
      </div>`;
    }

    return `
      ${head}
      ${TYPES[n.type].ins ? '<span class="port in" data-in title="输入"></span><span class="port-label in">IN</span>' : ''}
      ${TYPES[n.type].outs ? '<span class="port out" data-out title="输出"></span><span class="port-label out">OUT</span>' : ''}
      ${body}`;
  }

  // 图像节点的参考图选择行：从资产库选一张图，下次运行会带进生图请求
  function refBoxHtml(d) {
    return '<button class="mini" data-pickref title="从资产库选一张图作为参考图，保持角色/风格一致">' +
      (d.ref ? '换参考图' : '选参考图') + '</button>' +
      (d.ref
        ? '<span class="node-ref-on" title="' + esc(d.ref) + '">' +
            (d.refUrl ? '<img src="' + esc(d.refUrl) + '" alt="" />' : '') + '已设参考</span>' +
          '<button class="mini ghost" data-clearref title="清除参考图">清除</button>'
        : '<span class="node-ref-off">未设参考图</span>');
  }
  function bindRef(el, n) {
    const box = el.querySelector('[data-refbox]');
    if (!box) return;
    box.querySelector('[data-pickref]').addEventListener('click', (ev) => {
      ev.stopPropagation(); openCvLib('ref', n);
    });
    const clr = box.querySelector('[data-clearref]');
    if (clr) clr.addEventListener('click', (ev) => {
      ev.stopPropagation();
      delete n.data.ref; delete n.data.refUrl;
      box.innerHTML = refBoxHtml(n.data); bindRef(el, n);
      save();
      toast('已清除参考图');
    });
  }

  function ratioOptions(cur) {
    return [['16:9', '16:9 横屏'], ['9:16', '9:16 竖屏'], ['1:1', '1:1 方图'], ['4:3', '4:3'], ['3:4', '3:4']]
      .map(([v, t]) => `<option value="${v}"${v === cur ? ' selected' : ''}>${t}</option>`).join('');
  }
  function durationOptions(cur) {
    return [3, 4, 5, 8, 10, 15].map((v) =>
      `<option value="${v}"${Number(cur) === v ? ' selected' : ''}>${v}s</option>`).join('');
  }
  function resOptions(cur) {
    return [['480p', '480p'], ['720p', '720p'], ['1080p', '1080p']].map(([v, t]) =>
      `<option value="${v}"${v === cur ? ' selected' : ''}>${t}</option>`).join('');
  }
  function cameraOptions(cur) {
    const list = [['', '默认'], ['push', '推近'], ['pull', '拉远'], ['pan_l', '左摇'], ['pan_r', '右摇'],
      ['tilt_up', '上摇'], ['tilt_down', '下摇'], ['orbit', '环绕'], ['follow', '跟随'],
      ['handheld', '手持'], ['zoom_in', '急速推进'], ['crane', '升降'], ['static', '固定']];
    return list.map(([v, t]) => `<option value="${v}"${v === (cur || '') ? ' selected' : ''}>${t}</option>`).join('');
  }

  function renderNode(n) {
    let el = document.querySelector('[data-node="' + n.id + '"]');
    if (!el) {
      el = document.createElement('div');
      el.className = 'node';
      el.dataset.node = n.id;
      world.appendChild(el);
    }
    el.style.left = n.x + 'px';
    el.style.top = n.y + 'px';
    el.innerHTML = nodeTemplate(n);
    bindNode(el, n);
  }

  function bindNode(el, n) {
    // 拖动
    const head = el.querySelector('.node-head');
    head.addEventListener('pointerdown', (ev) => {
      if (ev.target.closest('button')) return;
      ev.stopPropagation();
      selectNode(n.id);
      const startX = ev.clientX, startY = ev.clientY;
      const ox = n.x, oy = n.y;
      let moved = false;
      const move = (e) => {
        const dx = (e.clientX - startX) / S.view.k;
        const dy = (e.clientY - startY) / S.view.k;
        if (!moved && Math.abs(dx) + Math.abs(dy) > 2) { moved = true; snapshot(); }
        if (!moved) return;
        n.x = Math.round(ox + dx);
        n.y = Math.round(oy + dy);
        el.style.left = n.x + 'px';
        el.style.top = n.y + 'px';
        drawEdges();
      };
      const up = () => {
        document.removeEventListener('pointermove', move);
        document.removeEventListener('pointerup', up);
        if (moved) save();
      };
      document.addEventListener('pointermove', move);
      document.addEventListener('pointerup', up);
    });

    el.addEventListener('pointerdown', (ev) => {
      if (!ev.target.closest('.node-head')) { ev.stopPropagation(); selectNode(n.id); }
    });

    // 字段绑定
    el.querySelectorAll('[data-f]').forEach((inp) => {
      const key = inp.dataset.f;
      const val = inp.type === 'number' ? Number(inp.value) : inp.value;
      n.data[key] = val;
      const handler = () => {
        n.data[key] = inp.value;
        save();
      };
      inp.addEventListener('input', handler);
      inp.addEventListener('change', handler);
    });

    el.querySelector('[data-del]').addEventListener('click', (ev) => {
      ev.stopPropagation(); removeNode(n.id);
    });
    const dupBtn = el.querySelector('[data-dup]');
    if (dupBtn) dupBtn.addEventListener('click', (ev) => { ev.stopPropagation(); duplicateNode(n); });
    const runBtn = el.querySelector('[data-run]');
    if (runBtn) runBtn.addEventListener('click', (ev) => { ev.stopPropagation(); runNode(n, true); });
    bindRef(el, n);

    // 连线
    const outPort = el.querySelector('[data-out]');
    if (outPort) {
      outPort.addEventListener('pointerdown', (ev) => {
        ev.stopPropagation();
        startLink(n.id, ev);
      });
    }
    const inPort = el.querySelector('[data-in]');
    if (inPort) {
      inPort.addEventListener('pointerup', (ev) => {
        ev.stopPropagation();
        finishLink(n.id);
      });
    }
    paintNode(n);
  }

  function paintNode(n) {
    const els = document.querySelectorAll('[data-node="' + n.id + '"]');
    if (!els.length) return;
    const el = els[0];
    const st = el.querySelector('[data-status]');
    if (st) {
      st.className = 'node-status' + (n.status === 'ok' ? ' ok' : (n.status === 'err' ? ' err' : ''));
      st.textContent = n.status === 'running' ? '生成中…'
        : n.status === 'ok' ? (n.note || '已完成')
        : n.status === 'err' ? '失败' : (n.out ? '已完成' : '待运行');
    }
    el.classList.toggle('running', n.status === 'running');
    el.classList.toggle('err', n.status === 'err');

    const thumb = el.querySelector('[data-thumb]');
    if (thumb && n.out) {
      const o = n.out;
      if (o.kind === 'image') {
        thumb.className = 'node-thumb';
        thumb.innerHTML = `<img src="${o.url}" alt="生成画面" />`;
      } else if (o.kind === 'video') {
        thumb.className = 'node-thumb';
        thumb.innerHTML = `<video src="${o.url}" muted loop playsinline controls preload="metadata"></video>`;
      } else if (o.kind === 'audio') {
        thumb.className = 'node-thumb audio';
        thumb.innerHTML = `<audio src="${o.url}" controls></audio>`;
      } else if (o.kind === 'text') {
        thumb.className = 'node-thumb empty';
        thumb.textContent = (o.text || '').slice(0, 60) || '空';
      }
    }
    // 多次生成的节点：缩略图上叠版本切换条（‹ 2/4 ›），切哪版下游就用哪版
    if (thumb && Array.isArray(n.vers) && n.vers.length > 1) {
      const bar = document.createElement('div');
      bar.className = 'node-vers';
      const cur = (Number(n.vidx) || 0) + 1;
      bar.innerHTML = '<button data-vprev title="上一个版本">‹</button><span>' + cur + '/' + n.vers.length +
        '</span><button data-vnext title="下一个版本">›</button>';
      bar.querySelector('[data-vprev]').addEventListener('click', (ev) => { ev.stopPropagation(); switchVer(n, -1); });
      bar.querySelector('[data-vnext]').addEventListener('click', (ev) => { ev.stopPropagation(); switchVer(n, 1); });
      thumb.appendChild(bar);
    }
  }

  function setNodeOut(n, out) {
    const vers = Array.isArray(n.vers) ? n.vers.slice() : [];
    vers.unshift(out);
    n.vers = vers.slice(0, 6);   // 只留最近 6 个版本，避免画布状态无限膨胀
    n.vidx = 0;
    n.out = n.vers[0];
  }

  function switchVer(n, delta) {
    if (!Array.isArray(n.vers) || n.vers.length < 2) return;
    n.vidx = ((Number(n.vidx) || 0) + delta + n.vers.length) % n.vers.length;
    n.out = n.vers[n.vidx];
    paintNode(n); drawEdges(); save();
    toast('已切换到版本 ' + (n.vidx + 1) + '/' + n.vers.length);
  }

  // ---------------------------------------------------------------- 连线
  let linking = null;

  function startLink(fromId, ev) {
    linking = { from: fromId, x: 0, y: 0 };
    stage.classList.add('linking');
    document.querySelectorAll('[data-in]').forEach((p) => p.classList.add('hot'));
    const p = toWorld(ev.clientX, ev.clientY);
    linking.x = p.x; linking.y = p.y;
    drawing();
    const move = (e) => {
      const q = toWorld(e.clientX, e.clientY);
      linking.x = q.x; linking.y = q.y;
      drawEdges();
    };
    const up = () => {
      document.removeEventListener('pointermove', move);
      document.removeEventListener('pointerup', up);
      finishLink(null);
    };
    document.addEventListener('pointermove', move);
    document.addEventListener('pointerup', up);
  }

  function finishLink(toId) {
    stage.classList.remove('linking');
    document.querySelectorAll('[data-in]').forEach((p) => p.classList.remove('hot'));
    if (!linking) return;
    const from = linking.from;
    linking = null;
    if (!toId || toId === from) { drawEdges(); return; }
    if (S.edges.some((e) => e.from === from && e.to === toId)) { drawEdges(); return; }
    snapshot();
    S.edges.push({ id: uid('e'), from, to: toId });
    drawEdges(); save();
  }

  function drawing() { drawEdges(); }

  function drawEdges() {
    const parts = [];
    const portOf = (id) => {
      const n = nodeById(id);
      if (!n) return null;
      return { in: { x: n.x, y: n.y + 21 }, out: { x: n.x + 264, y: n.y + 21 } };
    };
    S.edges.forEach((e) => {
      const a = portOf(e.from);
      const b = portOf(e.to);
      if (!a || !b) return;
      const d = bez(a.out, b.in);
      const active = S.nodes.find((n) => n.id === e.from);
      const flow = active && active.status === 'running';
      parts.push(`<path class="edge-hit" data-edge="${e.id}" d="${d}"></path>`);
      parts.push(`<path class="edge${S.selEdge === e.id ? ' sel' : ''}${flow ? ' flow' : ''}" data-edge-vis="${e.id}" d="${d}" marker-end="url(#arrow)"></path>`);
    });
    if (linking) {
      const n = nodeById(linking.from);
      if (n) {
        const a = { x: n.x + 264, y: n.y + 21 };
        const b = { x: linking.x, y: linking.y };
        parts.push(`<path class="edge flow" d="${bez(a, b)}" marker-end="url(#arrow)"></path>`);
      }
    }
    edgeLayer.innerHTML = parts.join('');
    edgeLayer.querySelectorAll('[data-edge]').forEach((p) => {
      p.addEventListener('click', (ev) => {
        ev.stopPropagation();
        S.selEdge = p.dataset.edge;
        S.sel = null;
        document.querySelectorAll('.node').forEach((el) => el.classList.remove('sel'));
        drawEdges();
      });
      p.addEventListener('dblclick', () => {
        S.edges = S.edges.filter((x) => x.id !== p.dataset.edge);
        S.selEdge = null;
        snapshot(); drawEdges(); save();
      });
    });
  }

  function bez(a, b) {
    const dx = Math.max(46, Math.abs(b.x - a.x) * 0.5);
    return `M ${a.x} ${a.y} C ${a.x + dx} ${a.y}, ${b.x - dx} ${b.y}, ${b.x} ${b.y}`;
  }

  // ---------------------------------------------------------------- 执行
  function incoming(id) { return S.edges.filter((e) => e.to === id).map((e) => e.from); }
  function order() {
    const seen = new Set();
    const out = [];
    const walk = (id) => {
      if (seen.has(id)) return;
      seen.add(id);
      incoming(id).forEach(walk);
      out.push(id);
    };
    S.nodes.forEach((n) => walk(n.id));
    return out.map(nodeById).filter(Boolean);
  }

  function upstreamText(id) {
    const texts = [];
    incoming(id).forEach((fid) => {
      const n = nodeById(fid);
      if (!n) return;
      if (n.type === 'text') texts.push(n.data.text || '');
      else if (n.out && n.out.kind === 'text') texts.push(n.out.text || '');
      else if (n.type === 'image' && n.data.prompt) texts.push(n.data.prompt);
    });
    return texts.filter(Boolean).join('\n').slice(0, 1200);
  }

  function upstreamImages(id) {
    const imgs = [];
    incoming(id).forEach((fid) => {
      const n = nodeById(fid);
      if (n && n.out && n.out.kind === 'image' && n.out.file) imgs.push(n.out.file);
    });
    return imgs;
  }

  async function ensureCanvas() {
    if (S.canvasId) return S.canvasId;
    const d = await api('/api/canvas/new', {});
    S.canvasId = d.canvas_id;
    save();
    return S.canvasId;
  }

  async function execNode(n) {
    const key = mediaKey();
    if (n.type === 'text') {
      n.out = { kind: 'text', text: n.data.text || '' };
      n.status = 'ok'; n.note = '文本就绪';
      paintNode(n);
      return;
    }
    if (n.type === 'out') {
      const ups = incoming(n.id).map(nodeById).filter(Boolean);
      const vid = ups.find((u) => u.out && u.out.kind === 'video');
      const img = ups.find((u) => u.out && u.out.kind === 'image');
      const aud = ups.find((u) => u.out && u.out.kind === 'audio');
      const pick = vid || img || aud;
      n.out = pick ? pick.out : null;
      n.status = pick ? 'ok' : 'idle';
      n.note = pick ? (pick.out.kind === 'video' ? '成片就绪' : pick.out.kind === 'image' ? '画面就绪' : '配音就绪') : '';
      paintNode(n);
      if (!pick) throw new Error('输出节点还没有接上画面、视频或配音');
      return;
    }

    const cid = await ensureCanvas();
    const base = { canvas_id: cid, node_id: n.id, api_key: key, ratio: n.data.ratio || '16:9' };

    if (n.type === 'image') {
      const prompt = (n.data.prompt || upstreamText(n.id) || '').trim();
      if (!prompt) throw new Error('请填写提示词，或先接一个文本节点');
      n.status = 'running'; paintNode(n);
      const d = await api('/api/canvas/node', {
        ...base, kind: 'image', prompt, model: n.data.model || '', unique: true,
        ref: n.data.ref || '', seed: null,
      });
      setNodeOut(n, { kind: 'image', url: d.url, file: d.file });
      n.note = d.engine === 'free' ? (n.data.ref ? '免费出图 · 带参考' : '免费出图') : (n.data.ref ? '模型出图 · 带参考' : '模型出图');
    } else if (n.type === 'audio') {
      const text = (n.data.text || upstreamText(n.id) || '').trim();
      if (!text) throw new Error('请填写旁白，或先接一个文本节点');
      n.status = 'running'; paintNode(n);
      const d = await api('/api/canvas/node', {
        ...base, kind: 'audio', text, voice: n.data.voice || '', model: n.data.model || '', unique: true,
      });
      setNodeOut(n, { kind: 'audio', url: d.url, file: d.file, duration: d.duration });
      n.note = '配音完成';
    } else if (n.type === 'video') {
      const prompt = (n.data.prompt || upstreamText(n.id) || '').trim();
      const imgs = upstreamImages(n.id);
      n.status = 'running'; paintNode(n);
      const d = await api('/api/canvas/node', {
        ...base, kind: 'video', prompt, model: n.data.model || '', unique: true,
        duration: Number(n.data.duration || 5), resolution: n.data.resolution || '720p',
        camera: n.data.camera || '', first: imgs[0] || '', last: imgs[1] || '',
      });
      setNodeOut(n, { kind: 'video', url: d.url, file: d.file, duration: d.duration });
      n.note = d.engine === 'free' ? '免费出片' : '模型出片';
    }
    n.status = 'ok';
    paintNode(n); drawEdges(); save();
  }

  async function runNode(n, solo) {
    if (S.running) return toast('正在运行中，请稍候');
    S.running = true; setRunState(true);
    try {
      if (solo && n.type !== 'text' && n.type !== 'out') {
        // 单独运行：先确保上游有产物
        const ups = incoming(n.id).map(nodeById).filter(Boolean);
        for (const u of ups) {
          if (!u.out) await execNode(u);
        }
      }
      await execNode(n);
      S.runFail = (S.runFail || []).filter((id) => id !== n.id);
      updateRetryBtn();
      toast('「' + TYPES[n.type].title + '」完成');
    } catch (e) {
      n.status = 'err'; paintNode(n);
      toast(e.message || '执行失败', true);
    } finally {
      S.running = false; setRunState(false);
      drawEdges();
    }
  }

  function setRunState(on) {
    const b = $('cvRun');
    b.disabled = on;
    b.innerHTML = on ? '<span>■</span> 运行中…' : '<span>▶</span> 运行工作流';
  }

  function markRunFail(n, e) {
    if (!S.runFail.includes(n.id)) S.runFail.push(n.id);
    n.status = 'err';
    n.note = (e && e.message) || '失败';
    paintNode(n);
  }
  function updateRetryBtn() {
    const b = $('cvRetry'); if (!b) return;
    const alive = new Set(S.nodes.map((n) => n.id));
    S.runFail = (S.runFail || []).filter((id) => alive.has(id));
    const n = S.runFail.length;
    b.classList.toggle('hidden', !n);
    b.textContent = n ? '重试失败 (' + n + ')' : '重试失败';
  }

  async function runAll() {
    if (S.running) return;
    if (!S.nodes.length) return toast('先加几个节点吧');
    S.running = true; setRunState(true);
    S.runFail = []; updateRetryBtn();
    const list = order();
    try {
      await ensureCanvas();
      for (const n of list) {
        try {
          await execNode(n);
        } catch (e) {
          markRunFail(n, e);
          toast('「' + TYPES[n.type].title + '」失败：' + ((e && e.message) || ''), true);
        }
      }
      if (!S.runFail.length) toast('工作流跑完了');
      else toast('有 ' + S.runFail.length + ' 个节点失败，点顶部「重试失败」只重跑这些节点', true);
    } finally {
      updateRetryBtn();
      S.running = false; setRunState(false);
      drawEdges(); save(true);
    }
  }

  // 只重跑上次失败的节点（不动已成功的节点）
  async function retryFailed() {
    if (S.running) return toast('正在运行中，请稍候');
    const ids = S.runFail.slice();
    if (!ids.length) return;
    S.running = true; setRunState(true);
    const nodes = order().filter((n) => ids.includes(n.id));
    S.runFail = [];
    try {
      await ensureCanvas();
      for (const n of nodes) {
        try {
          await execNode(n);
        } catch (e) {
          markRunFail(n, e);
          toast('「' + TYPES[n.type].title + '」仍失败：' + ((e && e.message) || ''), true);
        }
      }
      toast(S.runFail.length ? '还有 ' + S.runFail.length + ' 个节点失败' : '失败的节点已全部重试成功');
    } finally {
      updateRetryBtn();
      S.running = false; setRunState(false);
      drawEdges(); save(true);
    }
  }

  // ---------------------------------------------------------------- 交互
  function panZoom() {
    let panning = null;
    stage.addEventListener('pointerdown', (ev) => {
      if (ev.target.closest('.node') || ev.target.closest('.edge-hit')) return;
      if (ev.button !== 0 && ev.button !== 1) return;
      S.sel = null; S.selEdge = null;
      document.querySelectorAll('.node').forEach((el) => el.classList.remove('sel'));
      drawEdges();
      panning = { x: ev.clientX, y: ev.clientY, vx: S.view.x, vy: S.view.y };
      stage.classList.add('panning');
    });
    document.addEventListener('pointermove', (ev) => {
      if (!panning) return;
      S.view.x = panning.vx + (ev.clientX - panning.x);
      S.view.y = panning.vy + (ev.clientY - panning.y);
      applyView();
    });
    document.addEventListener('pointerup', () => {
      if (!panning) return;
      panning = null;
      stage.classList.remove('panning');
      save();
    });
    stage.addEventListener('wheel', (ev) => {
      ev.preventDefault();
      if (ev.shiftKey) {
        S.view.x -= ev.deltaY;
        applyView(); save(); return;
      }
      zoomAt(ev.clientX, ev.clientY, ev.deltaY > 0 ? 0.92 : 1.08);
    }, { passive: false });
  }

  function bindToolbar() {
    $('cvZoomIn').addEventListener('click', () => zoomAt(stage.getBoundingClientRect().left + 400, 300, 1.15));
    $('cvZoomOut').addEventListener('click', () => zoomAt(stage.getBoundingClientRect().left + 400, 300, 0.87));
    $('cvFit').addEventListener('click', fitView);
    $('cvUndo').addEventListener('click', undo);
    $('cvRedo').addEventListener('click', redo);
    $('cvRun').addEventListener('click', runAll);
    const rt = $('cvRetry'); if (rt) rt.addEventListener('click', retryFailed);
    $('cvClear').addEventListener('click', () => {
      if (!S.nodes.length) return;
      snapshot();
      S.nodes = []; S.edges = []; S.sel = null; S.selEdge = null;
      S.runFail = []; updateRetryBtn();
      world.innerHTML = ''; drawEdges(); syncHint(); save();
      toast('画布已清空（可撤销）');
    });
    $('cvKey').addEventListener('input', () => {
      const v = ($('cvKey').value || '').trim();
      try { if (v) localStorage.setItem(KEY_STORE, v); } catch (_) {}
      $('cvEngineHint').textContent = v ? '已填密钥 → 走真实模型出图出片' : '未填密钥 → 免费引擎，零额度';
    });
    document.querySelectorAll('[data-add]').forEach((b) => {
      b.addEventListener('click', () => {
        const r = stage.getBoundingClientRect();
        const p = toWorld(r.left + r.width * 0.45, r.top + r.height * 0.35);
        addNode(b.dataset.add, p.x, p.y);
      });
    });
    document.querySelectorAll('[data-tpl]').forEach((b) => {
      b.addEventListener('click', () => applyTemplate(b.dataset.tpl));
    });
    const tpb = $('cvTplBtn'); if (tpb) tpb.addEventListener('click', openTplModal);
    const tpc = $('cvTplClose'); if (tpc) tpc.addEventListener('click', closeTplModal);
    const tps = $('cvTplSaveBtn'); if (tps) tps.addEventListener('click', saveMyTemplate);
    const tpn = $('cvTplName');
    if (tpn) tpn.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); saveMyTemplate(); }
    });
    const tpm = $('cvTplModal');
    if (tpm) {
      tpm.addEventListener('click', (e) => {
        if (e.target.closest('[data-tplclose]')) { closeTplModal(); return; }
        if (e.target.closest('[data-tplmretry]')) { loadMyTemplates(true); return; }
        const use = e.target.closest('[data-tpl-use]');
        if (use) { useTemplate(use.dataset.tplUse); return; }
        const mu = e.target.closest('[data-my-use]');
        if (mu) { applyMyTemplate(MY_TPL.find((t) => t.id === mu.dataset.myUse)); return; }
        const mo = e.target.closest('[data-my-over]');
        if (mo) { overwriteMyTemplate(mo.dataset.myOver); return; }
        const mr = e.target.closest('[data-my-rename]');
        if (mr) { startRenameTpl(mr.dataset.myRename); return; }
        const ms = e.target.closest('[data-my-rnsave]');
        if (ms) { commitRenameTpl(ms.dataset.myRnsave); return; }
        if (e.target.closest('[data-my-rncancel]')) { cancelRenameTpl(); return; }
        const md = e.target.closest('[data-my-del]');
        if (md) deleteMyTemplate(md.dataset.myDel);
      });
      tpm.addEventListener('keydown', (e) => {
        if (!e.target.closest || !e.target.closest('[data-my-rninput]')) return;
        if (e.key === 'Enter') {
          e.preventDefault(); e.stopPropagation();
          commitRenameTpl(e.target.dataset.myRninput);
        } else if (e.key === 'Escape') {
          e.preventDefault(); e.stopPropagation();
          cancelRenameTpl();
        }
      });
    }
    document.addEventListener('keydown', (ev) => {
      const tag = (ev.target.tagName || '').toLowerCase();
      const typing = tag === 'input' || tag === 'textarea' || tag === 'select';
      if (ev.key === 'Escape' && $('cvTplModal') && !$('cvTplModal').classList.contains('hidden')) {
        ev.preventDefault(); closeTplModal(); return;
      }
      if (typing) return;
      if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === 'z') {
        ev.preventDefault(); ev.shiftKey ? redo() : undo(); return;
      }
      if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === 'y') { ev.preventDefault(); redo(); return; }
      if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === 'c' && S.sel) {
        if (copySelected()) { ev.preventDefault(); return; }
      }
      if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === 'v') {
        if (pasteCopied()) { ev.preventDefault(); return; }
      }
      if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === 'd' && S.sel) {
        ev.preventDefault();
        duplicateNode(nodeById(S.sel));
        return;
      }
      if (ev.key === 'Delete' || ev.key === 'Backspace') {
        if (S.sel) { ev.preventDefault(); removeNode(S.sel); }
        else if (S.selEdge) {
          ev.preventDefault();
          snapshot();
          S.edges = S.edges.filter((e) => e.id !== S.selEdge);
          S.selEdge = null; drawEdges(); save();
        }
      }
      if (ev.key === 'f' || ev.key === 'F') fitView();
      if (ev.key === 'r' || ev.key === 'R') runAll();
    });
  }

  // ---------------------------------------------------------------- 模板中心
  const CV_TPL = [
    { id: 't2v', name: '文生视频', icon: '▶', flow: ['文本', '图像', '视频', '输出'],
      desc: '一句话 → 首帧画面 → 图生视频，最短路径验证想法。', tip: '' },
    { id: 'i2v', name: '首尾帧视频', icon: '▣', flow: ['文本', '首帧', '尾帧', '视频', '输出'],
      desc: '给首帧和尾帧两张图，视频在两幅画面之间自然过渡，起止都由你定。', tip: '' },
    { id: 'ref', name: '角色一致性视频', icon: '☺', flow: ['文本', '图像 · 带参考图', '视频', '输出'],
      desc: '图像节点从资产库挑一张角色参考图，跨镜头保持同一张脸和画风。',
      tip: '套用后点图像节点「选参考图」从资产库挑一张角色图，再运行。' },
    { id: 'voice', name: '旁白配音卡', icon: '♪', flow: ['文本', '配音', '输出'],
      desc: '把文案合成一段旁白配音，可单独下载，也能在时间线里加给任意镜头。', tip: '' },
    { id: 'story', name: '三镜故事', icon: '▤', flow: ['3×文本', '3×图像', '3×视频', '输出'],
      desc: '三幕故事各生成一个镜头并汇入输出，点顶部「时间线导出」裁剪排序加字幕成片。',
      tip: '套用后直接点运行；三个镜头都好了再进「时间线导出」。' },
  ];

  function buildTemplate(kind, replace) {
    snapshot();
    if (replace) {
      world.innerHTML = '';
      S.nodes = []; S.edges = []; S.sel = null; S.selEdge = null;
      drawEdges();
    }
    // 整张模板作为一个撤销步：外层已 snapshot，批量建节点不再逐个入栈
    const mk = (type, x, y, data) => addNode(type, x, y, data, true);
    const link = (a, b) => S.edges.push({ id: uid('e'), from: a.id, to: b.id });
    if (kind === 't2v') {
      const text = mk('text', 90, 210, { text: '雨夜霓虹街道，一只赛博朋克猫缓缓走过，湿润路面映着灯光' });
      const img = mk('image', 430, 180, { ratio: '16:9' });
      const vid = mk('video', 770, 180, { duration: 5, camera: 'push', resolution: '720p' });
      const out = mk('out', 1110, 210, {});
      link(text, img); link(img, vid); link(text, vid); link(vid, out);
    } else if (kind === 'i2v') {
      const text = mk('text', 70, 200, { text: '晨光下的手冲咖啡，蒸汽缓缓上升，琥珀色暖调' });
      const a = mk('image', 400, 130, { prompt: 'a pour-over coffee on a wooden table, golden morning light, cinematic still' });
      const b = mk('image', 400, 480, { prompt: 'the empty cup at dusk, warm amber glow, quiet ending frame' });
      const vid = mk('video', 740, 210, { duration: 5, camera: 'pull', resolution: '720p' });
      const out = mk('out', 1080, 240, {});
      link(text, a); link(a, vid); link(b, vid); link(vid, out);
    } else if (kind === 'ref') {
      const text = mk('text', 70, 210, { text: '银发少女、蓝色夹克、雨夜霓虹街道回眸，镜头缓缓推近' });
      const img = mk('image', 400, 190, { ratio: '16:9' });
      const vid = mk('video', 740, 200, { duration: 5, camera: 'push', resolution: '720p' });
      const out = mk('out', 1080, 230, {});
      link(text, img); link(img, vid); link(text, vid); link(vid, out);
    } else if (kind === 'voice') {
      const text = mk('text', 110, 210, { text: '早上好，今天带你看看雨后的老街，青石板还亮着水光。' });
      const aud = mk('audio', 450, 190, {});
      const out = mk('out', 790, 220, {});
      link(text, aud); link(aud, out);
    } else {
      const rows = [
        { y: 110, text: '第一幕：清晨的咖啡馆刚开门，阳光照在木质吧台上',
          img: 'cinematic film still, cozy cafe interior at dawn, warm sunlight across a wooden counter',
          mot: 'slow push in across the counter as dust drifts in golden light, ends on a still cup' },
        { y: 360, text: '第二幕：咖啡师把热水缓缓注入手冲滤杯，蒸汽升起',
          img: 'cinematic film still, barista pouring hot water into a pour-over dripper, rising steam, dark rich tones',
          mot: 'static macro shot, water spiraling into the coffee bed, steam drifting up, ends on settled foam' },
        { y: 610, text: '第三幕：客人端起杯子喝了一口，露出满足的微笑',
          img: 'cinematic film still, customer lifting a ceramic cup and smiling softly, warm backlight',
          mot: 'gentle tilt up following the cup, soft rim light, ends on a warm smile' },
      ];
      const vids = [];
      rows.forEach((r) => {
        const t = mk('text', 40, r.y + 30, { text: r.text });
        const im = mk('image', 360, r.y, { prompt: r.img, ratio: '16:9' });
        const vd = mk('video', 700, r.y + 20, { prompt: r.mot, duration: 5, camera: 'push', resolution: '720p' });
        link(t, im); link(im, vd);
        vids.push(vd);
      });
      const out = mk('out', 1050, 370, {});
      vids.forEach((v) => link(v, out));
    }
    S.runFail = []; updateRetryBtn();
    drawEdges(); syncHint(); fitsSoon(); save();
  }

  function applyTemplate(kind) {
    buildTemplate(kind, false);
  }

  function renderTplModal() {
    const grid = $('cvTplGrid'); if (!grid) return;
    grid.innerHTML = CV_TPL.map((t) =>
      '<article class="cv-tpl-card" data-tpl-card="' + esc(t.id) + '">' +
        '<div class="cv-tpl-top"><i class="cv-tpl-ic">' + t.icon + '</i><b>' + esc(t.name) + '</b></div>' +
        '<div class="cv-tpl-flow">' + t.flow.map((x) => '<span>' + esc(x) + '</span>').join('<em>→</em>') + '</div>' +
        '<p class="cv-tpl-desc">' + esc(t.desc) + '</p>' +
        (t.tip ? '<div class="cv-tpl-tip">' + esc(t.tip) + '</div>' : '') +
        '<button class="cv-btn" data-tpl-use="' + esc(t.id) + '">用这个模板</button>' +
      '</article>').join('');
  }

  // ---------------------------------------------------------------- 我的模板（保存当前画布，云端按账号同步）
  const TPL_SHORT = { text: '文本', image: '图像', video: '视频', audio: '配音', out: '输出' };
  let MY_TPL = [];
  let myTplLoaded = false;
  let editingTplId = null;

  function renderTplMine() {
    const wrap = $('cvTplMineWrap'), grid = $('cvTplMineGrid'), cnt = $('cvTplMineCount');
    if (!wrap || !grid) return;
    if (!MY_TPL.length) {
      editingTplId = null;
      wrap.classList.add('hidden'); grid.innerHTML = '';
      if (cnt) cnt.textContent = '';
      return;
    }
    wrap.classList.remove('hidden');
    if (cnt) cnt.textContent = MY_TPL.length + ' 个 · 保存在当前账号云端，换设备也能套用';
    grid.innerHTML = MY_TPL.map((t) => {
      const nds = Array.isArray(t.nodes) ? t.nodes : [];
      const eds = Array.isArray(t.edges) ? t.edges : [];
      const counts = {};
      nds.forEach((x) => { if (x && TYPES[x.type]) counts[x.type] = (counts[x.type] || 0) + 1; });
      const flow = Object.keys(counts).map((k) => '<span>' + esc(TPL_SHORT[k] || k) + '×' + counts[k] + '</span>').join('');
      let when = '';
      try { when = t.updated_at ? new Date(Number(t.updated_at) * 1000).toLocaleString('zh-CN', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' }) : ''; } catch (_) {}
      const editing = editingTplId === t.id;
      const titleHtml = editing
        ? '<input class="cv-tpl-rename" data-my-rninput="' + esc(t.id) + '" maxlength="24" value="' + esc(t.name) + '" placeholder="模板名称" autocomplete="off" />'
        : '<b>' + esc(t.name) + '</b>';
      const actions = editing
        ? '<button class="cv-btn cv-btn-main" data-my-rnsave="' + esc(t.id) + '">保存名字</button>' +
          '<button class="cv-tpl-del" data-my-rncancel="1" title="取消改名">取消</button>'
        : '<button class="cv-btn" data-my-use="' + esc(t.id) + '">用这个模板</button>' +
          '<button class="cv-tpl-mini" data-my-over="' + esc(t.id) + '" title="用当前画布内容覆盖这个模板（名称不变）">覆盖更新</button>' +
          '<button class="cv-tpl-mini" data-my-rename="' + esc(t.id) + '" title="给这个模板改名">改名</button>' +
          '<button class="cv-tpl-del" data-my-del="' + esc(t.id) + '" title="删除这个模板">删除</button>';
      return '<article class="cv-tpl-card cv-tpl-mine' + (editing ? ' editing' : '') + '" data-my-tpl="' + esc(t.id) + '">' +
        '<div class="cv-tpl-top"><i class="cv-tpl-ic">★</i>' + titleHtml + '</div>' +
        '<div class="cv-tpl-flow">' + flow + '</div>' +
        '<p class="cv-tpl-desc">' + nds.length + ' 个节点 · ' + eds.length + ' 条连线' + (when ? ' · ' + esc(when) + ' 更新' : '') + '</p>' +
        '<div class="cv-tpl-actions">' + actions + '</div></article>';
    }).join('');
  }

  function startRenameTpl(id) {
    editingTplId = id;
    renderTplMine();
    const inp = document.querySelector('[data-my-rninput]');
    if (inp) { inp.focus(); try { inp.select(); } catch (_) {} }
  }
  function scrollMineIntoView(id) {
    setTimeout(() => {
      const card = document.querySelector('#cvTplMineGrid [data-my-tpl="' + id + '"]');
      if (card) { try { card.scrollIntoView({ block: 'nearest' }); } catch (_) {} }
    }, 20);
  }
  function cancelRenameTpl() { editingTplId = null; renderTplMine(); }
  async function commitRenameTpl(id) {
    const tpl = MY_TPL.find((t) => t.id === id);
    if (!tpl) { cancelRenameTpl(); return; }
    const inp = document.querySelector('[data-my-rninput]');
    const name = ((inp && inp.value) || '').replace(/\s+/g, ' ').trim().slice(0, 24);
    if (!name) { toast('模板名称不能为空', true); if (inp) inp.focus(); return; }
    if (name === tpl.name) { cancelRenameTpl(); return; }
    try {
      const r = await api('/api/canvas/templates/rename', { id, name });
      const item = (r && r.item) || Object.assign({}, tpl, { name });
      MY_TPL = MY_TPL.map((t) => (t.id === id ? item : t));
      editingTplId = null;
      renderTplMine();
      scrollMineIntoView(id);
      toast('已改名为「' + item.name + '」');
    } catch (e) {
      toast('改名失败：' + (e.message || '未知错误'), true);
    }
  }
  async function overwriteMyTemplate(id) {
    const tpl = MY_TPL.find((t) => t.id === id);
    if (!tpl) return;
    if (S.running) { toast('工作流正在运行，等跑完再覆盖模板'); return; }
    if (!S.nodes.length) { toast('画布还是空的，没有可覆盖的内容', true); return; }
    try {
      const d = editableCanvasData();
      const r = await api('/api/canvas/templates/save', { id, name: tpl.name, nodes: d.nodes, edges: d.edges });
      const item = (r && r.item) || tpl;
      MY_TPL = [item].concat(MY_TPL.filter((t) => t.id !== item.id));
      editingTplId = null;
      renderTplMine();
      scrollMineIntoView(item.id);
      toast('已用当前画布覆盖模板「' + item.name + '」');
    } catch (e) {
      toast('覆盖模板失败：' + (e.message || '未知错误'), true);
    }
  }

  async function loadMyTemplates(force) {
    const wrap = $('cvTplMineWrap'), grid = $('cvTplMineGrid'), cnt = $('cvTplMineCount');
    if (myTplLoaded && !force) { renderTplMine(); return; }
    if (wrap && grid) {
      wrap.classList.remove('hidden');
      if (cnt) cnt.textContent = '加载中…';
      grid.innerHTML = '<div class="cv-lib-empty">读取我的模板…</div>';
    }
    try {
      const res = await cvFetch('/api/canvas/templates', { cache: 'no-store', headers: libHeaders() }, 2);
      if (!res.ok) throw new Error('读取失败 ' + res.status);
      const d = await res.json();
      MY_TPL = Array.isArray(d.items) ? d.items : [];
      myTplLoaded = true;
    } catch (e) {
      MY_TPL = []; myTplLoaded = false;
      if (wrap && grid) {
        wrap.classList.remove('hidden');
        if (cnt) cnt.textContent = '';
        grid.innerHTML = '<div class="cv-lib-empty">我的模板加载失败：' + esc(e.message || '未知错误') +
          '<br><button class="cv-btn" data-tplmretry="1" style="margin-top:8px">重新加载</button></div>';
      }
      return;
    }
    renderTplMine();
  }

  function editableCanvasData() {
    const ids = new Set();
    const nodes = S.nodes.map((n) => {
      ids.add(n.id);
      return { id: n.id, type: n.type, x: Math.round(n.x), y: Math.round(n.y),
               data: JSON.parse(JSON.stringify(n.data || {})) };
    });
    const edges = S.edges.filter((e) => ids.has(e.from) && ids.has(e.to))
      .map((e) => ({ id: e.id, from: e.from, to: e.to }));
    return { nodes, edges };
  }

  async function saveMyTemplate() {
    const inp = $('cvTplName'); if (!inp) return;
    const name = (inp.value || '').trim();
    if (!name) { toast('先给模板起个名字，再保存', true); inp.focus(); return; }
    if (!S.nodes.length) { toast('画布还是空的：先搭好节点再存模板', true); return; }
    const btn = $('cvTplSaveBtn'); if (btn) btn.disabled = true;
    try {
      const d = editableCanvasData();
      const r = await api('/api/canvas/templates/save', { name, nodes: d.nodes, edges: d.edges });
      if (!r || !r.item) throw new Error('保存失败');
      MY_TPL = [r.item].concat(MY_TPL.filter((t) => t.id !== r.item.id));
      myTplLoaded = true;
      inp.value = '';
      renderTplMine();
      const wrap = $('cvTplMineWrap');
      if (wrap && !wrap.classList.contains('hidden')) {
        setTimeout(() => { try { wrap.scrollIntoView({ block: 'nearest' }); } catch (_) {} }, 20);
      }
      toast('已保存模板「' + r.item.name + '」：可在「我的模板」里随时套用');
    } catch (e) {
      toast('保存模板失败：' + (e.message || '未知错误'), true);
    } finally { if (btn) btn.disabled = false; }
  }

  function applyMyTemplate(tpl) {
    if (!tpl) return;
    if (S.running) { toast('工作流正在运行，等跑完再换模板'); return; }
    if (!Array.isArray(tpl.nodes) || !tpl.nodes.length) { toast('这个模板是空的', true); return; }
    const had = S.nodes.length;
    snapshot();
    world.innerHTML = '';
    S.nodes = []; S.edges = []; S.sel = null; S.selEdge = null;
    drawEdges();
    const idMap = {};
    tpl.nodes.forEach((nd) => {
      if (!nd || !TYPES[nd.type]) return;
      const data = JSON.parse(JSON.stringify(nd.data || {}));
      const n = addNode(nd.type, Number(nd.x) || 120, Number(nd.y) || 120, data, true);
      idMap[nd.id] = n.id;
    });
    (tpl.edges || []).forEach((e) => {
      const from = idMap[e.from], to = idMap[e.to];
      if (from && to) S.edges.push({ id: uid('e'), from, to });
    });
    drawEdges(); syncHint(); fitsSoon(); save();
    editingTplId = null; S.runFail = []; updateRetryBtn();
    closeTplModal();
    toast('已套用「' + tpl.name + '」模板' + (had ? '（原画布可撤销）' : ''));
  }

  async function deleteMyTemplate(id) {
    const tpl = MY_TPL.find((t) => t.id === id);
    if (!tpl) return;
    try {
      await api('/api/canvas/templates/delete', { id });
      MY_TPL = MY_TPL.filter((t) => t.id !== id);
      if (editingTplId === id) editingTplId = null;
      renderTplMine();
      toast('已删除模板「' + tpl.name + '」');
    } catch (e) {
      toast('删除模板失败：' + (e.message || '未知错误'), true);
    }
  }

  function openTplModal() {
    editingTplId = null;
    renderTplModal();
    const inp = $('cvTplName'); if (inp) inp.value = '';
    $('cvTplModal').classList.remove('hidden');
    loadMyTemplates(true);
  }
  function closeTplModal() { const m = $('cvTplModal'); if (m) m.classList.add('hidden'); }
  function useTemplate(id) {
    const tpl = CV_TPL.find((t) => t.id === id);
    if (!tpl) return;
    if (S.running) { toast('工作流正在运行，等跑完再换模板'); return; }
    const had = S.nodes.length;
    buildTemplate(id, true);
    closeTplModal();
    toast('已套用「' + tpl.name + '」模板' + (tpl.tip ? '：' + tpl.tip : '') + (had ? '（原画布可撤销）' : ''));
  }

  // ---------------------------------------------------------------- 复制 / 粘贴节点
  let clipNode = null;
  function cloneNodeData(n) {
    const d = {};
    Object.keys(n.data || {}).forEach((k) => { d[k] = n.data[k]; });
    return { type: n.type, data: d };
  }
  function addClonedNode(src, x, y) {
    const n = addNode(src.type, x, y, src.data || {});
    if (src.out) {
      n.vers = Array.isArray(src.vers) ? JSON.parse(JSON.stringify(src.vers)) : [JSON.parse(JSON.stringify(src.out))];
      n.vidx = Math.min(Number(src.vidx) || 0, n.vers.length - 1);
      n.out = n.vers[n.vidx] || null;
      n.status = 'ok'; n.note = src.note || '';
      paintNode(n);
    }
    return n;
  }
  function duplicateNode(n) {
    if (!n) return null;
    const c = addClonedNode(n, n.x + 36, n.y + 36);
    selectNode(c.id);
    drawEdges(); save();
    toast('已复制节点：参数与产物都保留，可改提示词再单独运行');
    return c;
  }
  function copySelected() {
    const n = S.sel ? nodeById(S.sel) : null;
    if (!n) return false;
    clipNode = cloneNodeData(n);
    toast('已复制「' + TYPES[n.type].title + '」，按 Ctrl+V 粘贴');
    return true;
  }
  function pasteCopied() {
    if (!clipNode) return false;
    const base = S.sel ? nodeById(S.sel) : null;
    const c = addClonedNode(clipNode, base ? base.x + 48 : 160 + S.nodes.length * 20,
                                     base ? base.y + 48 : 140 + S.nodes.length * 20);
    selectNode(c.id); drawEdges(); save();
    toast('已粘贴「' + TYPES[c.type].title + '」');
    return true;
  }

  function fitsSoon() { setTimeout(fitView, 30); }

  // ---------------------------------------------------------------- 资产库
  const CVLIB = { items: [], q: '', mode: 'add', target: '', media: 'image' };

  async function openCvLib(mode, node, media) {
    CVLIB.mode = (mode === 'ref' || mode === 'clip' || mode === 'replace') ? mode : 'add';
    CVLIB.target = node ? node.id : '';
    CVLIB.media = media || ((CVLIB.mode === 'clip' || CVLIB.mode === 'replace') ? 'video' : 'image');
    CVLIB.q = '';
    const si = $('cvLibSearch'); if (si) { si.value = ''; si.placeholder = CVLIB.media === 'video' ? '搜视频提示词 / 模型…' : '搜提示词 / 模型…'; }
    $('cvLib').classList.remove('hidden');
    await loadCvLib();
  }
  function closeCvLib() {
    $('cvLib').classList.add('hidden');
    CVLIB.mode = 'add'; CVLIB.target = ''; CVLIB.media = 'image';
  }

  function cvLibSumText() {
    if (CVLIB.media === 'video') {
      if (CVLIB.mode === 'replace') return '选择一段视频替换时间线上的这个镜头（原片起止会重置，旁白与配音保留）';
      if (CVLIB.mode === 'clip') return CVLIB.items.length
        ? ('共 ' + CVLIB.items.length + ' 段视频 · 点「加入时间线」追加为镜头，再裁剪 / 排序 / 配字幕')
        : '资产库里还没有视频：生成一个镜头或在创作台 / 时间线上传视频';
      return '选择视频加入画布';
    }
    if (CVLIB.mode === 'ref') return '选择一张图作为这个图像节点的参考图：点卡片上的「选为参考图」，下次运行会参考它的角色与风格';
    return CVLIB.items.length
      ? ('共 ' + CVLIB.items.length + ' 张 · 点「加入画布」生成已就绪的图像节点，可接到视频节点当首帧')
      : '生成过的图会存在这里';
  }

  function renderCvLib() {
    const grid = $('cvLibGrid');
    const sum = $('cvLibSum');
    if (sum) sum.textContent = cvLibSumText();
    if (!CVLIB.items.length) {
      const what = CVLIB.media === 'video' ? '视频' : '图';
      grid.innerHTML = '<div class="cv-lib-empty">' + (CVLIB.q
        ? '没有匹配「' + esc(CVLIB.q) + '」的' + what
        : '资产库还是空的：生成一个' + (CVLIB.media === 'video' ? '镜头' : '图') + '，或直接点右上角上传，就会存进来') + '</div>';
      return;
    }
    const isVid = CVLIB.media === 'video';
    const addTxt = CVLIB.mode === 'ref' ? '选为参考图' : CVLIB.mode === 'clip' ? '＋ 加入时间线'
      : CVLIB.mode === 'replace' ? '替换这一段' : '＋ 加入画布';
    grid.innerHTML = CVLIB.items.map((a) => {
      const tags = [a.category_name || (isVid ? '视频' : '图片')];
      if (a.engine === 'free') tags.push('免费引擎'); else if (a.model) tags.push(a.model);
      const thumb = isVid
        ? '<video src="' + esc(a.url) + '" muted loop playsinline preload="metadata"></video><span class="cv-lib-badge">视频</span>'
        : '<img src="' + esc(a.url) + '" alt="" loading="lazy" />';
      return '<article class="cv-lib-card" data-id="' + esc(a.id) + '">' +
        '<div class="cv-lib-thumb">' + thumb +
          (a.favorite ? '<span class="cv-lib-star" title="已收藏">★</span>' : '') + '</div>' +
        '<p class="cv-lib-prompt" title="' + esc(a.prompt || '') + '">' + esc(a.prompt || a.label || (isVid ? '无提示词' : '无提示词')) + '</p>' +
        '<div class="cv-lib-tags">' + tags.map((t) => '<span>' + esc(t) + '</span>').join('') + '</div>' +
        '<button class="cv-lib-add" data-ladd="' + esc(a.id) + '">' + addTxt + '</button>' +
        '</article>';
    }).join('');
    if (isVid) {
      // 视频卡片悬停预览：不自动播放带声音，只静音看运镜
      grid.querySelectorAll('.cv-lib-thumb video').forEach((v) => {
        const card = v.closest('.cv-lib-card');
        if (!card) return;
        card.addEventListener('mouseenter', () => { try { v.currentTime = 0; v.play().catch(() => {}); } catch (_) {} });
        card.addEventListener('mouseleave', () => { try { v.pause(); } catch (_) {} });
      });
    }
  }

  async function loadCvLib() {
    const grid = $('cvLibGrid');
    if (!grid) return;
    grid.innerHTML = '<div class="cv-lib-empty">加载中…</div>';
    try {
      const qs = new URLSearchParams({ q: CVLIB.q || '', media: CVLIB.media || 'image', limit: '120' });
      const res = await cvFetch('/api/library?' + qs.toString(), { cache: 'no-store', headers: libHeaders() }, 3);
      let d = {};
      try { d = await res.json(); } catch (_) { d = {}; }
      if (!res.ok) throw new Error(d.detail || ('读取失败 ' + res.status));
      CVLIB.items = d.items || [];
      renderCvLib();
    } catch (e) {
      grid.innerHTML = '<div class="cv-lib-empty">资产库加载失败：' + esc(e.message || '未知错误') +
        '<br><button class="cv-lib-add" data-lretry="1" style="margin-top:8px">重新加载</button></div>';
    }
  }

  async function addAssetToCanvas(id) {
    const a = CVLIB.items.find((x) => x.id === id);
    if (!a) return;
    try {
      const cid = await ensureCanvas();
      const d = await api('/api/library/apply', { id, session_id: cid, kind: 'canvas' });
      // 放到现有节点下方空位，避免盖在已有节点上；没有节点时才放在视野中心
      let px, py;
      if (S.nodes.length) {
        px = Math.min(...S.nodes.map((x) => x.x));
        // 用真实渲染高度算底部，节点带参考图行/多版本后不会按固定 260 估算而叠在一起
        let bottom = 0;
        document.querySelectorAll('.node').forEach((el) => {
          bottom = Math.max(bottom, el.offsetTop + el.offsetHeight);
        });
        py = (bottom || Math.max(...S.nodes.map((x) => x.y + 260))) + 30;
      } else {
        const r = stage.getBoundingClientRect();
        const p = toWorld(r.left + r.width * 0.5, r.top + r.height * 0.38);
        px = p.x - 132; py = p.y - 80;
      }
      const n = addNode('image', px, py, { prompt: a.prompt || '', ratio: a.ratio || '16:9' });
      n.out = { kind: 'image', url: d.url, file: d.file };
      n.status = 'ok'; n.note = '来自资产库';
      paintNode(n); drawEdges(); save(); fitsSoon();
      closeCvLib();
      toast('已加入画布：可连线到视频节点当首帧');
    } catch (e) {
      toast('加入画布失败：' + (e.message || '未知错误'), true);
    }
  }

  async function setNodeRefFromLib(nodeId, id) {
    const n = nodeById(nodeId);
    if (!n || n.type !== 'image') { toast('节点已不存在，请重新点「选参考图」', true); return; }
    try {
      const cid = await ensureCanvas();
      const d = await api('/api/library/apply', { id, session_id: cid, kind: 'canvas' });
      n.data.ref = d.file; n.data.refUrl = d.url;
      const el = document.querySelector('[data-node="' + n.id + '"]');
      if (el) {
        const box = el.querySelector('[data-refbox]');
        if (box) { box.innerHTML = refBoxHtml(n.data); bindRef(el, n); }
      }
      save();
      closeCvLib();
      toast('已设为参考图：下次运行这个节点会参考它的角色与风格');
    } catch (e) {
      toast('设置参考图失败：' + (e.message || '未知错误'), true);
    }
  }

  function bindLibUI() {
    if (!$('cvLibBtn')) return;
    $('cvLibBtn').addEventListener('click', () => openCvLib('add'));
    $('cvLibClose').addEventListener('click', closeCvLib);
    $('cvLib').addEventListener('click', (e) => {
      if (e.target.closest('[data-lclose]')) { closeCvLib(); return; }
      if (e.target.closest('[data-lretry]')) { loadCvLib(); return; }
      const b = e.target.closest('[data-ladd]');
      if (b && !b.disabled) {
        if (CVLIB.mode === 'ref') setNodeRefFromLib(CVLIB.target, b.dataset.ladd);
        else if (CVLIB.mode === 'clip') addTimelineClipFromLib(b.dataset.ladd);
        else if (CVLIB.mode === 'replace') replaceTimelineClipFromLib(CVLIB.target, b.dataset.ladd);
        else addAssetToCanvas(b.dataset.ladd);
      }
    });
    let libT = null;
    $('cvLibSearch').addEventListener('input', (e) => {
      clearTimeout(libT);
      libT = setTimeout(() => { CVLIB.q = e.target.value.trim(); loadCvLib(); }, 260);
    });
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && !$('cvLib').classList.contains('hidden')) { e.preventDefault(); closeCvLib(); }
    });
  }

  // ---------------------------------------------------------------- 时间线精剪
  // S.timeline 随画布一起存云端：{ clips, subs, opts, inited }
  // clips: [{ id, node_id, file, url, name, start, end, dur, audio, audioName, audio_id, narration }]
  // opts:  { ratio, resolution, transition, subtitle_style, label, bgm, bgm_id, bgm_name, bgm_volume(0..1), clean_export }
  const TL = { audio: [], audioLoaded: false, busy: false };
  const TL_RATIO_LABEL = { '16:9': '16:9 横屏', '9:16': '9:16 竖屏', '1:1': '1:1 方形', '4:3': '4:3 横屏', '3:4': '3:4 竖屏' };
  const TL_STYLE_FALLBACK = [{ v: 'classic', t: '经典白字' }, { v: 'bar', t: '电影底栏' }, { v: 'yellow', t: '醒目黄字' }, { v: 'card', t: '白底黑字' }];
  let tlSaveT = null;

  const tlUid = () => 'tc' + Date.now().toString(36) + Math.random().toString(36).slice(2, 6);
  const tlRound = (n) => Math.round((Number(n) || 0) * 100) / 100;

  function tlDefaultOpts() {
    return { ratio: '16:9', resolution: '720p', transition: 'cut', subtitle_style: 'classic',
             label: true, bgm: '', bgm_id: '', bgm_name: '', bgm_volume: 0.22, clean_export: false };
  }

  function tlEnsure() {
    if (!S.timeline || typeof S.timeline !== 'object') S.timeline = {};
    const t = S.timeline;
    if (!Array.isArray(t.clips)) t.clips = [];
    if (!Array.isArray(t.subs)) t.subs = [];
    t.opts = Object.assign(tlDefaultOpts(), t.opts || {});
    t.clips.forEach((c, i) => {
      if (!c.id) c.id = tlUid() + i;
      c.node_id = c.node_id || ''; c.file = c.file || ''; c.url = c.url || ''; c.name = c.name || '';
      c.dur = Math.max(0, Number(c.dur) || 0);
      c.start = Math.max(0, Number(c.start) || 0);
      if (c.end == null || !(Number(c.end) > 0)) c.end = c.dur || 0;
      c.end = Math.max(0, Number(c.end) || 0);
      c.audio = c.audio || ''; c.audioName = c.audioName || ''; c.audio_id = c.audio_id || '';
      c.narration = c.narration || '';
    });
    return t;
  }

  function tlDur(c) { return c && c.dur > 0 ? c.dur : 0; }

  function tlSpan(c) {
    const dur = tlDur(c);
    let s = Math.max(0, Number(c.start) || 0);
    let e = Number(c.end) || 0;
    if (dur > 0) {
      s = Math.min(s, dur);
      e = e > 0 ? Math.min(e, dur) : dur;
      return Math.max(0.15, e - s);
    }
    if (e > s && e > 0) return Math.max(0.15, e - s);
    return 3;
  }

  function tlTotal() { return tlEnsure().clips.reduce((sum, c) => sum + tlSpan(c), 0); }

  function tlUrl(c) {
    if (c.url) return c.url;
    if (!c.file) return '';
    return '/api/asset/' + encodeURIComponent(S.canvasId) + '/' + encodeURIComponent(c.file);
  }

  function tlFillFromNodes(t) {
    const vids = S.nodes.filter((n) => n.out && n.out.kind === 'video' && n.out.file)
      .sort((a, b) => (a.x - b.x) || (a.y - b.y));
    t.clips = vids.map((n, i) => {
      const d = tlRound(n.out.duration);
      return { id: tlUid() + i, node_id: n.id, file: n.out.file, url: n.out.url || '', 
               name: ((n.data && n.data.prompt) || '').trim().slice(0, 26) || ('画布镜头 ' + (i + 1)),
               start: 0, end: d, dur: d, audio: '', audioName: '', audio_id: '', narration: '' };
    });
    t.inited = true;
  }

  function tlSaveSoon() {
    clearTimeout(tlSaveT);
    tlSaveT = setTimeout(() => { tlSaveT = null; save(); }, 320);
  }

  function tlUpdateSum() {
    const t = tlEnsure();
    const el = $('cvTlSum');
    if (el) el.textContent = t.clips.length
      ? ('时间线 ' + t.clips.length + ' 段镜头 · 约 ' + tlTotal().toFixed(1) + ' 秒 · 可裁剪 / 排序 / 换镜头 / 加配音 BGM / 逐句字幕')
      : '裁剪 / 排序 / 替换镜头，加配音、BGM、逐句字幕后导出成片';
  }

  function tlRenderStatic() {
    const o = tlEnsure().opts, cfg = S.cfg || {};
    const rsel = $('cvTlRatio');
    if (rsel) {
      const list = (Array.isArray(cfg.ratios) && cfg.ratios.length ? cfg.ratios : ['16:9', '9:16', '1:1'])
        .map((v) => (typeof v === 'string' ? { v, t: TL_RATIO_LABEL[v] || v } : v));
      rsel.innerHTML = list.map((x) => '<option value="' + esc(x.v) + '">' + esc(x.t || x.v) + '</option>').join('');
      rsel.value = list.some((x) => x.v === o.ratio) ? o.ratio : '16:9';
      if (!list.some((x) => x.v === o.ratio)) o.ratio = '16:9';
    }
    const rres = $('cvTlRes'); if (rres) rres.value = o.resolution === '1080p' ? '1080p' : '720p';
    const tr = $('cvTlTrans'); if (tr) tr.value = o.transition === 'fade' ? 'fade' : 'cut';
    const st = $('cvTlSubStyle');
    if (st) {
      const themes = (Array.isArray(cfg.subtitle_themes) && cfg.subtitle_themes.length) ? cfg.subtitle_themes : TL_STYLE_FALLBACK;
      st.innerHTML = themes.map((x) => '<option value="' + esc(x.v) + '">' + esc(x.t || x.v) + '</option>').join('');
      st.value = themes.some((x) => x.v === o.subtitle_style) ? o.subtitle_style : 'classic';
      if (!themes.some((x) => x.v === o.subtitle_style)) o.subtitle_style = 'classic';
    }
    const lb = $('cvTlLabel'); if (lb) lb.checked = !!o.label;
    const cl = $('cvTlClean'); if (cl) cl.checked = !!o.clean_export;
    const vol = Math.round(Math.max(0, Math.min(1, Number(o.bgm_volume) || 0)) * 100);
    const vr = $('cvTlBgmVol'); if (vr) vr.value = String(vol);
    const vv = $('cvTlBgmVolVal'); if (vv) vv.textContent = vol + '%';
    tlRenderBgmOptions();
  }

  function tlRenderBgmOptions() {
    const sel = $('cvTlBgm'); if (!sel) return;
    const o = tlEnsure().opts;
    const list = TL.audio || [];
    const cur = o.bgm || '';
    const hit = cur ? list.find((a) => cur.indexOf('lib-' + a.id) === 0) : null;
    let html = '<option value="">无 BGM</option>';
    if (cur && !hit) html += '<option value="__cur">' + esc((o.bgm_name || '当前 BGM').slice(0, 24)) + '</option>';
    list.forEach((a) => {
      const label = (a.prompt || a.label || '资产库音频').slice(0, 24);
      html += '<option value="' + esc(a.id) + '">' + esc(label) + '</option>';
    });
    sel.innerHTML = html;
    sel.value = cur ? (hit ? hit.id : '__cur') : '';
    if (sel.value !== (cur ? (hit ? hit.id : '__cur') : '')) sel.value = '';
  }

  function tlAudioOptionsHtml(c) {
    const list = TL.audio || [];
    const cur = c.audio || '';
    const hit = cur ? list.find((a) => cur.indexOf('lib-' + a.id) === 0) : null;
    let html = '<option value="">无配音</option>';
    if (cur && !hit) html += '<option value="__cur">' + esc((c.audioName || '当前配音').slice(0, 20)) + '</option>';
    list.forEach((a) => {
      const label = (a.prompt || a.label || '资产库音频').slice(0, 20);
      html += '<option value="' + esc(a.id) + '">' + esc(label) + '</option>';
    });
    return html;
  }

  function tlAudioSelectValue(c) {
    const list = TL.audio || [];
    const cur = c.audio || '';
    if (!cur) return '';
    const hit = list.find((a) => cur.indexOf('lib-' + a.id) === 0);
    return hit ? hit.id : '__cur';
  }

  function renderTlClips() {
    const box = $('cvTlClips'); if (!box) return;
    const t = tlEnsure();
    if (!t.clips.length) {
      box.innerHTML = '<div class="cv-lib-empty">时间线还没有镜头<br>先在画布运行「视频生成」节点，或点右上角「＋ 资产库镜头」「＋ 上传视频」<br>之后就能在这里裁剪、排序、换镜头、加配音和字幕</div>';
      tlUpdateSum();
      return;
    }
    box.innerHTML = t.clips.map((c, i) => {
      const dur = tlDur(c);
      const endVal = c.end > 0 ? c.end : (dur || 0);
      const span = tlSpan(c);
      const url = tlUrl(c);
      return '<div class="tl-clip" data-clip="' + esc(c.id) + '">' +
        '<div class="tl-clip-thumb"><video src="' + esc(url) + '" muted loop playsinline preload="metadata" data-tlvid></video>' +
          '<span class="tl-clip-idx">' + (i + 1) + '</span></div>' +
        '<div class="tl-clip-main">' +
          '<div class="tl-clip-top"><b title="' + esc(c.name || c.file || '') + '">' + esc(c.name || c.file || '未命名镜头') + '</b>' +
            '<span class="tl-dur" data-tldur>' + (dur > 0 ? '原片 ' + dur.toFixed(1) + 's · ' : '') + '取 ' + span.toFixed(1) + 's</span>' +
            '<div class="tl-clip-btns">' +
              '<button class="tl-ic" data-tlmove="-1" title="上移"' + (i === 0 ? ' disabled' : '') + '>↑</button>' +
              '<button class="tl-ic" data-tlmove="1" title="下移"' + (i === t.clips.length - 1 ? ' disabled' : '') + '>↓</button>' +
              '<button class="tl-ic wide" data-tlrep title="从资产库换一段视频素材">替换</button>' +
              '<button class="tl-ic danger" data-tldel title="从时间线移除（不删画布节点）">×</button>' +
            '</div></div>' +
          '<div class="tl-clip-row">' +
            '<label class="tl-mini">起点<input type="number" data-tlstart min="0" step="0.1" value="' + c.start.toFixed(1) + '" />s</label>' +
            '<label class="tl-mini">终点<input type="number" data-tlend min="0" step="0.1" value="' + Number(endVal).toFixed(1) + '"' + (dur > 0 ? ' max="' + dur.toFixed(2) + '"' : '') + ' />s</label>' +
            '<span class="tl-dur" data-tlspan>' + span.toFixed(1) + 's</span>' +
          '</div>' +
          '<div class="tl-clip-row">' +
            '<label class="tl-mini grow"><span>配音</span><select data-tlaudio>' + tlAudioOptionsHtml(c) + '</select></label>' +
          '</div>' +
          '<textarea class="tl-narr" data-tlnarr rows="1" placeholder="这一段旁白文案（按旁白重新生成字幕时用；留空则这段不出字幕）">' + esc(c.narration) + '</textarea>' +
        '</div></div>';
    }).join('');
    t.clips.forEach((c, i) => {
      const card = box.querySelector('[data-clip="' + c.id + '"]');
      if (!card) return;
      const sel = card.querySelector('[data-tlaudio]');
      if (sel) sel.value = tlAudioSelectValue(c);
    });
    tlUpdateSum();
  }

  function tlUpdateSpan(card, c) {
    if (!card) return;
    const dur = tlDur(c), span = tlSpan(c);
    const sp = card.querySelector('[data-tlspan]'); if (sp) sp.textContent = span.toFixed(1) + 's';
    const dd = card.querySelector('[data-tldur]');
    if (dd) dd.textContent = (dur > 0 ? '原片 ' + dur.toFixed(1) + 's · ' : '') + '取 ' + span.toFixed(1) + 's';
    tlUpdateSum();
  }

  function tlWriteTrim(card, c) {
    const a = card.querySelector('[data-tlstart]'), b = card.querySelector('[data-tlend]');
    if (a) a.value = c.start.toFixed(1);
    if (b) b.value = (c.end > 0 ? c.end : tlDur(c)).toFixed(1);
  }

  function tlLooseTrim(card, c) {
    const a = card.querySelector('[data-tlstart]'), b = card.querySelector('[data-tlend]');
    const s = Number(a && a.value), e = Number(b && b.value);
    if (isFinite(s)) c.start = Math.max(0, s);
    if (isFinite(e)) c.end = e > 0 ? e : (tlDur(c) || 0);
    tlUpdateSpan(card, c);
    tlSaveSoon();
  }

  function tlClampTrim(card, c) {
    const dur = tlDur(c);
    let s = Math.max(0, Number(c.start) || 0);
    let e = Number(c.end) || 0;
    if (dur > 0) {
      s = Math.min(s, Math.max(0, dur - 0.15));
      e = e <= 0 ? dur : Math.min(e, dur);
      if (e < s + 0.15) e = Math.min(dur, tlRound(s + 0.15));
    } else if (e > 0 && e < s + 0.15) {
      e = tlRound(s + 0.15);
    }
    c.start = tlRound(s);
    c.end = tlRound(e > 0 ? e : dur);
    tlWriteTrim(card, c);
    tlUpdateSpan(card, c);
    save();
  }

  function renderTlSubs() {
    const box = $('cvTlSubs'); if (!box) return;
    const t = tlEnsure();
    if (!t.subs.length) {
      box.innerHTML = '<div class="cv-tl-subempty">还没有自定义字幕：导出时会按每段旁白的起止自动生成并烧录；也可以点「按旁白重新生成」拆成逐句，再改起止秒数与文案。</div>';
      return;
    }
    box.innerHTML = t.subs.map((s, i) =>
      '<div class="tl-sub" data-sub="' + i + '">' +
        '<input type="number" data-sb="start" min="0" step="0.1" value="' + Number(s.start || 0).toFixed(1) + '" title="开始（秒）" />' +
        '<input type="number" data-sb="end" min="0" step="0.1" value="' + Number(s.end || 0).toFixed(1) + '" title="结束（秒）" />' +
        '<input type="text" data-sb="text" value="' + esc(s.text || '') + '" placeholder="字幕文案（留空=不显示）" maxlength="80" />' +
        '<button data-sbdel title="删除这句">×</button>' +
      '</div>').join('');
  }

  function renderTl() {
    tlRenderStatic();
    renderTlClips();
    renderTlSubs();
    tlUpdateSum();
  }

  function tlCleanSub(text) {
    const s = String(text || '').trim().replace(/^[，,、。；;：:\s]+/, '').replace(/[，,、。；;：:]+$/, '').trim();
    return s || String(text || '').trim();
  }

  function tlSplitNarration(text) {
    const raw = String(text || '').replace(/\s+/g, ' ').trim();
    if (!raw) return [];
    const sentences = raw.match(/[^。！？!?；;…]+[。！？!?；;…]*/g) || [raw];
    const out = [];
    sentences.forEach((p) => {
      p = p.trim();
      if (!p) return;
      if (p.length <= 18) { out.push(p); return; }
      const segs = p.match(/[^，,、：:]+[，,、：:]*/g) || [p];
      let buf = '';
      segs.forEach((sg) => {
        if (sg.length > 20) {
          if (buf) { out.push(buf); buf = ''; }
          for (let k = 0; k < sg.length; k += 16) out.push(sg.slice(k, k + 16));
        } else if (buf && buf.length + sg.length > 18) {
          out.push(buf); buf = sg;
        } else {
          buf += sg;
        }
      });
      if (buf) out.push(buf);
    });
    return out.map(tlCleanSub).filter(Boolean);
  }

  function tlRegenSubs() {
    const t = tlEnsure();
    if (!t.clips.length) { toast('时间线还没有镜头，先加镜头再生成字幕', true); return; }
    const items = [];
    let cursor = 0;
    t.clips.forEach((c) => {
      const span = tlSpan(c);
      const chunks = tlSplitNarration(c.narration);
      if (chunks.length) {
        const totalChars = chunks.reduce((a, b) => a + b.length, 0) || 1;
        const clipEnd = cursor + span;
        let pos = cursor;
        chunks.forEach((ch) => {
          const seg = span * ch.length / totalChars;
          const s = Math.round(pos * 10) / 10;
          const eRaw = Math.min(clipEnd, Math.max(pos + 0.3, pos + seg));
          const e = Math.round(eRaw * 10) / 10;
          const end = Math.max(s + 0.2, e);
          items.push({ start: s, end: Math.round(end * 10) / 10, text: ch });
          pos += seg;
        });
      }
      cursor += span;
    });
    if (!items.length) {
      toast('各段旁白还是空的：先在下方的旁白文案里写句子，再点「按旁白重新生成」', true);
      return;
    }
    t.subs = items;
    renderTlSubs();
    save();
    toast('已按旁白拆成 ' + items.length + ' 句字幕：可逐句改起止秒数与文案');
  }

  function tlAddSub() {
    const t = tlEnsure();
    const total = tlTotal();
    const last = t.subs[t.subs.length - 1];
    let s = last ? Math.max(0, Number(last.end) || 0) : 0;
    if (total > 0) s = Math.min(s, Math.max(0, total - 0.3));
    let e = s + 2;
    if (total > 0) e = Math.min(Math.max(e, s + 0.3), total);
    if (e <= s) e = s + 0.3;
    s = Math.round(s * 10) / 10; e = Math.max(s + 0.2, Math.round(e * 10) / 10);
    t.subs.push({ start: s, end: e, text: '' });
    renderTlSubs();
    save();
    const rows = document.querySelectorAll('#cvTlSubs .tl-sub');
    const row = rows[rows.length - 1];
    const inp = row && row.querySelector('[data-sb="text"]');
    if (inp) inp.focus();
  }

  async function loadTlAudio() {
    try {
      const res = await cvFetch('/api/library?media=audio&limit=120', { cache: 'no-store', headers: libHeaders() }, 2);
      let d = {};
      try { d = await res.json(); } catch (_) { d = {}; }
      if (!res.ok) throw new Error(d.detail || ('读取失败 ' + res.status));
      TL.audio = (d.items || []).map((a) => ({ id: a.id, label: a.label || a.prompt || '资产库音频',
                                               prompt: a.prompt || '', url: a.url }));
      TL.audioLoaded = true;
    } catch (e) {
      TL.audio = TL.audio || [];
      console.warn('时间线音频列表加载失败', e);
    }
    const ae = document.activeElement;
    const typingInClips = ae && ae.closest && ae.closest('#cvTlClips');
    if (typingInClips) {
      // 用户正在输入旁白：只刷新下拉选项，不重绘片段卡片
      document.querySelectorAll('#cvTlClips [data-clip]').forEach((card) => {
        const c = tlEnsure().clips.find((x) => x.id === card.dataset.clip);
        const sel = card.querySelector('[data-tlaudio]');
        if (!c || !sel) return;
        sel.innerHTML = tlAudioOptionsHtml(c);
        sel.value = tlAudioSelectValue(c);
      });
    } else {
      renderTlClips();
    }
    tlRenderBgmOptions();
  }

  async function tlApplyAudio(clipId, val) {
    const t = tlEnsure();
    const c = t.clips.find((x) => x.id === clipId);
    if (!c) return;
    if (!val) {
      c.audio = ''; c.audioName = ''; c.audio_id = '';
      save(); toast('已移除这段配音');
      return;
    }
    if (val === '__cur') return;
    const a = (TL.audio || []).find((x) => x.id === val);
    if (!a) return;
    try {
      const cid = await ensureCanvas();
      const d = await api('/api/library/apply', { id: val, session_id: cid, kind: 'canvas_asset' });
      if (d.media && d.media !== 'audio') throw new Error('只能选音频作为配音');
      c.audio = d.file; c.audio_id = val; c.audioName = (a.prompt || a.label || '资产库音频').slice(0, 30);
      save();
      const card = document.querySelector('#cvTlClips [data-clip="' + clipId + '"]');
      const sel = card && card.querySelector('[data-tlaudio]');
      if (sel) { sel.innerHTML = tlAudioOptionsHtml(c); sel.value = tlAudioSelectValue(c); }
      toast('已设为这段镜头的配音：导出时从镜头起点混入（旁白更长会自动补足画面）');
    } catch (e) {
      toast('设置配音失败：' + (e.message || '未知错误'), true);
      const card = document.querySelector('#cvTlClips [data-clip="' + clipId + '"]');
      const sel = card && card.querySelector('[data-tlaudio]');
      if (sel) { sel.innerHTML = tlAudioOptionsHtml(c); sel.value = tlAudioSelectValue(c); }
    }
  }

  async function tlApplyBgm(val) {
    const o = tlEnsure().opts;
    if (!val) {
      o.bgm = ''; o.bgm_id = ''; o.bgm_name = ''; save(); tlRenderBgmOptions();
      toast('已取消 BGM');
      return;
    }
    if (val === '__cur') return;
    const a = (TL.audio || []).find((x) => x.id === val);
    if (!a) return;
    try {
      const cid = await ensureCanvas();
      const d = await api('/api/library/apply', { id: val, session_id: cid, kind: 'canvas_asset' });
      if (d.media && d.media !== 'audio') throw new Error('只有音频资产可以设为 BGM');
      o.bgm = d.file; o.bgm_id = val; o.bgm_name = (a.prompt || a.label || '资产库音频').slice(0, 24);
      save(); tlRenderBgmOptions();
      toast('已设为背景音乐：循环铺满成片，有旁白时自动闪避压低');
    } catch (e) {
      toast('设置 BGM 失败：' + (e.message || '未知错误'), true);
      tlRenderBgmOptions();
    }
  }

  async function tlUploadBgm(file) {
    if (!file) return;
    try {
      const cid = await ensureCanvas();
      const fd = new FormData(); fd.append('file', file, file.name);
      const res = await cvFetch('/api/canvas/upload?canvas_id=' + encodeURIComponent(cid) + '&kind=audio',
        { method: 'POST', headers: libHeaders(), body: fd }, 1);
      let d = {}; try { d = await res.json(); } catch (_) { d = {}; }
      if (!res.ok) throw new Error(d.detail || ('上传失败 ' + res.status));
      const o = tlEnsure().opts;
      o.bgm = d.file; o.bgm_id = ''; o.bgm_name = String(file.name || '上传音频').slice(0, 24);
      const inp = $('cvTlBgmFile'); if (inp) inp.value = '';
      tlRenderBgmOptions(); save();
      toast('已上传并设为 BGM：' + (file.name || '音频'));
    } catch (e) {
      toast('上传 BGM 失败：' + (e.message || '未知错误'), true);
      const inp = $('cvTlBgmFile'); if (inp) inp.value = '';
    }
  }

  async function tlUploadClip(file) {
    if (!file) return;
    try {
      const cid = await ensureCanvas();
      const fd = new FormData(); fd.append('file', file, file.name);
      const res = await cvFetch('/api/canvas/upload?canvas_id=' + encodeURIComponent(cid) + '&kind=video',
        { method: 'POST', headers: libHeaders(), body: fd }, 1);
      let d = {}; try { d = await res.json(); } catch (_) { d = {}; }
      if (!res.ok) throw new Error(d.detail || ('上传失败 ' + res.status));
      const t = tlEnsure();
      const dur = tlRound(d.duration);
      t.clips.push({ id: tlUid(), node_id: '', file: d.file, url: d.url, name: String(file.name || '上传视频').slice(0, 30),
                     start: 0, end: dur, dur: dur, audio: '', audioName: '', audio_id: '', narration: '' });
      t.inited = true;
      const inp = $('cvTlClipFile'); if (inp) inp.value = '';
      renderTlClips(); save();
      toast('已追加镜头：' + (file.name || '上传视频'));
    } catch (e) {
      toast('上传视频失败：' + (e.message || '未知错误'), true);
      const inp = $('cvTlClipFile'); if (inp) inp.value = '';
    }
  }

  async function addTimelineClipFromLib(id) {
    const a = CVLIB.items.find((x) => x.id === id);
    if (!a) return;
    try {
      const cid = await ensureCanvas();
      const d = await api('/api/library/apply', { id, session_id: cid, kind: 'canvas_asset' });
      if (d.media && d.media !== 'video') throw new Error('只能把视频加入时间线');
      const t = tlEnsure();
      const dur = tlRound(d.duration);
      t.clips.push({ id: tlUid(), node_id: '', file: d.file, url: d.url, name: (a.prompt || a.label || '资产库镜头').slice(0, 26),
                     start: 0, end: dur, dur: dur, audio: '', audioName: '', audio_id: '', narration: '' });
      t.inited = true;
      closeCvLib();
      renderTlClips(); save();
      toast('已追加镜头到时间线');
    } catch (e) {
      toast('加入时间线失败：' + (e.message || '未知错误'), true);
    }
  }

  async function replaceTimelineClipFromLib(clipId, aid) {
    const t = tlEnsure();
    const c = t.clips.find((x) => x.id === clipId);
    if (!c) { toast('这个片段已不在时间线，请重新点「替换」', true); closeCvLib(); return; }
    const a = CVLIB.items.find((x) => x.id === aid);
    if (!a) return;
    try {
      const cid = await ensureCanvas();
      const d = await api('/api/library/apply', { id: aid, session_id: cid, kind: 'canvas_asset' });
      if (d.media && d.media !== 'video') throw new Error('只能换成视频素材');
      const dur = tlRound(d.duration);
      c.file = d.file; c.url = d.url; c.node_id = ''; c.name = (a.prompt || a.label || '替换镜头').slice(0, 26);
      c.dur = dur; c.start = 0; c.end = dur;
      closeCvLib();
      renderTlClips(); save();
      toast('已替换镜头素材：旁白与配音保留，裁剪起止已重置');
    } catch (e) {
      toast('替换镜头失败：' + (e.message || '未知错误'), true);
    }
  }

  function closeTimeline() {
    const m = $('cvTimelineModal'); if (!m) return;
    m.classList.add('hidden');
    m.querySelectorAll('video').forEach((v) => { try { v.pause(); } catch (_) {} });
    if (S.canvasId) save();
  }

  async function openTimeline() {
    if (!$('cvTimelineModal')) return;
    if (S.running) { toast('工作流正在运行，等跑完再精剪时间线'); return; }
    try {
      await ensureCanvas();
      save();
      const t = tlEnsure();
      if (!t.clips.length && !t.inited) tlFillFromNodes(t);
      renderTl();
      $('cvTimelineModal').classList.remove('hidden');
      loadTlAudio();
    } catch (e) {
      toast('打开时间线失败：' + (e.message || '未知错误'), true);
    }
  }

  async function exportTimeline() {
    if (TL.busy) return;
    const t = tlEnsure();
    if (!t.clips.length) { toast('时间线上还没有镜头：先运行视频节点，或点「＋ 资产库镜头 / ＋ 上传视频」', true); return; }
    const btn = $('cvTlExportBtn');
    const oldTxt = btn ? btn.textContent : '';
    TL.busy = true;
    if (btn) { btn.disabled = true; btn.textContent = '导出中…'; }
    try {
      const cid = await ensureCanvas();
      const clips = t.clips.map((c) => ({
        node_id: c.node_id || '', file: c.file || '',
        start: tlRound(c.start), end: tlRound(c.end > 0 ? c.end : tlDur(c)),
        audio: c.audio || '', narration: (c.narration || '').trim(),
      }));
      const subs = t.subs
        .filter((s) => String(s.text || '').trim() && (Number(s.end) - Number(s.start)) >= 0.15)
        .map((s) => ({ start: tlRound(s.start), end: tlRound(s.end), text: String(s.text).trim().slice(0, 80) }));
      const o = t.opts;
      const body = {
        canvas_id: cid, clips: clips,
        ratio: o.ratio || '16:9', resolution: o.resolution === '1080p' ? '1080p' : '720p',
        transition: o.transition === 'fade' ? 'fade' : 'cut', subtitle: 'zh',
        subtitle_style: o.subtitle_style || 'classic', subtitle_items: subs.length ? subs : null,
        bgm: o.bgm || '', bgm_volume: Math.max(0, Math.min(1, Number(o.bgm_volume) || 0)),
        label: !!o.label, clean_export: !!o.clean_export,
      };
      await pushCloud();
      const d = await api('/api/canvas/compose', body);
      const secs = Number(d.duration || 0).toFixed(1);
      const v = $('cvExportVideo');
      if (v) { try { v.pause(); } catch (_) {} v.src = d.url; try { v.load(); } catch (_) {} }
      const dl = $('cvExportDl');
      if (dl) { dl.href = d.url; dl.setAttribute('download', (S.title || '画布') + '-成片.mp4'); }
      const srt = $('cvExportSrt');
      if (srt) {
        if (d.srt_url) { srt.href = d.srt_url; srt.setAttribute('download', (S.title || 'canvas') + '-字幕.srt'); srt.classList.remove('hidden'); }
        else srt.classList.add('hidden');
      }
      const cl = $('cvExportClean');
      if (cl) {
        if (d.clean_url) { cl.href = d.clean_url; cl.setAttribute('download', (S.title || '画布') + '-无损版.mp4'); cl.classList.remove('hidden'); }
        else cl.classList.add('hidden');
      }
      const meta = $('cvExportMeta');
      if (meta) meta.textContent = '已导出 ' + d.count + ' 段镜头 · 约 ' + secs + ' 秒' +
        (d.width ? ' · ' + d.width + '×' + d.height : '') + (d.skipped ? ' · 跳过 ' + d.skipped + ' 段失效片段' : '');
      const parts = [];
      if (d.note) parts.push(d.note);
      if (d.bgm) parts.push('已按设定音量混入 BGM（有旁白时自动闪避）');
      parts.push(subs.length ? ('字幕按自定义时间轴 ' + subs.length + ' 句烧录') : '字幕按各段旁白自动生成');
      if (d.clean_url) parts.push('已另出无损版（不烧字幕 / 标识，适合二次剪辑）');
      parts.push('成片已自动存入资产库「成片 · 视频」');
      const note = $('cvExportNote'); if (note) note.textContent = parts.join('；') + '。';
      closeTimeline();
      $('cvExportModal').classList.remove('hidden');
      save();
      toast('成片已导出：' + d.count + ' 段镜头 · ' + secs + ' 秒');
    } catch (e) {
      toast('导出成片失败：' + (e.message || '未知错误'), true);
    } finally {
      TL.busy = false;
      if (btn) { btn.disabled = false; btn.textContent = oldTxt || '导出成片'; }
    }
  }

  function bindTimelineUI() {
    const m = $('cvTimelineModal'); if (!m) return;
    const eb = $('cvExportBtn'); if (eb) eb.addEventListener('click', openTimeline);
    const tc = $('cvTlClose'); if (tc) tc.addEventListener('click', closeTimeline);
    m.addEventListener('click', (e) => { if (e.target.closest('[data-tlclose]')) closeTimeline(); });

    const bindSel = (id, ev, fn) => { const el = $(id); if (el) el.addEventListener(ev, fn); };
    bindSel('cvTlExportBtn', 'click', exportTimeline);
    bindSel('cvTlRatio', 'change', (e) => { tlEnsure().opts.ratio = e.target.value; save(); });
    bindSel('cvTlRes', 'change', (e) => { tlEnsure().opts.resolution = e.target.value === '1080p' ? '1080p' : '720p'; save(); });
    bindSel('cvTlTrans', 'change', (e) => { tlEnsure().opts.transition = e.target.value === 'fade' ? 'fade' : 'cut'; save(); });
    bindSel('cvTlSubStyle', 'change', (e) => { tlEnsure().opts.subtitle_style = e.target.value; save(); });
    bindSel('cvTlLabel', 'change', (e) => { tlEnsure().opts.label = !!e.target.checked; save(); });
    bindSel('cvTlClean', 'change', (e) => { tlEnsure().opts.clean_export = !!e.target.checked; save(); });
    bindSel('cvTlBgmVol', 'input', (e) => {
      const n = Math.max(0, Math.min(100, Number(e.target.value) || 0));
      tlEnsure().opts.bgm_volume = n / 100;
      const vv = $('cvTlBgmVolVal'); if (vv) vv.textContent = n + '%';
      tlSaveSoon();
    });
    bindSel('cvTlBgm', 'change', (e) => { tlApplyBgm(e.target.value); });
    bindSel('cvTlBgmFile', 'change', (e) => { tlUploadBgm(e.target.files && e.target.files[0]); });
    bindSel('cvTlAddClip', 'click', () => openCvLib('clip'));
    bindSel('cvTlUploadClip', 'click', () => { const f = $('cvTlClipFile'); if (f) f.click(); });
    bindSel('cvTlClipFile', 'change', (e) => { tlUploadClip(e.target.files && e.target.files[0]); });
    bindSel('cvTlSubAdd', 'click', tlAddSub);
    bindSel('cvTlSubRegen', 'click', tlRegenSubs);

    const clipsBox = $('cvTlClips');
    if (clipsBox) {
      clipsBox.addEventListener('click', (e) => {
        const card = e.target.closest('[data-clip]'); if (!card) return;
        const t = tlEnsure();
        const i = t.clips.findIndex((x) => x.id === card.dataset.clip);
        if (i < 0) return;
        const c = t.clips[i];
        const mv = e.target.closest('[data-tlmove]');
        if (mv) {
          const dir = Number(mv.dataset.tlmove) || 0;
          const j = i + dir;
          if (j < 0 || j >= t.clips.length) return;
          const tmp = t.clips[i]; t.clips[i] = t.clips[j]; t.clips[j] = tmp;
          renderTlClips(); save();
          toast('已调整镜头顺序：字幕时间轴不变，可点「按旁白重新生成」重排');
          return;
        }
        if (e.target.closest('[data-tlrep]')) {
          openCvLib('replace', { id: c.id }, 'video');
          return;
        }
        if (e.target.closest('[data-tldel]')) {
          t.clips.splice(i, 1); t.inited = true;
          renderTlClips(); save();
          toast('已从时间线移除这段镜头（画布节点仍在）');
        }
      });
      clipsBox.addEventListener('input', (e) => {
        const card = e.target.closest('[data-clip]'); if (!card) return;
        const c = tlEnsure().clips.find((x) => x.id === card.dataset.clip); if (!c) return;
        if (e.target.matches('[data-tlstart], [data-tlend]')) tlLooseTrim(card, c);
        else if (e.target.matches('[data-tlnarr]')) { c.narration = e.target.value; tlSaveSoon(); }
      });
      clipsBox.addEventListener('change', (e) => {
        const card = e.target.closest('[data-clip]'); if (!card) return;
        const c = tlEnsure().clips.find((x) => x.id === card.dataset.clip); if (!c) return;
        if (e.target.matches('[data-tlstart], [data-tlend]')) tlClampTrim(card, c);
        else if (e.target.matches('[data-tlaudio]')) tlApplyAudio(c.id, e.target.value);
        else if (e.target.matches('[data-tlnarr]')) { c.narration = e.target.value; save(); }
      });
      // 视频真实时长回填：素材元数据加载后修正 dur / 终点上限
      clipsBox.addEventListener('loadedmetadata', (e) => {
        const v = e.target;
        if (!v || !v.matches || !v.matches('[data-tlvid]')) return;
        const card = v.closest('[data-clip]'); if (!card) return;
        const c = tlEnsure().clips.find((x) => x.id === card.dataset.clip); if (!c) return;
        const vd = Number(v.duration);
        if (!isFinite(vd) || vd <= 0.1) return;
        if (c.dur > 0 && Math.abs(vd - c.dur) <= 0.25) return;
        const wasFull = !(c.end > 0) || c.end >= (c.dur || vd) - 0.05;
        c.dur = tlRound(vd);
        c.end = wasFull ? c.dur : Math.min(c.end, c.dur);
        c.start = Math.min(c.start, Math.max(0, c.dur - 0.15));
        if (c.end < c.start + 0.15) c.end = Math.min(c.dur, tlRound(c.start + 0.15));
        const endIn = card.querySelector('[data-tlend]');
        if (endIn) { endIn.max = c.dur.toFixed(2); endIn.value = c.end.toFixed(1); }
        tlWriteTrim(card, c); tlUpdateSpan(card, c);
        tlSaveSoon();
      }, true);
      // 悬停静音预览运镜
      clipsBox.addEventListener('mouseover', (e) => {
        const card = e.target.closest && e.target.closest('[data-clip]');
        if (!card || (e.relatedTarget && card.contains(e.relatedTarget))) return;
        const v = card.querySelector('[data-tlvid]');
        if (v) { try { v.play().catch(() => {}); } catch (_) {} }
      });
      clipsBox.addEventListener('mouseout', (e) => {
        const card = e.target.closest && e.target.closest('[data-clip]');
        if (!card || (e.relatedTarget && card.contains(e.relatedTarget))) return;
        const v = card.querySelector('[data-tlvid]');
        if (v) { try { v.pause(); } catch (_) {} }
      });
    }

    const subsBox = $('cvTlSubs');
    if (subsBox) {
      subsBox.addEventListener('input', (e) => {
        const row = e.target.closest('[data-sub]'); if (!row) return;
        const t = tlEnsure();
        const s = t.subs[Number(row.dataset.sub)]; if (!s) return;
        const k = e.target.dataset.sb;
        if (k === 'start' || k === 'end') s[k] = Math.max(0, Number(e.target.value) || 0);
        else if (k === 'text') s.text = e.target.value;
        tlSaveSoon();
      });
      subsBox.addEventListener('change', (e) => {
        const row = e.target.closest('[data-sub]'); if (!row) return;
        const t = tlEnsure();
        const s = t.subs[Number(row.dataset.sub)]; if (!s) return;
        if (e.target.dataset.sb === 'end' && Number(e.target.value) <= Number(s.start)) {
          s.end = tlRound(Number(s.start) + 0.2);
          e.target.value = s.end.toFixed(1);
          toast('字幕结束时间要晚于开始时间，已自动调整');
        }
        save();
      });
      subsBox.addEventListener('click', (e) => {
        const del = e.target.closest('[data-sbdel]'); if (!del) return;
        const row = del.closest('[data-sub]'); if (!row) return;
        const t = tlEnsure();
        t.subs.splice(Number(row.dataset.sub), 1);
        renderTlSubs(); save();
      });
    }

    const ec = $('cvExportClose'); if (ec) ec.addEventListener('click', closeExportModal);
    const em = $('cvExportModal');
    if (em && !em.dataset.bound) {
      em.dataset.bound = '1';
      em.addEventListener('click', (e) => { if (e.target.closest('[data-eclose]')) closeExportModal(); });
    }
    document.addEventListener('keydown', (e) => {
      if (e.key !== 'Escape' || e.defaultPrevented) return;
      const tm = $('cvTimelineModal'), em2 = $('cvExportModal');
      if (em2 && !em2.classList.contains('hidden')) { e.preventDefault(); closeExportModal(); return; }
      if (tm && !tm.classList.contains('hidden')) { e.preventDefault(); closeTimeline(); }
    });
  }

  function closeExportModal() {
    const em = $('cvExportModal'); if (!em) return;
    em.classList.add('hidden');
    const v = $('cvExportVideo'); if (v) { try { v.pause(); } catch (_) {} }
  }

  function renderAll() {
    world.innerHTML = '';
    S.nodes.forEach(renderNode);
    drawEdges();
    applyView();
    $('cvTitle').textContent = S.title;
    syncHint();
    updateRetryBtn();
  }

  // ---------------------------------------------------------------- 初始化
  async function loadConfig() {
    try {
      const res = await fetch('/api/config', { cache: 'no-store', headers: libHeaders() });
      S.cfg = await res.json();
    } catch (_) { S.cfg = null; }
    const mk = (id, opts) => {
      if (document.getElementById(id)) return;
      const dl = document.createElement('datalist');
      dl.id = id;
      dl.innerHTML = (opts || []).map((o) => `<option value="${esc(o)}"></option>`).join('');
      document.body.appendChild(dl);
    };
    const opts = (S.cfg && S.cfg.model_options) || {};
    const pick = (k) => (opts[k] || []).map((x) => (
      typeof x === 'string' ? x : (x.value || x.model || x.label || ''))).filter(Boolean);
    mk('cvImageModels', pick('image'));
    mk('cvVideoModels', pick('video'));
    mk('cvVoices', ((S.cfg && S.cfg.voices) || []).map((v) => v.id));
  }

  async function boot() {
    // 从分享链接进来时保留 sharecode：返回创作台 / 刷新都还能过门禁
    const params = new URLSearchParams(location.search);
    const SC = params.get('sharecode') || '';
    const wantCid = params.get('c') || '';
    if (SC) {
      const back = document.querySelector('.cv-back');
      if (back) back.href = '/?sharecode=' + encodeURIComponent(SC);
    }
    bindToolbar();
    bindLibUI();
    bindCloudUI();
    bindTimelineUI();
    panZoom();
    await loadConfig();
    try { $('cvKey').value = localStorage.getItem(KEY_STORE) || ''; } catch (_) { /* 无痕 */ }
    if ($('cvKey').value) $('cvEngineHint').textContent = '已填密钥 → 走真实模型出图出片';

    // 恢复顺序：链接指定 ?c= → 本机缓存 → 云端最近一张画布 → 模板
    let restored = false;
    let fromCloud = false;
    if (wantCid) { restored = await loadCloudCanvas(wantCid); fromCloud = restored; }
    if (!restored) restored = load();
    if (restored && !fromCloud && S.canvasId) {
      // 本机有缓存时对比云端：别的设备更新过就取云端
      try {
        const res = await cvFetch('/api/canvas/state/' + encodeURIComponent(S.canvasId), { cache: 'no-store', headers: libHeaders() }, 0);
        if (res.ok) {
          const st = await res.json();
          if (Number(st.updated_at || 0) * 1000 > (S.savedAt || 0) + 1500) {
            adoptState(st);
            restored = true; fromCloud = true;
          }
        }
      } catch (_) { /* 离线或旧后端：用本地缓存继续 */ }
    }
    if (!restored) {
      restored = await loadLatestCloud();
      fromCloud = restored;
    }

    if (!restored) {
      renderAll();
      applyTemplate('t2v');
      toast('已放好一个「文生视频」模板，点右上角运行就能出片');
    } else if (!fromCloud) {
      renderAll();
      fitsSoon();
    }
    // 首次启动确保画布目录存在，并把当前状态同步到云端
    ensureCanvas().catch(() => {});
    window.addEventListener('resize', onResize);
    // 离开页面保存
    window.addEventListener('beforeunload', () => save(true));
    $('cvTitle').addEventListener('blur', () => {
      S.title = ($('cvTitle').textContent || '未命名画布').trim().slice(0, 30) || '未命名画布';
      save();
    });
    $('cvTitle').setAttribute('contenteditable', 'plaintext-only');
    $('cvTitle').spellcheck = false;
  }

  document.addEventListener('DOMContentLoaded', boot);
})();
