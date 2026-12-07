import type {
  CreateVideoRequest,
  VideoListResponse,
  VideoResponse,
} from '../types';

// 后端路由前缀是 /api/v1（见 app/api/routes.py 的 API_PREFIX）。
// 这里必须与后端保持一致，否则所有接口都会 404。
const API_BASE = (import.meta.env.VITE_API_BASE ?? '/api/v1').replace(/\/+$/, '');

// API Key：优先取构建期环境变量，其次取运行时 localStorage（方便部署后不改包直接配）。
// 后端未配置 API_KEYS 时留空即可，此时后端按匿名身份放行。
const API_KEY_STORAGE = 'aigc.apiKey';

export function getApiKey(): string {
  const fromEnv = import.meta.env.VITE_API_KEY;
  if (fromEnv) {
    return fromEnv;
  }
  try {
    return window.localStorage.getItem(API_KEY_STORAGE) ?? '';
  } catch {
    return '';
  }
}

export function setApiKey(key: string): void {
  try {
    if (key) {
      window.localStorage.setItem(API_KEY_STORAGE, key);
    } else {
      window.localStorage.removeItem(API_KEY_STORAGE);
    }
  } catch {
    /* 隐私模式下 localStorage 不可写，忽略：退化为仅使用环境变量 */
  }
}

export class ApiError extends Error {
  readonly status: number;
  readonly retryAfter: number | null;

  constructor(status: number, message: string, retryAfter: number | null = null) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.retryAfter = retryAfter;
  }
}

interface ErrorBody {
  message?: string;
  detail?: string;
  code?: string;
}

// 请求超时：默认 15s。没有 AbortController 时，一次挂起的请求会让界面永远停在「提交中」。
const DEFAULT_TIMEOUT_MS = (() => {
  const raw = Number(import.meta.env.VITE_API_TIMEOUT_MS);
  return Number.isFinite(raw) && raw > 0 ? raw : 15_000;
})();

// 只对 GET 重试：POST 会触发付费生成，重试可能重复扣费。
const RETRYABLE_STATUS = new Set([502, 503, 504]);
const MAX_GET_ATTEMPTS = 2;

function delay(ms: number): Promise<void> {
  return new Promise((resolve) => {
    setTimeout(resolve, ms);
  });
}

async function fetchWithTimeout(
  url: string,
  init: RequestInit,
  timeoutMs: number,
): Promise<Response> {
  const controller = new AbortController();
  const timer = setTimeout(() => {
    controller.abort();
  }, timeoutMs);
  try {
    return await fetch(url, { ...init, signal: controller.signal });
  } finally {
    clearTimeout(timer);
  }
}

async function requestOnce<T>(path: string, init: RequestInit): Promise<T> {
  const apiKey = getApiKey();
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    ...((init.headers ?? {}) as Record<string, string>),
  };
  if (apiKey) {
    headers['X-API-Key'] = apiKey;
  }

  let response: Response;
  try {
    response = await fetchWithTimeout(`${API_BASE}${path}`, { ...init, headers }, DEFAULT_TIMEOUT_MS);
  } catch (error) {
    if (error instanceof DOMException && error.name === 'AbortError') {
      throw new ApiError(0, `请求超时（>${DEFAULT_TIMEOUT_MS / 1000}s），请稍后重试`);
    }
    throw new ApiError(0, error instanceof Error ? error.message : '网络请求失败');
  }

  if (!response.ok) {
    let message = response.statusText || `请求失败（${response.status}）`;
    try {
      const body = (await response.json()) as ErrorBody;
      message = body.message ?? body.detail ?? message;
    } catch {
      /* 响应不是 JSON，沿用状态文本 */
    }
    const retryHeader = response.headers.get('Retry-After');
    const retryAfter = retryHeader ? Number.parseInt(retryHeader, 10) : null;
    throw new ApiError(
      response.status,
      message,
      Number.isFinite(retryAfter) ? retryAfter : null,
    );
  }

  if (response.status === 204) {
    return undefined as T;
  }
  return (await response.json()) as T;
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const method = (init.method ?? 'GET').toUpperCase();
  const attempts = method === 'GET' ? MAX_GET_ATTEMPTS : 1;
  let last: ApiError | undefined;

  for (let attempt = 0; attempt < attempts; attempt += 1) {
    try {
      return await requestOnce<T>(path, init);
    } catch (error) {
      const err = error instanceof ApiError ? error : new ApiError(0, '网络请求失败');
      // 网络异常（status 0）与网关类 5xx 才值得重试
      const retryable = err.status === 0 || RETRYABLE_STATUS.has(err.status);
      if (!retryable || attempt === attempts - 1) {
        throw err;
      }
      last = err;
      await delay(300 * (attempt + 1));
    }
  }

  throw last ?? new ApiError(0, '网络请求失败');
}

export function createVideo(payload: CreateVideoRequest): Promise<VideoResponse> {
  return request<VideoResponse>('/videos', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export function getVideo(id: string): Promise<VideoResponse> {
  return request<VideoResponse>(`/videos/${encodeURIComponent(id)}`);
}

export function listVideos(limit = 20, offset = 0): Promise<VideoListResponse> {
  const query = new URLSearchParams({ limit: String(limit), offset: String(offset) });
  return request<VideoListResponse>(`/videos?${query.toString()}`);
}

export function cancelVideo(id: string): Promise<VideoResponse> {
  return request<VideoResponse>(`/videos/${encodeURIComponent(id)}/cancel`, {
    method: 'POST',
  });
}

export function eventsUrl(id: string): string {
  const base = `${API_BASE}/videos/${encodeURIComponent(id)}/events`;
  // EventSource 不支持自定义请求头，密钥只能走 query；后端仅对该接口开放此通道
  const apiKey = getApiKey();
  return apiKey ? `${base}?api_key=${encodeURIComponent(apiKey)}` : base;
}

export function mediaUrl(path: string | null): string | null {
  if (!path) {
    return null;
  }
  if (/^https?:\/\//i.test(path)) {
    return path;
  }
  return path.startsWith('/') ? path : `/${path}`;
}
