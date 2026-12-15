/* 只读分享页：按 token 拉取画布快照 / 成片 / 模板，仅展示不可编辑 */
(function () {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const KIND = { text: '文本', image: '图像', video: '视频', audio: '配音', out: '输出' };

  function fmtTime(ts) {
    try { return new Date(Number(ts) * 1000).toLocaleString('zh-CN', { hour12: false }); }
    catch (_) { return ''; }
  }

  function mediaHtml(o) {
    if (!o || !o.url) return '<div class="empty">暂无内容</div>';
    if (o.kind === 'image') return `<img src="${esc(o.url)}" alt="画面" loading="lazy" />`;
    if (o.kind === 'video') return `<video src="${esc(o.url)}" controls playsinline preload="metadata"></video>`;
    if (o.kind === 'audio') return `<audio src="${esc(o.url)}" controls preload="metadata"></audio>`;
    if (o.kind === 'text') return `<div class="txt">${esc(o.text || '')}</div>`;
    return '<div class="empty">暂无内容</div>';
  }

  function renderCanvas(data) {
    const st = data.state || {};
    const nodes = Array.isArray(st.nodes) ? st.nodes : [];
    const withOut = nodes.filter((n) => n && n.type !== 'text' && n.out && n.out.url);
    const title = st.title || data.title || '未命名画布';
    $('shareTitle').textContent = title;
    $('shareMeta').textContent = `${nodes.length} 个节点${withOut.length ? ' · ' + withOut.length + ' 个产出' : ''}`;
    if (!withOut.length) {
      $('shareBody').className = 'empty';
      $('shareBody').innerHTML = '这张画布还没有可预览的产出（画面 / 视频 / 配音）。';
      return;
    }
    $('shareBody').className = '';
    $('shareBody').innerHTML = '<div class="grid" id="shareNodes">' + withOut.map((n) => {
      const label = KIND[n.type] || n.type || '节点';
      const note = n.note ? ' · ' + esc(n.note) : '';
      return `<div class="card" data-node-type="${esc(n.type)}">
        <div class="media">${mediaHtml(n.out)}</div>
        <div class="cap">${esc(label)}${note}</div>
      </div>`;
    }).join('') + '</div>';
  }

  function renderFinal(data) {
    $('shareTitle').textContent = data.title || '创作成片';
    $('shareMeta').textContent = (data.duration ? data.duration + ' 秒 · ' : '') + fmtTime(data.created_at);
    if (!data.url) {
      $('shareBody').className = 'empty';
      $('shareBody').innerHTML = '成片文件不存在或已清理。';
      return;
    }
    $('shareBody').className = '';
    $('shareBody').innerHTML = `<div class="hero">
      <video id="shareVideo" src="${esc(data.url)}" controls playsinline preload="metadata"></video>
      <div class="dl">
        <a class="btn primary" id="shareDownload" href="${esc(data.url)}" download="${esc(data.title || '成片')}.mp4">下载成片</a>
      </div>
    </div>`;
  }

  function renderTemplate(data) {
    const t = data.template || {};
    const nodes = Array.isArray(t.nodes) ? t.nodes : [];
    const edges = Array.isArray(t.edges) ? t.edges : [];
    $('shareTitle').textContent = t.name || data.title || '我的模板';
    $('shareMeta').textContent = `${nodes.length} 个节点 · ${edges.length} 条连线`;
    $('shareBody').className = '';
    const flow = nodes.map((n) => `<span data-tpl-node="${esc(n.type || '')}">${esc(KIND[n.type] || n.type || '节点')}</span>`).join('');
    const rows = nodes.map((n, i) => {
      const d = (n && n.data) || {};
      const txt = d.text || d.prompt || '';
      return `<div class="card"><div class="txt"><b>${i + 1}. ${esc(KIND[n.type] || n.type || '节点')}</b>${txt ? '\n' + esc(String(txt).slice(0, 200)) : ''}</div></div>`;
    }).join('');
    $('shareBody').innerHTML = `<div class="tpl-flow" id="shareTplFlow">${flow}</div><div class="grid" id="shareTplNodes">${rows}</div>`;
  }

  async function boot() {
    const t = new URLSearchParams(location.search).get('t') || '';
    if (!t) {
      $('shareError').style.display = 'block';
      $('shareError').textContent = '缺少分享 token：链接可能不完整。';
      $('shareBody').style.display = 'none';
      $('shareTitle').textContent = '分享链接无效';
      return;
    }
    try {
      const res = await fetch('/api/share/' + encodeURIComponent(t), { cache: 'no-store' });
      let data = {};
      try { data = await res.json(); } catch (_) { data = {}; }
      if (!res.ok) throw new Error(data.detail || ('读取分享失败（' + res.status + '）'));
      if (data.kind === 'canvas') renderCanvas(data);
      else if (data.kind === 'final') renderFinal(data);
      else if (data.kind === 'template') renderTemplate(data);
      else throw new Error('未知的分享类型');
      document.title = (data.title || '只读分享') + ' · 智绘工坊';
    } catch (e) {
      $('shareError').style.display = 'block';
      $('shareError').textContent = (e && e.message) || '分享内容读取失败';
      $('shareBody').style.display = 'none';
      $('shareTitle').textContent = '分享不可用';
    }
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
})();
