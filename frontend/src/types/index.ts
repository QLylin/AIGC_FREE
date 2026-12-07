export type TaskStatus =
  | 'pending'
  | 'scripting'
  | 'generating_images'
  | 'generating_videos'
  | 'generating_audio'
  | 'composing'
  | 'completed'
  | 'failed'
  | 'cancelled';

export type Stage = 'script' | 'image' | 'video' | 'audio' | 'compose' | 'done' | 'error';

export interface Scene {
  index: number;
  narration: string;
  image_prompt: string;
  motion_prompt: string;
  duration_seconds: number;
  image_url: string | null;
  video_url: string | null;
  audio_url: string | null;
}

export interface VideoResponse {
  id: string;
  status: TaskStatus;
  topic: string;
  style: string;
  scene_count: number;
  output_url: string | null;
  error: string | null;
  created_at?: string;
  updated_at?: string;
  scenes?: Scene[];
}

export interface VideoListResponse {
  items: VideoResponse[];
  total: number;
}

export interface CreateVideoRequest {
  topic: string;
  style: string;
  scene_count: number;
  aspect_ratio: string;
  voice: string;
}

export interface ProgressEvent {
  project_id: string;
  status: TaskStatus;
  stage: Stage;
  progress: number;
  message: string;
  payload: Record<string, unknown> | null;
  ts: string;
}

export const TERMINAL_STATUSES: readonly TaskStatus[] = ['completed', 'failed', 'cancelled'];

export const ACTIVE_STATUSES: readonly TaskStatus[] = [
  'pending',
  'scripting',
  'generating_images',
  'generating_videos',
  'generating_audio',
  'composing',
];

export const STAGE_ORDER: readonly Stage[] = ['script', 'image', 'video', 'audio', 'compose'];

export const STAGE_LABELS: Record<Stage, string> = {
  script: '拆分镜',
  image: '生图',
  video: '生视频',
  audio: '配音',
  compose: '合成',
  done: '完成',
  error: '出错',
};

export const STATUS_LABELS: Record<TaskStatus, string> = {
  pending: '排队中',
  scripting: '拆分镜',
  generating_images: '生图中',
  generating_videos: '生视频中',
  generating_audio: '配音中',
  composing: '合成中',
  completed: '已完成',
  failed: '失败',
  cancelled: '已取消',
};

export function isTerminal(status: TaskStatus | null): boolean {
  return status !== null && TERMINAL_STATUSES.includes(status);
}

export function isActive(status: TaskStatus | null): boolean {
  return status !== null && ACTIVE_STATUSES.includes(status);
}
