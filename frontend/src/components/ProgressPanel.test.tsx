import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';

import ProgressPanel from './ProgressPanel';

describe('ProgressPanel', () => {
  it('渲染五个阶段并高亮当前阶段', () => {
    render(
      <ProgressPanel
        status="generating_videos"
        stage="video"
        progress={0.5}
        message="分镜 2/4 生视频完成"
      />,
    );

    expect(screen.getAllByRole('listitem')).toHaveLength(5);
    expect(screen.getByText('生视频')).toBeInTheDocument();
    expect(screen.getByRole('listitem', { current: 'step' })).toHaveTextContent('生视频');
    expect(screen.getByRole('progressbar')).toHaveAttribute('aria-valuenow', '50');
    expect(screen.getByText('分镜 2/4 生视频完成')).toBeInTheDocument();
  });

  it('完成态时所有阶段标记为完成', () => {
    render(<ProgressPanel status="completed" stage="done" progress={1} message="生成完成" />);

    const steps = screen.getAllByRole('listitem');
    expect(steps).toHaveLength(5);
    expect(screen.queryByRole('listitem', { current: 'step' })).toBeNull();
    expect(screen.getByRole('progressbar')).toHaveAttribute('aria-valuenow', '100');
  });

  it('失败态显示错误并触发重试', async () => {
    const onRetry = vi.fn();
    const user = userEvent.setup();

    render(
      <ProgressPanel
        status="failed"
        stage="error"
        progress={0}
        message=""
        error="生图服务超时"
        onRetry={onRetry}
      />,
    );

    expect(screen.getByRole('alert')).toHaveTextContent('生图服务超时');
    await user.click(screen.getByRole('button', { name: '重试' }));
    expect(onRetry).toHaveBeenCalledTimes(1);
  });

  it('进行中显示取消按钮', async () => {
    const onCancel = vi.fn();
    const user = userEvent.setup();

    render(
      <ProgressPanel
        status="scripting"
        stage="script"
        progress={0.05}
        message="正在拆分镜"
        onCancel={onCancel}
      />,
    );

    await user.click(screen.getByRole('button', { name: '取消任务' }));
    expect(onCancel).toHaveBeenCalledTimes(1);
  });
});
