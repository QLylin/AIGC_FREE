import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { useTaskEvents } from './useTaskEvents';
import type { ProgressEvent } from '../types';

class MockEventSource {
  static instances: MockEventSource[] = [];

  onopen: (() => void) | null = null;
  onmessage: ((event: MessageEvent<string>) => void) | null = null;
  onerror: (() => void) | null = null;
  closed = false;
  readonly url: string;

  constructor(url: string) {
    this.url = url;
    MockEventSource.instances.push(this);
  }

  close(): void {
    this.closed = true;
  }

  emit(event: Partial<ProgressEvent>): void {
    this.onmessage?.({ data: JSON.stringify(event) } as MessageEvent<string>);
  }
}

function makeEvent(overrides: Partial<ProgressEvent> = {}): ProgressEvent {
  return {
    project_id: 'p1',
    status: 'generating_images',
    stage: 'image',
    progress: 0.3,
    message: '分镜 1/3 生图完成',
    payload: null,
    ts: '2026-12-06T12:00:00Z',
    ...overrides,
  };
}

describe('useTaskEvents', () => {
  beforeEach(() => {
    MockEventSource.instances = [];
    vi.stubGlobal('EventSource', MockEventSource);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it('收到终态事件后关闭连接并保留状态', () => {
    const { result } = renderHook(() => useTaskEvents('p1'));
    const source = MockEventSource.instances[0];

    // 必须断言完整前缀：只查 '/videos/p1/events' 时，错误的 base 同样能通过
    expect(source.url).toBe('/api/v1/videos/p1/events');

    act(() => {
      source.onopen?.();
      source.emit(makeEvent());
    });
    expect(result.current.connected).toBe(true);
    expect(result.current.status).toBe('generating_images');
    expect(result.current.progress).toBeCloseTo(0.3);

    act(() => {
      source.emit(makeEvent({ status: 'completed', stage: 'done', progress: 1 }));
    });

    expect(source.closed).toBe(true);
    expect(result.current.status).toBe('completed');
    expect(result.current.events).toHaveLength(2);
  });

  it('组件卸载时清理连接', () => {
    const { unmount } = renderHook(() => useTaskEvents('p1'));
    const source = MockEventSource.instances[0];

    unmount();

    expect(source.closed).toBe(true);
  });

  it('连接出错后按指数退避重连，最多三次', () => {
    vi.useFakeTimers();
    renderHook(() => useTaskEvents('p1'));

    for (let attempt = 0; attempt < 3; attempt += 1) {
      const source = MockEventSource.instances[MockEventSource.instances.length - 1];
      act(() => {
        source.onerror?.();
      });
      act(() => {
        vi.advanceTimersByTime(1000 * 2 ** attempt);
      });
    }

    expect(MockEventSource.instances).toHaveLength(4);

    const last = MockEventSource.instances[MockEventSource.instances.length - 1];
    act(() => {
      last.onerror?.();
    });
    act(() => {
      vi.advanceTimersByTime(10000);
    });

    expect(MockEventSource.instances).toHaveLength(4);
  });

  it('projectId 为空时不建立连接', () => {
    const { result } = renderHook(() => useTaskEvents(null));

    expect(MockEventSource.instances).toHaveLength(0);
    expect(result.current.status).toBeNull();
  });
});
