import { useCallback, useEffect, useState } from 'react';

import ProgressPanel from '../components/ProgressPanel';
import TaskForm from '../components/TaskForm';
import VideoPlayer from '../components/VideoPlayer';
import { useTaskEvents } from '../hooks/useTaskEvents';
import { useVideoTask } from '../hooks/useVideoTask';
import type { CreateVideoRequest } from '../types';
import styles from './Home.module.css';

export default function Home() {
  const [sseConnected, setSseConnected] = useState(false);
  const [lastPayload, setLastPayload] = useState<CreateVideoRequest | null>(null);
  const { project, creating, cancelling, error, create, cancel } = useVideoTask({
    sseConnected,
  });
  const events = useTaskEvents(project?.id ?? null);

  useEffect(() => {
    setSseConnected(events.connected);
  }, [events.connected]);

  const handleSubmit = useCallback(
    async (payload: CreateVideoRequest) => {
      setLastPayload(payload);
      await create(payload);
    },
    [create],
  );

  const handleRetry = useCallback(() => {
    if (lastPayload) {
      void create(lastPayload);
    }
  }, [create, lastPayload]);

  const status = events.status ?? project?.status ?? null;
  const progress =
    events.progress > 0 ? events.progress : project?.status === 'completed' ? 1 : 0;

  return (
    <div className={styles.page}>
      <section className={styles.card}>
        <h2 className={styles.heading}>新建视频</h2>
        <TaskForm onSubmit={handleSubmit} submitting={creating} />
        {error !== null && (
          <p className={styles.alert} role="alert">
            {error}
          </p>
        )}
      </section>

      {project !== null && (
        <section className={styles.card}>
          <h2 className={styles.heading}>生成进度</h2>
          <ProgressPanel
            status={status}
            stage={events.latest?.stage ?? null}
            progress={progress}
            message={events.message || project.error || ''}
            error={events.error ?? project.error}
            onRetry={handleRetry}
            onCancel={cancel}
            cancelling={cancelling}
          />
          <VideoPlayer src={project.output_url} title={project.topic} />
        </section>
      )}
    </div>
  );
}
