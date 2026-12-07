import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import {
  ApiError,
  cancelVideo,
  createVideo,
  eventsUrl,
  getApiKey,
  getVideo,
  listVideos,
  mediaUrl,
  setApiKey,
} from './client';

/**
 * 前后端路径契约测试。
 *
 * 后端路由全部挂在 /api/v1 下（见 app/api/routes.py）。这里逐个接口断言完整 URL，
 * 防止再次出现「前端拼 /api/videos、后端只听 /api/v1/videos」导致全站 404 的问题。
 * 只断言片段（如 toContain('/videos')）对错误的 base 同样成立，属于无效断言。
 */
const API_PREFIX = '/api/v1';

describe('api client 路径契约', () => {
  let fetchMock: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    fetchMock = vi.fn(async () => new Response(JSON.stringify({}), { status: 200 }));
    vi.stubGlobal('fetch', fetchMock);
    setApiKey('');
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    setApiKey('');
  });

  function calledUrl(): string {
    expect(fetchMock).toHaveBeenCalledTimes(1);
    return String(fetchMock.mock.calls[0][0]);
  }

  it('createVideo 命中 POST /api/v1/videos', async () => {
    await createVideo({ topic: 't', style: 'cinematic', scene_count: 1, aspect_ratio: '16:9', voice: 'v' });
    expect(calledUrl()).toBe(`${API_PREFIX}/videos`);
    expect(fetchMock.mock.calls[0][1]?.method).toBe('POST');
  });

  it('getVideo 命中 /api/v1/videos/{id} 并转义 id', async () => {
    await getVideo('a b/c');
    expect(calledUrl()).toBe(`${API_PREFIX}/videos/a%20b%2Fc`);
  });

  it('listVideos 命中 /api/v1/videos 并带分页参数', async () => {
    await listVideos(10, 20);
    expect(calledUrl()).toBe(`${API_PREFIX}/videos?limit=10&offset=20`);
  });

  it('cancelVideo 命中 POST /api/v1/videos/{id}/cancel', async () => {
    await cancelVideo('p1');
    expect(calledUrl()).toBe(`${API_PREFIX}/videos/p1/cancel`);
    expect(fetchMock.mock.calls[0][1]?.method).toBe('POST');
  });

  it('eventsUrl 生成 /api/v1/videos/{id}/events', () => {
    expect(eventsUrl('p1')).toBe(`${API_PREFIX}/videos/p1/events`);
  });

  it('所有接口路径都以 /api/v1 开头', () => {
    expect(eventsUrl('x').startsWith(`${API_PREFIX}/`)).toBe(true);
  });
});

describe('api client 鉴权', () => {
  let fetchMock: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    fetchMock = vi.fn(async () => new Response(JSON.stringify({}), { status: 200 }));
    vi.stubGlobal('fetch', fetchMock);
    setApiKey('');
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    setApiKey('');
  });

  function sentHeaders(): Record<string, string> {
    const init = fetchMock.mock.calls[0][1] as RequestInit;
    return (init.headers ?? {}) as Record<string, string>;
  }

  it('未配置密钥时不发送 X-API-Key', async () => {
    await getVideo('p1');
    expect(sentHeaders()['X-API-Key']).toBeUndefined();
  });

  it('配置密钥后请求带上 X-API-Key', async () => {
    setApiKey('secret-key');
    await getVideo('p1');
    expect(sentHeaders()['X-API-Key']).toBe('secret-key');
  });

  it('密钥存在 localStorage 并可读回', () => {
    setApiKey('abc');
    expect(getApiKey()).toBe('abc');
  });

  it('清除密钥后不再发送', async () => {
    setApiKey('abc');
    setApiKey('');
    await getVideo('p1');
    expect(sentHeaders()['X-API-Key']).toBeUndefined();
  });

  it('eventsUrl 把密钥放进 query（EventSource 无法带请求头）', () => {
    setApiKey('a b&c');
    expect(eventsUrl('p1')).toBe(`${API_PREFIX}/videos/p1/events?api_key=a%20b%26c`);
  });

  it('未配置密钥时 eventsUrl 不带 query', () => {
    expect(eventsUrl('p1')).not.toContain('?');
  });
});

