/* 智绘工坊 · 云端账号与隐私隔离层
 *
 * 职责：
 * 1. 用 publicConfig 初始化唯一的 WorkBuddy Cloud 客户端（endpoint / oauthRelayBaseUrl / publishableKey）
 * 2. 手机号验证码 + 微信扫码登录；回调分发、会话恢复、退出
 * 3. 未登录拦截：访问受保护的创作数据与云端文件前必须通过 auth gate
 * 4. 创作记录写云端 Database（RLS 按 owner_id 隔离），素材写 Storage 的 users/<uid>/
 *
 * 本文件不碰后端生成链路，只负责「账号」与「记录归属」。
 * 发布域名即 publicConfig.endpoint；用它做 OAuth 回调与 SDK 初始化，绝不硬编码别的域名。
 */
(function (global) {
  'use strict';

  // publicConfig 来自云端服务开通回执，前端只持有这三项公开配置（publishableKey 本身无权限）。
  var PUB = {
    endpoint: 'https://aigc-video-studio-43465.app.workbuddy.host',
    oauthRelayBaseUrl: 'https://www.workbuddy.cn/v2/as/genie-baas/oauth',
    publishableKey: 'wbpk_TXJgSwWmCivwjMRDCed7aM_usQuWAqoiDVBfW1WLz4BKyJEJXZbl5FY'
  };

  // 本机直连假厂商的开发环境不需要云端账号：跳过门禁，也不写云端记录。
  // 线上域名一律走真实登录，这里只按 hostname 判断，不提供可被用户传参绕过的开关。
  var LOCAL = /^(localhost|127\.0\.0\.1|\[::1\])$/.test(location.hostname);
  var cloud = null;
  var session = null;
  var onAuthChange = null;
  var pendingPhone = null; // { phone, verificationId, isExistingUser }
  var loginBusy = false;
  var backendReady = false;

  function inviteCode() {
    var inp = el('authInvite');
    var raw = (inp && inp.value ? inp.value : '') || '';
    try { raw = raw || sessionStorage.getItem('aigc.invite') || ''; } catch (_) {}
    return String(raw || '').trim();
  }
  function rememberInvite(v) {
    try { sessionStorage.setItem('aigc.invite', String(v || '').trim()); } catch (_) {}
  }
  function showRetry(show) {
    var b = el('authInviteRetry');
    if (b) b.classList.toggle('hidden', !show);
  }

  function sdk() {
    if (!cloud) {
      if (!global.WorkBuddyCloud || typeof global.WorkBuddyCloud.createWorkBuddyCloud !== 'function') {
        throw new Error('云端 SDK 未加载，请检查网络后刷新页面');
      }
      cloud = global.WorkBuddyCloud.createWorkBuddyCloud({
        endpoint: PUB.endpoint,
        oauthRelayBaseUrl: PUB.oauthRelayBaseUrl,
        publishableKey: PUB.publishableKey
      });
    }
    return cloud;
  }

  function el(id) { return document.getElementById(id); }
  function setText(id, text) { var n = el(id); if (n) n.textContent = text; }

  function showLoginError(msg) { setText('authErr', msg || ''); }
  function clearLoginError() { showLoginError(''); }

  function whoName(u) {
    if (!u) return '创作者';
    return u.name || u.user_metadata && (u.user_metadata.name || u.user_metadata.nickname) ||
      (u.phone ? String(u.phone).replace(/(\d{3})\d{4}(\d{4})/, '$1****$2') : '') || '创作者';
  }

  // ---------------------------------------------------------------- 会话与门禁
  function localSession() { return { user: { id: 'local', name: '本机创作' }, access_token: 'local' }; }

  async function currentSession() {
    if (LOCAL) return localSession();
    var c = sdk();
    var r = await c.auth.getSession();
    return (!r.error && r.data) ? r.data : null;
  }

  async function requireSession() {
    var s = await currentSession();
    if (!s) {
      var e = new Error('请先登录');
      e.kind = 'unauthenticated';
      throw e;
    }
    return s;
  }

  function notify() {
    if (typeof onAuthChange === 'function') onAuthChange(session);
  }

  function showApp() {
    var gate = el('authGate');
    if (gate) gate.classList.add('hidden');
    document.body.classList.remove('auth-locked');
    notify();
  }

  function showGate() {
    var gate = el('authGate');
    if (gate) gate.classList.remove('hidden');
    document.body.classList.add('auth-locked');
  }

  // 用云端 access_token 换后端 HttpOnly 会话 Cookie；邀请码由后端校验
  async function exchangeBackendSession(s) {
    var token = '';
    try { token = await sdk().auth.getAccessToken(); } catch (_) {}
    if (!token && s && s.accessToken) token = s.accessToken;
    if (!token) throw new Error('登录凭证缺失，请重新登录');
    var res;
    try {
      res = await fetch('/api/auth/login', {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ access_token: token, invite_code: inviteCode() }),
      });
    } catch (_) {
      throw new Error('无法连接服务，请稍后重试');
    }
    var j = {};
    try { j = await res.json(); } catch (_) { j = {}; }
    if (!res.ok) {
      var err = new Error((j && (j.detail || j.message)) || ('登录校验失败（' + res.status + '）'));
      err.kind = res.status === 403 ? 'invite' : 'backend';
      throw err;
    }
    backendReady = true;
    showRetry(false);
    return j;
  }

  async function enterApp(s) {
    try {
      await exchangeBackendSession(s);
    } catch (e) {
      if (e && e.kind === 'invite') showRetry(true);
      throw e;
    }
    session = s;
    showApp();
  }

  // 后端会话 Cookie 过期时用当前云端会话重新换一次 Cookie
  async function resyncBackend() {
    if (LOCAL) return true;
    try {
      var s = await currentSession();
      if (!s) return false;
      await exchangeBackendSession(s);
      session = s;
      return true;
    } catch (_) {
      return false;
    }
  }

  // 云端 OAuth 已完成但后端校验（如邀请码）未通过时，补齐后重试
  async function retryBackend() {
    if (loginBusy) return;
    loginBusy = true;
    clearLoginError();
    try {
      var s = await currentSession();
      if (!s) throw new Error('请先完成登录');
      await enterApp(s);
    } catch (e) {
      showLoginError(friendly(e));
    } finally {
      loginBusy = false;
    }
  }

  // ---------------------------------------------------------------- 登录回调分发
  // 回调统一回到站点根路径（带业务参数 sharecode），在路由门禁之前处理。
  async function handleCallbackIfAny() {
    var url = new URL(location.href);
    var hasCode = url.searchParams.has('code');
    var hasError = url.searchParams.has('error');
    if (!hasCode && !hasError) return false;

    var provider = url.searchParams.get('provider');
    var c = sdk();
    var handler = null;
    if (provider === 'workbuddy' && typeof c.auth.handleWorkBuddyCallback === 'function') {
      handler = c.auth.handleWorkBuddyCallback;
    } else if (provider === 'wechat' && typeof c.auth.handleWechatWebCallback === 'function') {
      handler = c.auth.handleWechatWebCallback;
    } else if (!provider && typeof c.auth.handleWechatWebCallback === 'function') {
      // 微信回调在某些网关下不带 provider，按微信处理；错误回调也走这里给出提示。
      handler = c.auth.handleWechatWebCallback;
    } else {
      showLoginError('登录回调缺少有效方式，请重新登录');
      return true;
    }

    var r = await handler.call(c.auth);
    if (r && r.error) {
      showLoginError((r.error && r.error.message) || '登录未完成，请重试');
      return true;
    }
    if (r && r.data) {
      // 只清理回调参数，保留 sharecode 等业务参数。
      ['code', 'state', 'provider'].forEach(function (k) { url.searchParams.delete(k); });
      history.replaceState(null, '', url.pathname + url.search + url.hash);
      session = r.data;
      return true;
    }
    return true;
  }

  // ---------------------------------------------------------------- 登录动作
  async function sendPhoneCode() {
    if (loginBusy) return;
    var phone = (el('authPhone').value || '').trim();
    if (!/^1\d{10}$/.test(phone)) { showLoginError('请输入正确的 11 位手机号'); return; }
    clearLoginError();
    loginBusy = true;
    setText('authCodeBtn', '发送中…');
    el('authCodeBtn').disabled = true;
    try {
      var r = await sdk().auth.sendOtp({ phone: phone });
      if (r.error) throw new Error(r.error.message || '验证码发送失败');
      pendingPhone = { phone: phone, verificationId: r.data.verificationId, isExistingUser: r.data.isExistingUser };
      setText('authHint', '验证码已发送到 ' + phone.replace(/(\d{3})\d{4}(\d{4})/, '$1****$2'));
      el('authCode').disabled = false;
      el('authSubmit').disabled = false;
      el('authCode').focus();
      startCountdown();
    } catch (e) {
      showLoginError(friendly(e));
    } finally {
      loginBusy = false;
      var b = el('authCodeBtn');
      if (b) { b.disabled = false; setText('authCodeBtn', '获取验证码'); }
    }
  }

  function startCountdown() {
    var b = el('authCodeBtn');
    var n = 60;
    setText('authCodeBtn', n + 's 后重发');
    b.disabled = true;
    var t = setInterval(function () {
      n -= 1;
      if (n <= 0) { clearInterval(t); b.disabled = false; setText('authCodeBtn', '重新获取'); return; }
      setText('authCodeBtn', n + 's 后重发');
    }, 1000);
  }

  async function submitPhoneCode() {
    if (loginBusy) return;
    var code = (el('authCode').value || '').trim();
    if (!code) { showLoginError('请输入验证码'); return; }
    if (!pendingPhone) { showLoginError('请先获取验证码'); return; }
    clearLoginError();
    loginBusy = true;
    setText('authSubmit', '登录中…');
    el('authSubmit').disabled = true;
    try {
      var r = await sdk().auth.verifyOtp({
        phone: pendingPhone.phone,
        verificationId: pendingPhone.verificationId,
        isExistingUser: pendingPhone.isExistingUser,
        token: code
      });
      if (r.error) throw new Error(r.error.message || '验证码错误');
      var s = r.data || (await currentSession());
      if (!s) throw new Error('登录未完成，请重试');
      pendingPhone = null;
      await enterApp(s);
    } catch (e) {
      showLoginError(friendly(e));
    } finally {
      loginBusy = false;
      var b = el('authSubmit');
      if (b) { b.disabled = false; setText('authSubmit', '登录 / 注册'); }
    }
  }

  async function signInWithWechat() {
    if (loginBusy) return;
    clearLoginError();
    loginBusy = true;
    try {
      // 回跳到站点根路径，保留 sharecode 等业务参数；不转发回调参数。
      var back = new URL(location.href);
      back.pathname = '/';
      ['code', 'state', 'provider'].forEach(function (k) { back.searchParams.delete(k); });
      var r = await sdk().auth.signInWithOAuth({ provider: 'wechat', redirectTo: back.toString() });
      if (r.error) throw new Error(r.error.message || '微信登录暂不可用');
      if (!r.data || !r.data.url) throw new Error('微信登录地址获取失败');
      location.assign(r.data.url); // 必须同 tab，PKCE 证明放在当前 tab 的 sessionStorage
    } catch (e) {
      showLoginError(friendly(e));
      loginBusy = false;
    }
  }

  async function signOut() {
    try { await sdk().auth.signOut(); } catch (_) {}
    try { await fetch('/api/auth/logout', { method: 'POST', credentials: 'same-origin' }); } catch (_) {}
    session = null;
    pendingPhone = null;
    backendReady = false;
    showRetry(false);
    showGate();
    if (typeof global.onCloudSignOut === 'function') global.onCloudSignOut();
  }

  function friendly(e) {
    var m = String((e && e.message) || e || '');
    if (/network|fetch|timeout|Failed to fetch/i.test(m)) return '网络连接失败，请检查后重试';
    return m || '操作失败，请重试';
  }

  // ---------------------------------------------------------------- 云端数据 CRUD
  async function uid() {
    var s = await requireSession();
    return s.user && s.user.id;
  }

  async function unwrap(p) {
    var r = await p;
    if (r && r.error) {
      var e = new Error(r.error.message || '云端操作失败');
      if (r.error.kind) e.kind = r.error.kind;
      throw e;
    }
    return r ? r.data : null;
  }

  // 保存一个项目（topic/brief/设置/方案）。owner_id 与 owner_name 由服务端与这里填充。
  async function saveProject(data) {
    var s = await requireSession();
    var row = {
      topic: data.topic || '',
      brief: data.brief || '',
      settings: data.settings || null,
      plan: data.plan || null,
      owner_name: whoName(s.user)
    };
    if (data.id) {
      row.updated_at = new Date().toISOString();
      var rows = await unwrap(sdk().database.from('projects').update(row).eq('id', data.id).select());
      return rows && rows[0] || null;
    }
    var created = await unwrap(sdk().database.from('projects').insert(row).select());
    return created && created[0] || null;
  }

  async function listProjects(limit) {
    await requireSession();
    var q = sdk().database.from('projects').select('*').order('created_at', { ascending: false }).limit(limit || 50);
    return (await unwrap(q)) || [];
  }

  async function getProject(id) {
    await requireSession();
    var r = await unwrap(sdk().database.from('projects').select('*').eq('id', id).maybeSingle());
    return r || null;
  }

  // 保存一条记录（抽卡/分镜/图文/视频）。kind: image|card|audio|video|final|scene
  async function saveRecord(data) {
    var s = await requireSession();
    var row = {
      project_id: data.project_id || null,
      kind: data.kind || 'scene',
      scene_idx: (data.scene_idx == null ? null : Number(data.scene_idx)),
      label: data.label || '',
      payload: data.payload || null,
      storage_path: data.storage_path || null,
      owner_name: whoName(s.user)
    };
    var created = await unwrap(sdk().database.from('records').insert(row).select());
    return created && created[0] || null;
  }

  async function listRecords(projectId) {
    await requireSession();
    var q = sdk().database.from('records').select('*').order('created_at', { ascending: true });
    if (projectId) q = q.eq('project_id', projectId);
    return (await unwrap(q)) || [];
  }

  async function deleteProject(id) {
    await requireSession();
    // RLS 保证只能删自己的；先删记录再删项目
    await unwrap(sdk().database.from('records').delete().eq('project_id', id).select());
    await unwrap(sdk().database.from('projects').delete().eq('id', id).select());
  }

  // ---------------------------------------------------------------- Storage（按 uid 隔离）
  // SDK 的 storage 顶层只有 from(bucket)；bucket 固定为 runtime，必须先取到 bucket 再用路径/上传方法。
  function bucket() { return sdk().storage.from('runtime'); }

  function extOf(contentType, fallback) {
    if (/mp4/.test(contentType)) return 'mp4';
    if (/png/.test(contentType)) return 'png';
    if (/jpeg/.test(contentType)) return 'jpg';
    if (/webp/.test(contentType)) return 'webp';
    if (/mpeg|audio|wav|ogg/.test(contentType)) return 'mp3';
    if (/vtt|srt|text/.test(contentType)) return 'srt';
    return fallback || 'bin';
  }

  // 上传文件到 users/<uid>/projects/<pid>/<prefix>-<rand>.<ext>，返回 storage path
  async function uploadBlob(blob, projectId, prefix, contentType) {
    var u = await uid();
    var name = prefix + '-' + Date.now() + '-' + Math.random().toString(16).slice(2, 6) + '.' + extOf(contentType);
    var b = bucket();
    var path = b.userPath(u, 'projects/' + (projectId || 'draft') + '/' + name);
    var r = await unwrap(b.upload(path, blob, { contentType: contentType || blob.type || 'application/octet-stream', upsert: false }));
    return r && (r.path || path) || path;
  }

  async function uploadUrl(url, projectId, prefix, contentType) {
    var res = await fetch(url, { cache: 'no-store' });
    if (!res.ok) throw new Error('素材读取失败（' + res.status + '）');
    var blob = await res.blob();
    return uploadBlob(blob, projectId, prefix, contentType || blob.type);
  }

  async function signedUrl(path, ttl) {
    await requireSession();
    var r = await unwrap(bucket().createSignedUrl(path, ttl || 3600));
    return r && (r.signedUrl || r.url || r.signedURL) || '';
  }

  async function signedUrls(paths, ttl) {
    await requireSession();
    if (!paths || !paths.length) return [];
    // createSignedUrls 的 data 本身就是 [{signedUrl, path}, ...]，没有 signedUrls 外壳
    var rows = await unwrap(bucket().createSignedUrls(paths, ttl || 3600));
    return (rows || []).map(function (x) { return x && (x.signedUrl || x.signedURL || x.url) || ''; });
  }

  // ---------------------------------------------------------------- 对外接口
  var api = {
    init: function (opts) {
      if (opts && opts.onAuthChange) onAuthChange = opts.onAuthChange;
      var inv = el('authInvite');
      if (inv) {
        try { inv.value = sessionStorage.getItem('aigc.invite') || ''; } catch (_) {}
        inv.addEventListener('input', function () { rememberInvite(inv.value); });
      }
      if (LOCAL) { session = localSession(); showApp(); return; }
      sdk(); // 提前初始化，确保回调处理时 SDK 已就绪
    },
    whenReady: function () {
      // 本机开发直接放行；线上处理回调 → 恢复会话 → 换后端 Cookie → 失败保持登录页
      return (async function () {
        if (LOCAL) { session = localSession(); showApp(); return session; }
        try {
          var handled = await handleCallbackIfAny();
          var s = await currentSession();
          if (s) {
            try {
              await enterApp(s);
              return s;
            } catch (e) {
              session = null;
              showGate();
              showLoginError(friendly(e));
              return null;
            }
          }
          if (!handled) showGate();
          return null;
        } catch (e) {
          showGate();
          showLoginError(friendly(e));
          return null;
        }
      })();
    },
    session: function () { return session; },
    user: function () { return session && session.user; },
    // 本机没有云端账号，返回 false 让生成流程跳过留痕（线上不受影响）
    isSignedIn: function () { return !LOCAL && !!session && backendReady; },
    retryBackend: retryBackend,
    resyncBackend: resyncBackend,
    ensureBackend: enterApp,
    requireSession: requireSession,
    signInWithWechat: signInWithWechat,
    sendPhoneCode: sendPhoneCode,
    submitPhoneCode: submitPhoneCode,
    signOut: signOut,
    saveProject: saveProject,
    listProjects: listProjects,
    getProject: getProject,
    deleteProject: deleteProject,
    saveRecord: saveRecord,
    listRecords: listRecords,
    uploadBlob: uploadBlob,
    uploadUrl: uploadUrl,
    signedUrl: signedUrl,
    signedUrls: signedUrls
  };

  global.Cloud = api;
  if (typeof global.onCloudReady === 'function') global.onCloudReady();

})(window);
