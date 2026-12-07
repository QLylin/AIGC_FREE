import {
  STAGE_LABELS,
  STAGE_ORDER,
  isActive,
  type Stage,
  type TaskStatus,
} from '../types';
import styles from './ProgressPanel.module.css';

export interface ProgressPanelProps {
  status: TaskStatus | null;
  stage: Stage | null;
  progress: number;
  message: string;
  error?: string | null;
  onRetry?: () => void;
  onCancel?: () => void;
  cancelling?: boolean;
}

const STATUS_TO_STAGE: Record<TaskStatus, Stage | null> = {
  pending: null,
  scripting: 'script',
  generating_images: 'image',
  generating_videos: 'video',
  generating_audio: 'audio',
  composing: 'compose',
  completed: 'done',
  failed: 'error',
  cancelled: null,
};

function resolveStage(status: TaskStatus | null, stage: Stage | null): Stage | null {
  if (stage !== null && STAGE_ORDER.includes(stage)) {
    return stage;
  }
  return status ? STATUS_TO_STAGE[status] : null;
}

export default function ProgressPanel({
  status,
  stage,
  progress,
  message,
  error = null,
  onRetry,
  onCancel,
  cancelling = false,
}: ProgressPanelProps) {
  const current = resolveStage(status, stage);
  const currentIndex = current ? STAGE_ORDER.indexOf(current) : -1;
  const percent = Math.round(Math.min(Math.max(progress, 0), 1) * 100);
  const running = isActive(status);
  const failed = status === 'failed';

  return (
    <section className={styles.panel} aria-label="生成进度">
      <ol className={styles.steps}>
        {STAGE_ORDER.map((item, index) => {
          const done = status === 'completed' || (currentIndex > index && !failed);
          const active = !done && currentIndex === index;
          const className = done
            ? `${styles.step} ${styles.done}`
            : active
              ? `${styles.step} ${styles.active}`
              : styles.step;
          return (
            <li
              key={item}
              className={className}
              aria-current={active ? 'step' : undefined}
            >
              <span className={styles.dot} aria-hidden="true" />
              <span className={styles.stepLabel}>{STAGE_LABELS[item]}</span>
            </li>
          );
        })}
      </ol>

      <div
        className={styles.bar}
        role="progressbar"
        aria-label="总体进度"
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={percent}
      >
        <div className={styles.barFill} style={{ width: `${percent}%` }} />
      </div>

      <p className={styles.message}>{message || '等待任务开始…'}</p>

      {failed && error !== null && (
        <p className={styles.error} role="alert">
          {error}
        </p>
      )}

      <div className={styles.actions}>
        {failed && onRetry && (
          <button type="button" className={styles.retry} onClick={onRetry}>
            重试
          </button>
        )}
        {running && onCancel && (
          <button
            type="button"
            className={styles.cancel}
            onClick={onCancel}
            disabled={cancelling}
          >
            {cancelling ? '取消中…' : '取消任务'}
          </button>
        )}
      </div>
    </section>
  );
}
