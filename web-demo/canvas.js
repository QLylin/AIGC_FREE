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
    undoStack: [], redoStack: [],
    cfg: null,
    seq: 1,
    savedAt: 0,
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
                                  edges: p.edges, seq: p.seq, view: p.view });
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

  async function exportCanvas() {
    const btn = $('cvExportBtn');
    if (S.running) { toast('工作流正在运行，等跑完再导出'); return; }
    const oldText = btn ? btn.textContent : '';
    try {
      if (btn) { btn.disabled = true; btn.textContent = '导出中…'; }
      const cid = await ensureCanvas();
      await pushCloud();
      const d = await api('/api/canvas/compose', { canvas_id: cid });
      const m = $('cvExportModal');
      $('cvExportVideo').src = d.url;
      $('cvExportDl').href = d.url;
      $('cvExportDl').setAttribute('download', (S.title || 'canvas') + '.mp4');
      $('cvExportMeta').textContent = '已拼接 ' + d.count + ' 段镜头 · 约 ' + Number(d.duration || 0).toFixed(1) + ' 秒 · 按从左到右顺序';
      m.classList.remove('hidden');
      toast('成片已导出：' + d.count + ' 段镜头已拼接');
    } catch (e) {
      toast('导出成片失败：' + (e.message || '未知错误'), true);
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = oldText || '导出成片'; }
    }
  }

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
    const eb = $('cvExportBtn'); if (eb) eb.addEventListener('click', exportCanvas);
    const ec = $('cvExportClose');
    if (ec) ec.addEventListener('click', () => { $('cvExportModal').classList.add('hidden'); $('cvExportVideo').pause(); });
    const em = $('cvExportModal');
    if (em) em.addEventListener('click', (e) => {
      if (e.target.closest('[data-eclose]')) { em.classList.add('hidden'); $('cvExportVideo').pause(); }
    });
  }

  function snapshot() {
    S.undoStack.push(JSON.stringify({ nodes: S.nodes, edges: S.edges }));
    if (S.undoStack.length > 50) S.undoStack.shift();
    S.redoStack.length = 0;
  }
  function undo() {
    if (!S.undoStack.length) return toast('没有可撤销的操作');
    S.redoStack.push(JSON.stringify({ nodes: S.nodes, edges: S.edges }));
    const d = JSON.parse(S.undoStack.pop());
    S.nodes = d.nodes; S.edges = d.edges; S.sel = null; S.selEdge = null;
    renderAll(); save();
  }
  function redo() {
    if (!S.redoStack.length) return toast('没有可重做的操作');
    S.undoStack.push(JSON.stringify({ nodes: S.nodes, edges: S.edges }));
    const d = JSON.parse(S.redoStack.pop());
    S.nodes = d.nodes; S.edges = d.edges; S.sel = null; S.selEdge = null;
    renderAll(); save();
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

  function addNode(type, x, y, data) {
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
    S.nodes.push(n);
    snapshot();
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
      const pick = vid || img;
      n.out = pick ? pick.out : null;
      n.status = pick ? 'ok' : 'idle';
      n.note = pick ? (pick.out.kind === 'video' ? '成片就绪' : '画面就绪') : '';
      paintNode(n);
      if (!pick) throw new Error('输出节点还没有接上画面或视频');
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

  async function runAll() {
    if (S.running) return;
    if (!S.nodes.length) return toast('先加几个节点吧');
    S.running = true; setRunState(true);
    const list = order();
    let failed = 0;
    try {
      await ensureCanvas();
      for (const n of list) {
        if (n.type === 'text') { await execNode(n); continue; }
        if (n.type === 'out') {
          try { await execNode(n); } catch (_) { failed += 1; }
          continue;
        }
        try {
          await execNode(n);
        } catch (e) {
          failed += 1;
          n.status = 'err'; n.note = e.message || '失败';
          paintNode(n);
          toast('「' + TYPES[n.type].title + '」失败：' + (e.message || ''), true);
        }
      }
      if (!failed) toast('工作流跑完了');
    } finally {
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
    $('cvClear').addEventListener('click', () => {
      if (!S.nodes.length) return;
      snapshot();
      S.nodes = []; S.edges = []; S.sel = null; S.selEdge = null;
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
    document.addEventListener('keydown', (ev) => {
      const tag = (ev.target.tagName || '').toLowerCase();
      const typing = tag === 'input' || tag === 'textarea' || tag === 'select';
      if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === 'z') {
        ev.preventDefault(); ev.shiftKey ? redo() : undo(); return;
      }
      if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === 'y') { ev.preventDefault(); redo(); return; }
      if (typing) return;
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

  function applyTemplate(kind) {
    snapshot();
    if (kind === 't2v') {
      const text = addNode('text', 90, 210, { text: '雨夜霓虹街道，一只赛博朋克猫缓缓走过，湿润路面映着灯光' });
      const img = addNode('image', 430, 180, { ratio: '16:9' });
      const vid = addNode('video', 770, 180, { duration: 5, camera: 'push', resolution: '720p' });
      const out = addNode('out', 1110, 210, {});
      S.edges.push({ id: uid('e'), from: text.id, to: img.id });
      S.edges.push({ id: uid('e'), from: img.id, to: vid.id });
      S.edges.push({ id: uid('e'), from: text.id, to: vid.id });
      S.edges.push({ id: uid('e'), from: vid.id, to: out.id });
    } else {
      const text = addNode('text', 70, 200, { text: '晨光下的手冲咖啡，蒸汽缓缓上升，琥珀色暖调' });
      const a = addNode('image', 400, 130, { prompt: 'a pour-over coffee on a wooden table, golden morning light, cinematic still' });
      const b = addNode('image', 400, 480, { prompt: 'the empty cup at dusk, warm amber glow, quiet ending frame' });
      const vid = addNode('video', 740, 210, { duration: 5, camera: 'pull', resolution: '720p' });
      const out = addNode('out', 1080, 240, {});
      S.edges.push({ id: uid('e'), from: text.id, to: a.id });
      S.edges.push({ id: uid('e'), from: a.id, to: vid.id });
      S.edges.push({ id: uid('e'), from: b.id, to: vid.id });
      S.edges.push({ id: uid('e'), from: vid.id, to: out.id });
    }
    S.nodes.forEach(renderNode);
    drawEdges(); fitsSoon(); save();
  }

  function fitsSoon() { setTimeout(fitView, 30); }

  // ---------------------------------------------------------------- 资产库
  const CVLIB = { items: [], q: '', mode: 'add', target: '' };

  async function openCvLib(mode, node) {
    CVLIB.mode = (mode === 'ref' && node) ? 'ref' : 'add';
    CVLIB.target = node ? node.id : '';
    $('cvLib').classList.remove('hidden');
    const sum = $('cvLibSum');
    if (sum && CVLIB.mode === 'ref') {
      sum.textContent = '选择一张图作为这个图像节点的参考图：点卡片上的「选为参考图」，下次运行会参考它的角色与风格';
    }
    await loadCvLib();
  }
  function closeCvLib() {
    $('cvLib').classList.add('hidden');
    CVLIB.mode = 'add'; CVLIB.target = '';
  }

  function renderCvLib() {
    const grid = $('cvLibGrid');
    const sum = $('cvLibSum');
    if (CVLIB.mode !== 'ref' && sum) sum.textContent = CVLIB.items.length
      ? ('共 ' + CVLIB.items.length + ' 张 · 点「加入画布」生成已就绪的图像节点，可接到视频节点当首帧')
      : '生成过的图会存在这里';
    if (!CVLIB.items.length) {
      grid.innerHTML = '<div class="cv-lib-empty">' + (CVLIB.q
        ? '没有匹配「' + esc(CVLIB.q) + '」的图'
        : '资产库还是空的：在画布或创作台生成一张图，就会自动存进来') + '</div>';
      return;
    }
    grid.innerHTML = CVLIB.items.map((a) => {
      const tags = [a.category_name || '图片'];
      if (a.engine === 'free') tags.push('免费引擎'); else if (a.model) tags.push(a.model);
      return '<article class="cv-lib-card" data-id="' + esc(a.id) + '">' +
        '<div class="cv-lib-thumb"><img src="' + esc(a.url) + '" alt="" loading="lazy" />' +
          (a.favorite ? '<span class="cv-lib-star" title="已收藏">★</span>' : '') + '</div>' +
        '<p class="cv-lib-prompt" title="' + esc(a.prompt || '') + '">' + esc(a.prompt || a.label || '无提示词') + '</p>' +
        '<div class="cv-lib-tags">' + tags.map((t) => '<span>' + esc(t) + '</span>').join('') + '</div>' +
        '<button class="cv-lib-add" data-ladd="' + esc(a.id) + '">' +
          (CVLIB.mode === 'ref' ? '选为参考图' : '＋ 加入画布') + '</button>' +
        '</article>';
    }).join('');
  }

  async function loadCvLib() {
    const grid = $('cvLibGrid');
    if (!grid) return;
    grid.innerHTML = '<div class="cv-lib-empty">加载中…</div>';
    try {
      const qs = new URLSearchParams({ q: CVLIB.q || '', media: 'image', limit: '120' });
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
      if (e.target.closest('[data-lclose]')) closeCvLib();
      if (e.target.closest('[data-lretry]')) { loadCvLib(); return; }
      const b = e.target.closest('[data-ladd]');
      if (b && !b.disabled) {
        if (CVLIB.mode === 'ref') setNodeRefFromLib(CVLIB.target, b.dataset.ladd);
        else addAssetToCanvas(b.dataset.ladd);
      }
    });
    let libT = null;
    $('cvLibSearch').addEventListener('input', (e) => {
      clearTimeout(libT);
      libT = setTimeout(() => { CVLIB.q = e.target.value.trim(); loadCvLib(); }, 260);
    });
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && !$('cvLib').classList.contains('hidden')) closeCvLib();
    });
  }

  function renderAll() {
    world.innerHTML = '';
    S.nodes.forEach(renderNode);
    drawEdges();
    applyView();
    $('cvTitle').textContent = S.title;
    syncHint();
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