describe('api client 错误处理', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('网络异常转换为 status=0 的 ApiError', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => {
      throw new Error('boom');
    }));
    await expect(getVideo('p1')).rejects.toBeInstanceOf(ApiError);
    await expect(getVideo('p1')).rejects.toMatchObject({ status: 0 });
  });

  it('非 2xx 响应优先取后端 message', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(
      JSON.stringify({ message: '项目不存在' }),
      { status: 404, statusText: 'Not Found' },
    )));
    await expect(getVideo('p1')).rejects.toMatchObject({ status: 404, message: '项目不存在' });
  });

  it('响应体非 JSON 时回退到状态文本', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('<html>502</html>', {
      status: 502,
      statusText: 'Bad Gateway',
    })));
    await expect(getVideo('p1')).rejects.toMatchObject({ status: 502 });
  });

  it('204 响应不解析 JSON', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(null, { status: 204 })));
    await expect(getVideo('p1')).resolves.toBeUndefined();
  });

  it('429 响应解析 Retry-After 供前端提示', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(
      JSON.stringify({ message: '请求过于频繁' }),
      { status: 429, headers: { 'Retry-After': '42' } },
    )));
    await expect(getVideo('p1')).rejects.toMatchObject({ status: 429, retryAfter: 42 });
  });

  it('401 响应透传给前端以便提示配置密钥', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(
      JSON.stringify({ message: '缺少 X-API-Key 请求头' }),
      { status: 401 },
    )));
    await expect(getVideo('p1')).rejects.toMatchObject({ status: 401 });
  });
});

describe('api client 兜底：超时与重试', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it('GET 遇到 502 自动重试一次后成功', async () => {
    let calls = 0;
    vi.stubGlobal('fetch', vi.fn(async () => {
      calls += 1;
      if (calls === 1) {
        return new Response('bad gateway', { status: 502, statusText: 'Bad Gateway' });
      }
      return new Response(JSON.stringify({ id: 'p1' }), { status: 200 });
    }));

    await expect(getVideo('p1')).resolves.toMatchObject({ id: 'p1' });
    expect(calls).toBe(2);
  });

  it('POST 失败不自动重试，避免重复扣费', async () => {
    const fetchMock = vi.fn(async () => new Response('bad gateway', {
      status: 502,
      statusText: 'Bad Gateway',
    }));
    vi.stubGlobal('fetch', fetchMock);

    await expect(
      createVideo({ topic: 't', style: 'cinematic', scene_count: 1, aspect_ratio: '16:9', voice: 'v' }),
    ).rejects.toMatchObject({ status: 502 });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('请求超时转换为 status=0 并提示超时', async () => {
    vi.useFakeTimers();
    vi.stubGlobal('fetch', vi.fn((_url: string, init?: RequestInit) => new Promise((_resolve, reject) => {
      init?.signal?.addEventListener('abort', () => {
        reject(new DOMException('Aborted', 'AbortError'));
      });
    })));

    const promise = createVideo({
      topic: 't',
      style: 'cinematic',
      scene_count: 1,
      aspect_ratio: '16:9',
      voice: 'v',
    });
    const assertion = expect(promise).rejects.toThrow(/请求超时/);
    await vi.advanceTimersByTimeAsync(15_000);
    await assertion;
  });
});

describe('mediaUrl', () => {
  it('空值返回 null', () => {
    expect(mediaUrl(null)).toBeNull();
    expect(mediaUrl('')).toBeNull();
  });

  it('绝对地址原样返回', () => {
    expect(mediaUrl('https://cdn.example.com/a.mp4')).toBe('https://cdn.example.com/a.mp4');
    expect(mediaUrl('http://cdn.example.com/a.mp4')).toBe('http://cdn.example.com/a.mp4');
  });

  it('相对路径补前导斜杠', () => {
    expect(mediaUrl('/media/a.mp4')).toBe('/media/a.mp4');
    expect(mediaUrl('media/a.mp4')).toBe('/media/a.mp4');
  });
});
