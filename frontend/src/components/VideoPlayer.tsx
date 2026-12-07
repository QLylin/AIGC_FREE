import { mediaUrl } from '../api/client';
import styles from './VideoPlayer.module.css';

export interface VideoPlayerProps {
  src: string | null;
  title?: string;
}

export default function VideoPlayer({ src, title = '生成结果' }: VideoPlayerProps) {
  const url = mediaUrl(src);

  if (!url) {
    return (
      <div className={styles.placeholder} aria-label="成片尚未生成">
        <span className={styles.placeholderText}>成片生成完成后将在此播放</span>
      </div>
    );
  }

  return (
    <div className={styles.player}>
      <video className={styles.video} src={url} controls preload="metadata" aria-label={title} />
      {/* 《人工智能生成合成内容标识办法》要求在视频播放周边的适当位置添加显著提示 */}
      <p className={styles.aiNotice}>本视频由 AI 生成合成，内容仅供参考，请勿作为事实依据。</p>
      <a className={styles.download} href={url} download>
        下载成片
      </a>
    </div>
  );
}
