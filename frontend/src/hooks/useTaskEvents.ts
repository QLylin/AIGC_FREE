import { useEffect, useRef, useState } from 'react';

import { eventsUrl } from '../api/client';
import { isTerminal, type ProgressEvent, type TaskStatus } from '../types';

export interface UseTaskEventsResult {
  events: ProgressEvent[];
  latest: ProgressEvent | null;
  status: TaskStatus | null;
  progress: number;
  message: string;
  error: string | null;
  connected: boolean;
}

const MAX_RETRIES = 3;
const BASE_BACKOFF_MS = 1000;

export function useTaskEvents(projectId: string | null): UseTaskEventsResult {
  const [events, setEvents] = useState<ProgressEvent[]>([]);
  const [latest, setLatest] = useState<ProgressEvent | null>(null);
  const [status, setStatus] = useState<TaskStatus | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [connected, setConnected] = useState(false);
  const retriesRef = useRef(0);

  useEffect(() => {
    setEvents([]);
    setLatest(null);
    setStatus(null);
    setError(null);
    setConnected(false);
    retriesRef.current = 0;

    if (!projectId) {
      return undefined;
    }

    let source: EventSource | null = null;
    let retryTimer: ReturnType<typeof setTimeout> | undefined;
    let closed = false;

    const close = () => {
      closed = true;
      if (retryTimer !== undefined) {
        clearTimeout(retryTimer);
        retryTimer = undefined;
      }
      source?.close();
      source = null;
      setConnected(false);
    };

    const connect = () => {
      if (closed) {
        return;
      }
      const es = new EventSource(eventsUrl(projectId));
      source = es;

      es.onopen = () => {
        retriesRef.current = 0;
        setConnected(true);
      };

      es.onmessage = (message: MessageEvent<string>) => {
        let event: ProgressEvent;
        try {
          event = JSON.parse(message.data) as ProgressEvent;
        } catch {
          setError('进度数据解析失败');
          return;
        }
        setEvents((prev) => [...prev, event]);
        setLatest(event);
        setStatus(event.status);
        if (event.status === 'failed') {
          setError(event.message || '生成失败');
        }
        if (isTerminal(event.status)) {
          close();
        }
      };

      es.onerror = () => {
        es.close();
        source = null;
        setConnected(false);
        if (closed) {
          return;
        }
        if (retriesRef.current >= MAX_RETRIES) {
          setError('进度连接中断，请刷新页面重试');
          return;
        }
        const delay = BASE_BACKOFF_MS * 2 ** retriesRef.current;
        retriesRef.current += 1;
        retryTimer = setTimeout(connect, delay);
      };
    };

    connect();
    return close;
  }, [projectId]);

  return {
    events,
    latest,
    status,
    progress: latest?.progress ?? 0,
    message: latest?.message ?? '',
    error,
    connected,
  };
}
