"""OpenAI 兼容的对话模型客户端。

只用一种协议：POST {base_url}/chat/completions，因此可接入
- 硅基流动托管模型（Qwen / DeepSeek）
- DeepSeek 官方
- OpenAI（GPT 系列）
- Gemini 的 OpenAI 兼容端点
- 任何自建或第三方兼容网关

密钥由前端随请求传入，只存在于本次调用，不落盘、不写日志。
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import socket
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

# 前端「模型预设」直接复用这份定义，避免两边各写一份参数
PRESETS = {
    "siliconflow": {
        "label": "硅基流动",
        "base_url": "https://api.siliconflow.cn/v1",
        "model": "Qwen/Qwen3-8B",
        "key_hint": "pk / sk 开头",
    },
    "deepseek": {
        "label": "DeepSeek",
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
        "key_hint": "sk- 开头",
    },
    "openai": {
        "label": "OpenAI",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "key_hint": "sk- 开头",
    },
    "gemini": {
        "label": "Gemini（OpenAI 兼容）",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "model": "gemini-2.0-flash",
        "key_hint": "AIza 开头",
    },
    "custom": {
        "label": "自定义兼容端点",
        "base_url": "",
        "model": "",
        "key_hint": "按服务商要求填写",
    },
}


class LLMError(Exception):
    """模型调用失败，message 直接面向用户展示。"""


def validate_base_url(base: str) -> str:
    """校验模型 Base URL：只允许 https（本机 localhost 允许 http），并拦截内网/保留地址防 SSRF。"""
    base = (base or "").strip().rstrip("/")
    if not base:
        raise LLMError("请填写模型 Base URL（例如 https://api.deepseek.com/v1）")
    parts = urlsplit(base)
    if parts.scheme not in ("http", "https"):
        raise LLMError("Base URL 必须以 http:// 或 https:// 开头")
    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise LLMError("Base URL 缺少主机名")
    if parts.username or parts.password:
        raise LLMError("Base URL 不允许携带账号密码")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    is_loop = host in ("localhost", "::1") or bool(ip and ip.is_loopback)
    if not is_loop and ip is not None and (ip.is_private or ip.is_link_local or ip.is_loopback
                                           or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
        raise LLMError("Base URL 不允许指向内网或保留地址")
    if not is_loop and (host.endswith(".local") or host.endswith(".internal")
                        or host in ("metadata.google.internal", "169.254.169.254")):
        raise LLMError("Base URL 不允许指向内网主机")
    if parts.scheme == "http" and not is_loop:
        raise LLMError("公网 Base URL 必须使用 https://（仅本机 localhost 允许 http://）")
    return base


def _normalize_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address):
    """把 IPv4-mapped IPv6（::ffff:127.0.0.1）还原成 IPv4，避免绕过保留地址判断。"""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _ip_blocked(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    ip = _normalize_ip(ip)
    return bool(ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified)


def resolve_and_check_base_url(base: str) -> list[str]:
    """对 Base URL 主机做 DNS 解析并复核解析结果，拦截解析到内网/回环/保留地址的域名。

    静态校验（validate_base_url）管字形，这里管 DNS 之后真正连到的地址。
    字面 IP 不触发 DNS；localhost 只允许解析到回环地址，其余主机只要任一解析结果
    命中内网/保留地址就整体拒绝（fail closed）。
    """
    base = validate_base_url(base)
    parts = urlsplit(base)
    host = (parts.hostname or "").strip().lower().rstrip(".")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        return [str(_normalize_ip(literal))]
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError, OSError) as exc:
        raise LLMError(f"Base URL 域名无法解析：{host}，请检查域名是否正确") from exc
    ips: list[str] = []
    for info in infos:
        addr = str((info[4][0] if len(info) > 4 else "") or "").split("%", 1)[0]
        try:
            ip = _normalize_ip(ipaddress.ip_address(addr))
        except ValueError:
            continue
        if host == "localhost":
            if not ip.is_loopback:
                raise LLMError("Base URL 的 localhost 解析到了非本机回环地址，已拒绝")
        elif _ip_blocked(ip):
            raise LLMError(f"Base URL 域名解析到内网或保留地址（{ip}），已拒绝")
        if str(ip) not in ips:
            ips.append(str(ip))
    if not ips:
        raise LLMError(f"Base URL 域名没有可用的解析结果：{host}")
    return ips


async def validate_resolved_base_url(base: str, timeout: float = 4.0) -> list[str]:
    """异步版 DNS 复核：解析放到线程里避免阻塞事件循环，解析超时按失败处理。"""
    try:
        return await asyncio.wait_for(asyncio.to_thread(resolve_and_check_base_url, base),
                                      timeout=timeout)
    except asyncio.TimeoutError as exc:
        raise LLMError("Base URL 域名解析超时，请检查网络或稍后再试") from exc


@dataclass
class LLMConfig:
    base_url: str
    model: str
    api_key: str
    temperature: float = 0.6
    max_tokens: int = 4096
    timeout: float = 120.0

    def normalized(self) -> "LLMConfig":
        base = validate_base_url(self.base_url)
        model = (self.model or "").strip()
        if not model:
            raise LLMError("请填写模型名称（例如 gpt-4o-mini / deepseek-chat）")
        return LLMConfig(
            base_url=base, model=model, api_key=(self.api_key or "").strip(),
            temperature=self.temperature, max_tokens=self.max_tokens, timeout=self.timeout,
        )


def err_detail(resp: httpx.Response) -> str:
    """尽量完整提取错误信息，兼容 error.message / msg / detail / message。"""
    try:
        j = resp.json()
    except Exception:
        return (resp.text or "")[:300]
    if isinstance(j, dict):
        err = j.get("error")
        if isinstance(err, dict):
            msg = err.get("message") or err.get("msg") or err.get("code")
            if msg:
                return str(msg)[:300]
        for k in ("message", "msg", "detail"):
            v = j.get(k)
            if isinstance(v, str) and v:
                return v[:300]
            if isinstance(v, dict) and v.get("message"):
                return str(v["message"])[:300]
        return str(j)[:300]
    return str(j)[:300]


def _extra_body(cfg: "LLMConfig") -> dict:
    """Qwen3 系默认开「思考模式」，一次策划要几十秒甚至超时；支持的端点上直接关掉。"""
    model = (cfg.model or "").lower()
    base = (cfg.base_url or "").lower()
    if "qwen3" not in model:
        return {}
    if any(h in base for h in ("siliconflow", "dashscope", "aliyuncs")):
        return {"enable_thinking": False}
    return {}


async def chat(
    cfg: LLMConfig,
    messages: list[dict],
    *,
    client: httpx.AsyncClient | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
) -> str:
    """发一次对话请求，返回纯文本内容。"""
    cfg = cfg.normalized()
    if not cfg.api_key:
        raise LLMError("未填写模型 API Key")
    await validate_resolved_base_url(cfg.base_url)
    payload = {
        "model": cfg.model,
        "messages": messages,
        "temperature": cfg.temperature if temperature is None else temperature,
        "max_tokens": cfg.max_tokens if max_tokens is None else max_tokens,
    }
    url = cfg.base_url + "/chat/completions"
    headers = {"Authorization": f"Bearer {cfg.api_key}", "Content-Type": "application/json"}
    extra = _extra_body(cfg)
    if extra:
        payload = {**payload, **extra}

    owns = client is None
    client = client or httpx.AsyncClient(timeout=cfg.timeout)
    try:
        resp = await client.post(url, json=payload, headers=headers, timeout=cfg.timeout)
        # 端点不认 enable_thinking 时退回原始 payload，不因优化参数把请求搞挂
        if extra and resp.status_code == 400 and "enable_thinking" in (resp.text or ""):
            payload = {k: v for k, v in payload.items() if k not in extra}
            resp = await client.post(url, json=payload, headers=headers, timeout=cfg.timeout)
    except httpx.TimeoutException:
        raise LLMError(f"模型服务响应超时（>{int(cfg.timeout)}s），请稍后重试或换更快的模型")
    except httpx.HTTPError as exc:
        raise LLMError(f"无法连接模型服务：{exc.__class__.__name__}，请检查 Base URL 与网络")
    finally:
        if owns:
            await client.aclose()

    if resp.status_code == 401 or resp.status_code == 403:
        raise LLMError("模型密钥无效或无权限（401/403）：" + (err_detail(resp) or "请检查 Key"))
    if resp.status_code == 402:
        raise LLMError("模型账户余额不足（402），请先充值")
    if resp.status_code == 404:
        raise LLMError("接口或模型不存在（404）：请检查 Base URL 是否以 /v1 结尾、模型名是否正确")
    if resp.status_code == 429:
        raise LLMError("模型请求过于频繁（429），请稍后再试")
    if not resp.is_success:
        raise LLMError(f"模型调用失败（{resp.status_code}）：{err_detail(resp)}")

    try:
        data = resp.json()
        content = (data.get("choices") or [{}])[0].get("message", {}).get("content", "")
    except Exception:
        raise LLMError("模型返回不是合法 JSON，可能该端点不兼容 OpenAI Chat Completions 协议")
    if not content:
        raise LLMError("模型返回内容为空")
    return str(content)


def _close_json(text: str) -> str:
    """补全被截断的 JSON：补齐未闭合的字符串与括号。"""
    s = text.rstrip()
    if not s:
        return s
    stack: list[str] = []
    in_str = False
    esc = False
    for ch in s:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]" and stack and stack[-1] == ch:
            stack.pop()
    out = s + ('"' if in_str else "")
    # 若末尾是半截 key/value，先去掉最后一个逗号再闭合
    out = re.sub(r",\s*$", "", out)
    out += "".join(reversed(stack))
    return out


LIST_KEYS = ("scenes", "shots", "items", "variants", "data")


def _shape(obj, depth: int = 0) -> dict | None:
    """把模型五花八门的顶层结构收敛成 {"scenes": [...]} 或对象本身。

    实测 Qwen3 会给出 [ {...} ]、[ {"scenes":[...]} ]、{"data":{"scenes":[...]}}
    这几种形态，若不拆开就会把「1 幕空镜头」当成正确结果。
    """
    if depth > 4:
        return None
    if isinstance(obj, dict):
        if any(isinstance(obj.get(k), list) for k in LIST_KEYS):
            return obj
        dicts = [v for v in obj.values() if isinstance(v, dict)]
        if len(obj) == 1 and dicts:
            inner = _shape(dicts[0], depth + 1)
            if inner is not None:
                return inner
        lists = [v for v in obj.values() if isinstance(v, list)]
        if len(obj) == 1 and lists:
            return _shape(lists[0], depth + 1)
        return obj
    if isinstance(obj, list):
        if not obj or not all(isinstance(x, dict) for x in obj):
            return None
        if len(obj) == 1:
            inner = _shape(obj[0], depth + 1)
            if inner is not None and any(k in inner for k in LIST_KEYS):
                return inner
        return {"scenes": obj}
    return None


def extract_json(text: str) -> dict:
    """从模型输出里抽取 JSON 对象，容忍代码块、前后废话、尾随逗号、截断与多余包装。"""
    raw = (text or "").strip()
    raw = re.sub(r"^```(?:json)?\s*", "", raw)
    raw = re.sub(r"\s*```$", "", raw)
    candidates = [raw]
    m = re.search(r"[\{\[][\s\S]*", raw)  # 不再要求结尾闭合，兼容截断输出
    if m:
        candidates.append(m.group(0))
    for cand in candidates:
        variants = [cand, re.sub(r",\s*([}\]])", r"\1", cand), _close_json(cand)]
        variants.append(_close_json(re.sub(r",\s*([}\]])", r"\1", cand)))
        for attempt in variants:
            try:
                obj = json.loads(attempt)
            except Exception:
                continue
            shaped = _shape(obj)
            if shaped is not None:
                return shaped
    raise LLMError("模型输出无法解析为 JSON")


async def chat_json(
    cfg: LLMConfig,
    system: str,
    user: str,
    *,
    client: httpx.AsyncClient | None = None,
    temperature: float = 0.6,
    max_tokens: int | None = None,
) -> dict:
    text = await chat(
        cfg,
        [{"role": "system", "content": system}, {"role": "user", "content": user}],
        client=client, temperature=temperature, max_tokens=max_tokens,
    )
    try:
        return extract_json(text)
    except LLMError as first:
        # 少数模型会漏掉外层对象或夹带解释，给一次修复机会，别让整条链路降级
        try:
            fixed = await chat(
                cfg,
                [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                    {"role": "assistant", "content": text[:6000]},
                    {"role": "user", "content":
                        "上面的输出不是合法 JSON。请只输出一个 JSON 对象："
                        "顶层必须是 {…}，需要列表时用 {\"scenes\": [...]} 包裹；"
                        "不要数组、不要解释、不要代码块。"},
                ],
                client=client, temperature=0.2, max_tokens=max_tokens,
            )
            return extract_json(fixed)
        except LLMError:
            raise first
