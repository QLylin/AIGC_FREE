import { useCallback, useEffect, useRef, useState } from 'react';

import { cancelVideo, createVideo, getVideo } from '../api/client';
import { isTerminal, type CreateVideoRequest, type VideoResponse } from '../types';

export interface UseVideoTaskOptions {
  /** SSE 已连通时关闭轮询兜底 */
  sseConnected?: boolean;
  pollIntervalMs?: number;
}

export interface UseVideoTaskResult {
  project: VideoResponse | null;
  creating: boolean;
  cancelling: boolean;
  error: string | null;
  create: (payload: CreateVideoRequest) => Promise<VideoResponse | null>;
  cancel: () => Promise<void>;
  refresh: () => Promise<void>;
  reset: () => void;
}

export function useVideoTask(options: UseVideoTaskOptions = {}): UseVideoTaskResult {
  const { sseConnected = false, pollIntervalMs = 2000 } = options;
  const [project, setProject] = useState<VideoResponse | null>(null);
  const [creating, setCreating] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const projectIdRef = useRef<string | null>(null);

  const create = useCallback(async (payload: CreateVideoRequest) => {
    setCreating(true);
    setError(null);
    try {
      const created = await createVideo(payload);
      projectIdRef.current = created.id;
      setProject(created);
      return created;
    } catch (err) {
      setError(err instanceof Error ? err.message : '创建任务失败');
      return null;
    } finally {
      setCreating(false);
    }
  }, []);

  const refresh = useCallback(async () => {
    const id = projectIdRef.current;
    if (!id) {
      return;
    }
    try {
      const latest = await getVideo(id);
      setProject(latest);
    } catch (err) {
      setError(err instanceof Error ? err.message : '查询任务失败');
    }
  }, []);

  const cancel = useCallback(async () => {
    const id = projectIdRef.current;
    if (!id) {
      return;
    }
    setCancelling(true);
    try {
      const updated = await cancelVideo(id);
      setProject(updated);
    } catch (err) {
      setError(err instanceof Error ? err.message : '取消任务失败');
    } finally {
      setCancelling(false);
    }
  }, []);

  const reset = useCallback(() => {
    projectIdRef.current = null;
    setProject(null);
    setError(null);
  }, []);

  useEffect(() => {
    const active = project !== null && !isTerminal(project.status);
    if (!active || sseConnected) {
      return undefined;
    }
    const timer = setInterval(() => {
      void refresh();
    }, pollIntervalMs);
    return () => clearInterval(timer);
  }, [project, sseConnected, pollIntervalMs, refresh]);

  return { project, creating, cancelling, error, create, cancel, refresh, reset };
}
