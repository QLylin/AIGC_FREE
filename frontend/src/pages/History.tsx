import { useCallback, useEffect, useState } from 'react';

import { cancelVideo, listVideos } from '../api/client';
import TaskHistory from '../components/TaskHistory';
import type { VideoResponse } from '../types';
import styles from './History.module.css';

const PAGE_SIZE = 20;

export default function History() {
  const [items, setItems] = useState<VideoResponse[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [cancellingId, setCancellingId] = useState<string | null>(null);

  const load = useCallback(async (offset: number, append: boolean) => {
    setLoading(true);
    try {
      const page = await listVideos(PAGE_SIZE, offset);
      setItems((prev) => (append ? [...prev, ...page.items] : page.items));
      setTotal(page.total);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载失败');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load(0, false);
  }, [load]);

  const handleCancel = useCallback(
    async (id: string) => {
      setCancellingId(id);
      try {
        await cancelVideo(id);
        await load(0, false);
      } catch (err) {
        setError(err instanceof Error ? err.message : '取消失败');
      } finally {
        setCancellingId(null);
      }
    },
    [load],
  );

  return (
    <div className={styles.page}>
      <section className={styles.card}>
        <div className={styles.header}>
          <h2 className={styles.heading}>生成历史</h2>
          <button
            type="button"
            className={styles.refresh}
            onClick={() => void load(0, false)}
            disabled={loading}
          >
            刷新
          </button>
        </div>
        {error !== null && (
          <p className={styles.alert} role="alert">
            {error}
          </p>
        )}
        <TaskHistory
          items={items}
          total={total}
          loading={loading}
          hasMore={items.length < total}
          onLoadMore={() => void load(items.length, true)}
          onCancel={(id) => void handleCancel(id)}
          cancellingId={cancellingId}
        />
      </section>
    </div>
  );
}
