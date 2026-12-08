import { useId, useState, type FormEvent } from 'react';

import type { CreateVideoRequest } from '../types';
import styles from './TaskForm.module.css';

export const STYLE_OPTIONS = [
  { value: 'cinematic', label: '电影感' },
  { value: 'anime', label: '动漫' },
  { value: 'realistic', label: '写实' },
  { value: '3d-cartoon', label: '3D 卡通' },
  { value: 'watercolor', label: '水彩' },
] as const;

export const ASPECT_OPTIONS = ['16:9', '9:16', '1:1'] as const;

export const VOICE_OPTIONS = [
  { value: 'zh-CN-XiaoxiaoNeural', label: '中文女声' },
  { value: 'zh-CN-YunxiNeural', label: '中文男声' },
  { value: 'en-US-AriaNeural', label: '英文女声' },
] as const;

const MAX_TOPIC_LENGTH = 1000;
const MIN_SCENES = 1;
// 与后端 MAX_SCENE_COUNT 默认值保持一致：每个分镜就是一次付费视频调用，
// 滑块上限开大会让用户一不小心提交 20 段视频。改后端配置时同步这里。
const MAX_SCENES = 6;
const DEFAULT_SCENE_COUNT = 2;

export interface TaskFormProps {
  onSubmit: (payload: CreateVideoRequest) => void | Promise<void>;
  submitting: boolean;
  disabled?: boolean;
}

export default function TaskForm({ onSubmit, submitting, disabled = false }: TaskFormProps) {
  const formId = useId();
  const [topic, setTopic] = useState('');
  const [style, setStyle] = useState<string>(STYLE_OPTIONS[0].value);
  const [sceneCount, setSceneCount] = useState(DEFAULT_SCENE_COUNT);
  const [aspectRatio, setAspectRatio] = useState<string>(ASPECT_OPTIONS[0]);
  const [voice, setVoice] = useState<string>(VOICE_OPTIONS[0].value);
  const [error, setError] = useState<string | null>(null);

  const handleSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const trimmed = topic.trim();
    if (!trimmed) {
      setError('请输入视频主题');
      return;
    }
    if (trimmed.length > MAX_TOPIC_LENGTH) {
      setError(`主题不能超过 ${MAX_TOPIC_LENGTH} 个字符`);
      return;
    }
    if (!Number.isInteger(sceneCount) || sceneCount < MIN_SCENES || sceneCount > MAX_SCENES) {
      setError(`分镜数量需在 ${MIN_SCENES}~${MAX_SCENES} 之间`);
      return;
    }
    setError(null);
    void onSubmit({
      topic: trimmed,
      style,
      scene_count: sceneCount,
      aspect_ratio: aspectRatio,
      voice,
    });
  };

  const locked = submitting || disabled;

  return (
    <form className={styles.form} onSubmit={handleSubmit} noValidate>
      <div className={styles.field}>
        <label className={styles.label} htmlFor={`${formId}-topic`}>
          视频主题
        </label>
        <textarea
          id={`${formId}-topic`}
          className={styles.textarea}
          rows={4}
          value={topic}
          maxLength={MAX_TOPIC_LENGTH}
          placeholder="例如：一只猫在赛博城市里漫步"
          aria-invalid={error !== null}
          aria-describedby={error ? `${formId}-error` : undefined}
          disabled={locked}
          onChange={(event) => setTopic(event.target.value)}
        />
        <span className={styles.hint}>
          {topic.trim().length}/{MAX_TOPIC_LENGTH}
        </span>
      </div>

      <div className={styles.row}>
        <div className={styles.field}>
          <label className={styles.label} htmlFor={`${formId}-style`}>
            画面风格
          </label>
          <select
            id={`${formId}-style`}
            className={styles.select}
            value={style}
            disabled={locked}
            onChange={(event) => setStyle(event.target.value)}
          >
            {STYLE_OPTIONS.map((option) => (
              <option key={option.value} value={option.value}>
                {option.label}
              </option>
            ))}
          </select>
        </div>

        <div className={styles.field}>
          <label className={styles.label} htmlFor={`${formId}-aspect`}>
            画幅
          </label>
          <select
            id={`${formId}-aspect`}
            className={styles.select}
            value={aspectRatio}
            disabled={locked}
            onChange={(event) => setAspectRatio(event.target.value)}
          >
            {ASPECT_OPTIONS.map((option) => (
              <option key={option} value={option}>
                {option}
              </option>
            ))}
          </select>
        </div>

        <div className={styles.field}>
          <label className={styles.label} htmlFor={`${formId}-voice`}>
            配音音色
          </label>
          <select
            id={`${formId}-voice`}
            className={styles.select}
            value={voice}
            disabled={locked}
            onChange={(event) => setVoice(event.target.value)}
          >
            {VOICE_OPTIONS.map((option) => (
              <option key={option.value} value={option.value}>
                {option.label}
              </option>
            ))}
          </select>
        </div>
      </div>

      <div className={styles.field}>
        <label className={styles.label} htmlFor={`${formId}-scenes`}>
          分镜数量：{sceneCount}
        </label>
        <input
          id={`${formId}-scenes`}
          className={styles.range}
          type="range"
          min={MIN_SCENES}
          max={MAX_SCENES}
          step={1}
          value={sceneCount}
          disabled={locked}
          onChange={(event) => setSceneCount(Number(event.target.value))}
        />
      </div>

      {error !== null && (
        <p className={styles.error} id={`${formId}-error`} role="alert">
          {error}
        </p>
      )}

      <button className={styles.submit} type="submit" disabled={locked}>
        {submitting ? '提交中…' : '开始生成'}
      </button>
    </form>
  );
}
