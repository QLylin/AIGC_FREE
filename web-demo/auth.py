"""会话鉴权、云端登录校验与邀请制准入（内测上线加固）。

- 线上（默认 cloud 模式）：前端把 WorkBuddy Cloud 的 access_token 交给
  POST /api/auth/login，后端向云端 `/.cloud/auth/v1/user/me` 校验后签发
  HttpOnly 签名会话 Cookie；所有业务接口以 Cookie 里的 uid 作为 owner，
  忽略前端自报的 X-Owner-Id。
- 测试/本机（AIGC_AUTH_MODE=dev）：保留 X-Owner-Id 方式，方便离线回归。
- 邀请码：配置 AIGC_INVITE_CODES 后，登录必须携带匹配的邀请码。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time

import httpx

logger = logging.getLogger("server.auth")

COOKIE_NAME = "aigc_sid"
SESSION_TTL = max(300, int(os.environ.get("AIGC_SESSION_TTL", str(7 * 24 * 3600))))
CLOUD_ENDPOINT = (os.environ.get(
    "AIGC_CLOUD_ENDPOINT", "https://aigc-video-studio-43465.app.workbuddy.host") or "").rstrip("/")
CLOUD_PUBLISHABLE_KEY = os.environ.get(
    "AIGC_CLOUD_PUBLISHABLE_KEY",
    "wbpk_TXJgSwWmCivwjMRDCed7aM_usQuWAqoiDVBfW1WLz4BKyJEJXZbl5FY")
CLOUD_USERINFO_PATH = os.environ.get("AIGC_CLOUD_USERINFO_PATH", "/.cloud/auth/v1/user/me")
COOKIE_SECURE = (os.environ.get("AIGC_COOKIE_SECURE", "1").strip() != "0")
VERIFY_TTL = 300

_SESSION_SECRET = (os.environ.get("AIGC_SESSION_SECRET") or "").strip() or secrets.token_hex(32)
_SECRET_FROM_ENV = bool((os.environ.get("AIGC_SESSION_SECRET") or "").strip())
_verify_cache: dict[str, tuple[float, dict]] = {}


class AuthError(Exception):
    def __init__(self, message: str, status: int = 401):
        super().__init__(message)
        self.message = message
        self.status = int(status or 401)


def mode() -> str:
    """cloud（默认，线上安全）或 dev（仅显式环境变量开启的本地/测试模式）。"""
    return "dev" if (os.environ.get("AIGC_AUTH_MODE") or "").strip().lower() == "dev" else "cloud"


def session_secret_source() -> str:
    return "env" if _SECRET_FROM_ENV else "ephemeral"


def invite_codes() -> set[str]:
    raw = os.environ.get("AIGC_INVITE_CODES", "")
    return {c.strip().upper() for c in re.split(r"[,;\s]+", raw) if c.strip()}


def invite_required() -> bool:
    return bool(invite_codes())


def check_invite(code: str) -> bool:
    codes = invite_codes()
    if not codes:
        return True
    raw = (code or "").strip().upper()
    if not raw or len(raw) > 64:
        return False
    return any(hmac.compare_digest(raw, c) for c in codes)


def validate_login_token_shape(token: str) -> str:
    token = (token or "").strip()
    if not token or len(token) > 4096 or any(ch in token for ch in "\r\n\t "):
        raise AuthError("登录凭证无效，请重新登录", 401)
    return token


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(s: str) -> bytes:
    pad = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s + pad)


def issue_session(uid: str, name: str = "") -> str:
    exp = int(time.time()) + SESSION_TTL
    payload = _b64e(json.dumps({"u": uid, "n": name[:40], "e": exp},
                               ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    sig = hmac.new(_SESSION_SECRET.encode("utf-8"), payload.encode("ascii"),
                   hashlib.sha256).hexdigest()[:40]
    return payload + "." + sig


def read_session(cookie: str | None) -> dict | None:
    """校验签名与过期时间，返回 {id, name, exp}；非法/过期返回 None。"""
    raw = (cookie or "").strip()
    if not raw or "." not in raw or len(raw) > 2048:
        return None
    payload, sig = raw.rsplit(".", 1)
    want = hmac.new(_SESSION_SECRET.encode("utf-8"), payload.encode("ascii"),
                    hashlib.sha256).hexdigest()[:40]
    if not hmac.compare_digest(sig, want):
        return None
    try:
        data = json.loads(_b64d(payload).decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(data, dict):
        return None
    uid = str(data.get("u") or "")
    exp = int(data.get("e") or 0)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", uid) or exp <= int(time.time()):
        return None
    return {"id": uid, "name": str(data.get("n") or "")[:40], "exp": exp}


def _parse_cloud_user(data) -> dict:
    """兼容 {sub/uid/id}、{data:{...}}、{user:{...}} 几种 user/me 返回形态。"""
    if not isinstance(data, dict):
        raise AuthError("云端登录校验返回异常", 502)
    obj = data
    if not any(k in obj for k in ("sub", "uid", "id", "user_id")):
        for k in ("data", "user"):
            if isinstance(obj.get(k), dict):
                obj = obj[k]
                break
    uid = str(obj.get("sub") or obj.get("uid") or obj.get("id") or obj.get("user_id") or "").strip()
    uid = re.sub(r"[^A-Za-z0-9_-]", "", uid)[:64]
    anon = bool(obj.get("is_anonymous") is True or obj.get("scope") == "anonymous")
    if not uid or anon:
        raise AuthError("登录凭证无效或为匿名会话", 401)
    meta = obj.get("user_metadata") if isinstance(obj.get("user_metadata"), dict) else {}
    name = str(obj.get("name") or meta.get("name") or meta.get("nickname") or "").strip()[:40]
    return {"id": uid, "name": name, "anonymous": False}


def clear_verify_cache() -> None:
    _verify_cache.clear()


async def verify_cloud_token(token: str) -> dict:
    """向云端 user/me 校验 access_token；成功结果短缓存，避免每个业务请求都回源。"""
    token = validate_login_token_shape(token)
    key = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now = time.time()
    hit = _verify_cache.get(key)
    if hit and hit[0] > now:
        return hit[1]
    if not CLOUD_ENDPOINT or not CLOUD_PUBLISHABLE_KEY:
        raise AuthError("云端登录校验未配置", 503)
    url = CLOUD_ENDPOINT + CLOUD_USERINFO_PATH
    headers = {
        "Authorization": "Bearer " + token,
        "x-wb-webapp-access-key": CLOUD_PUBLISHABLE_KEY,
        "Accept": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=6.0, follow_redirects=False) as client:
            resp = await client.get(url, headers=headers)
    except httpx.HTTPError:
        raise AuthError("云端登录校验暂不可用，请稍后重试", 503)
    if resp.status_code in (401, 403):
        raise AuthError("登录状态已失效，请重新登录", 401)
    if resp.status_code >= 400:
        logger.warning("云端 user/me 校验返回 %s", resp.status_code)
        raise AuthError("云端登录校验失败，请稍后重试", 502)
    try:
        user = _parse_cloud_user(resp.json())
    except AuthError:
        raise
    except Exception:  # noqa: BLE001
        raise AuthError("云端登录校验返回异常", 502)
    if len(_verify_cache) > 2000:
        for k in [k for k, v in _verify_cache.items() if v[0] <= now]:
            _verify_cache.pop(k, None)
        if len(_verify_cache) > 2000:
            _verify_cache.clear()
    _verify_cache[key] = (now + VERIFY_TTL, user)
    return user


async def exchange_login(access_token: str, invite_code: str = "") -> tuple[str, dict]:
    """校验云 token + 邀请码，签发后端会话 Cookie 值。返回 (cookie_value, user)。"""
    if not check_invite(invite_code):
        raise AuthError("内测邀请码无效或未填写，请向邀请人获取", 403)
    user = await verify_cloud_token(access_token)
    cookie = issue_session(user["id"], user.get("name") or "")
    return cookie, user
