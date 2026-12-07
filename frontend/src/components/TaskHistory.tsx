import { mediaUrl } from '../api/client';
import { STATUS_LABELS, isActive, type VideoResponse } from '../types';
import styles from './TaskHistory.module.css';

export interface TaskHistoryProps {
  items: VideoResponse[];
  total: number;
  loading: boolean;
  hasMore: boolean;
  onLoadMore: () => void;
  onCancel: (id: string) => void;
  cancellingId?: string | null;
}

function formatTime(value?: string): string {
  if (!value) {
    return '—';
  }
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? '—' : date.toLocaleString('zh-CN');
}

export default function TaskHistory({
  items,
  total,
  loading,
  hasMore,
  onLoadMore,
  onCancel,
  cancellingId = null,
}: TaskHistoryProps) {
  if (loading && items.length === 0) {
    return <p className={styles.empty}>加载中…</p>;
  }

  if (items.length === 0) {
    return <p className={styles.empty}>还没有生成记录</p>;
  }

  return (
    <div className={styles.wrapper}>
      <p className={styles.summary}>共 {total} 条记录</p>
      <ul className={styles.list}>
        {items.map((item) => {
          const output = mediaUrl(item.output_url);
          return (
            <li key={item.id} className={styles.item}>
              <div className={styles.main}>
                <span className={styles.topic}>{item.topic}</span>
                <span className={styles.meta}>
                  {item.scene_count} 个分镜 · {item.style} · {formatTime(item.created_at)}
                </span>
              </div>
              <span className={`${styles.badge} ${styles[item.status]}`}>
                {STATUS_LABELS[item.status]}
              </span>
              <div className={styles.actions}>
                {output ? (
                  <a className={styles.link} href={output} target="_blank" rel="noreferrer">
                    查看成片
                  </a>
                ) : (
                  <span className={styles.pending}>—</span>
                )}
                {isActive(item.status) && (
                  <button
                    type="button"
                    className={styles.cancel}
                    onClick={() => onCancel(item.id)}
                    disabled={cancellingId === item.id}
                  >
                    {cancellingId === item.id ? '取消中…' : '取消'}
                  </button>
                )}
              </div>
            </li>
          );
        })}
      </ul>
      {hasMore && (
        <button type="button" className={styles.more} onClick={onLoadMore} disabled={loading}>
          {loading ? '加载中…' : '加载更多'}
        </button>
      )}
    </div>
  );
}
