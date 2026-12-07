import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';

import TaskForm from './TaskForm';

describe('TaskForm', () => {
  it('主题为空时提示错误且不提交', async () => {
    const onSubmit = vi.fn();
    const user = userEvent.setup();

    render(<TaskForm onSubmit={onSubmit} submitting={false} />);
    await user.click(screen.getByRole('button', { name: '开始生成' }));

    expect(screen.getByRole('alert')).toHaveTextContent('请输入视频主题');
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it('提交时去除首尾空格并带上全部字段', async () => {
    const onSubmit = vi.fn();
    const user = userEvent.setup();

    render(<TaskForm onSubmit={onSubmit} submitting={false} />);
    await user.type(screen.getByLabelText('视频主题'), '  一只猫在赛博城市里漫步  ');
    await user.selectOptions(screen.getByLabelText('画幅'), '9:16');
    await user.click(screen.getByRole('button', { name: '开始生成' }));

    expect(onSubmit).toHaveBeenCalledTimes(1);
    expect(onSubmit).toHaveBeenCalledWith({
      topic: '一只猫在赛博城市里漫步',
      style: 'cinematic',
      scene_count: 5,
      aspect_ratio: '9:16',
      voice: 'zh-CN-XiaoxiaoNeural',
    });
  });

  it('提交中禁用控件', () => {
    render(<TaskForm onSubmit={vi.fn()} submitting />);

    expect(screen.getByRole('button', { name: '提交中…' })).toBeDisabled();
    expect(screen.getByLabelText('视频主题')).toBeDisabled();
  });
});
