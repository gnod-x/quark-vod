import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/preact';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ShareProfileSummary } from '../src/pages/cinema/ShareProfile';
import { SourceIdentityPanel } from '../src/pages/cinema/SourceIdentityPanel';
import type { ShareSummary } from '../src/pages/cinema/types';

const { request } = vi.hoisted(() => ({ request: vi.fn() }));
vi.mock('../src/core/http', () => ({ api: request }));
const options = [{ token: 'directory-one', directory: '未知目录', files: 2, bound: false, stale: false }];
const preview = {
  preview_token: 'frozen-preview', title: '合成剧', year: '2026', season: 1, directory: '未知目录',
  files: [{ name: 'E01.mp4', episode: 1, size: 1024 }, { name: 'E02.mp4', episode: 2, size: 1024 }],
  excluded: [], expires_in: 300,
};

beforeEach(() => {
  request.mockReset();
});
afterEach(() => { cleanup(); vi.useRealTimers(); });

describe('source directory identity confirmation', () => {
  it('shows the recommended directory and AI identity mode, directory, and reason', () => {
    const panel = render(<SourceIdentityPanel sourceToken="share-one"
      options={[{ ...options[0], ai_recommended: true }]} disabled={false} onRefresh={() => {}} />);
    expect(screen.getByRole('option', { name: 'AI 建议核对 · 未知目录（2 个文件）' })).toBeTruthy();
    expect(within(screen.getByRole('status')).getByText('AI 建议核对')).toBeTruthy();
    panel.unmount();

    const counts = { '4k': 0, '2k': 0, '1080p': 0, '720p': 0, sd: 0, unknown: 2 };
    const summary: ShareSummary = {
      status: 'ok', quality_counts: counts, scope_quality_counts: counts,
      best_quality: {}, scope_best_quality: {}, matched_best_quality: {}, seasons: [],
      match_count: 0, total_videos: 2, banned_videos: 0, archive_count: 0, subtitle_count: 0,
      dir_count: 1, max_depth_seen: 1, truncated: false, truncation_reason: '', checked_at: 0,
    };
    const view = render(<ShareProfileSummary summary={summary} />);
    expect(screen.queryByRole('status')).toBeNull();
    for (const mode of ['auto', 'hint'] as const) {
      view.rerender(<ShareProfileSummary summary={{ ...summary, ai_identity: {
        mode, matched_dir: '未知目录', confidence: mode === 'auto' ? 0.99 : 0.72, reason: '目录作品名为同一作品',
      } }} />);
      const status = within(screen.getByRole('status'));
      expect(status.getByText(mode === 'auto' ? 'AI 自动识别' : 'AI 建议核对')).toBeTruthy();
      expect(status.queryByText(mode === 'auto' ? 'AI 建议核对' : 'AI 自动识别')).toBeNull();
      expect(status.getByText('目录：未知目录 · 目录作品名为同一作品')).toBeTruthy();
    }
    expect(request).not.toHaveBeenCalled();
  });

  it('requires a frozen preview, saves once, and never sends a cloud save request', async () => {
    const refresh = vi.fn();
    request.mockImplementation(async (path: string) => path.endsWith('/identity-preview')
      ? { code: 0, ...preview } : { code: 0, binding_saved: true });
    render(<SourceIdentityPanel sourceToken="share-one" options={options} disabled={false} onRefresh={refresh} />);
    expect(screen.queryByRole('button', { name: '确认并记住此映射' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '预览分集映射' }));
    fireEvent.click(await screen.findByRole('button', { name: '确认并记住此映射' }));
    await waitFor(() => expect(refresh).toHaveBeenCalledOnce());
    const paths = request.mock.calls.map(call => String(call[0]));
    expect(paths).toEqual(['/api/admin/cinema/identity-preview', '/api/admin/cinema/identity-confirm']);
    expect(JSON.parse(request.mock.calls[1][1].body)).toEqual({ token: 'frozen-preview' });
  });

  it('keeps the preview and shows a conflict without retrying the mutation', async () => {
    const refresh = vi.fn();
    request.mockImplementation(async (path: string) => {
      if (path.endsWith('/identity-preview')) return { code: 0, ...preview };
      throw new Error('目录已变化，请重新预览。');
    });
    render(<SourceIdentityPanel sourceToken="share-one" options={options} disabled={false} onRefresh={refresh} />);
    fireEvent.click(screen.getByRole('button', { name: '预览分集映射' }));
    fireEvent.click(await screen.findByRole('button', { name: '确认并记住此映射' }));
    await screen.findByText('目录已变化，请重新预览。');
    expect(refresh).not.toHaveBeenCalled();
    expect(request).toHaveBeenCalledTimes(2);
    expect(screen.getByText('E01.mp4')).toBeTruthy();
  });

  it('changing the directory invalidates the previous frozen preview', async () => {
    request.mockResolvedValue({ code: 0, ...preview });
    render(<SourceIdentityPanel sourceToken="share-one" options={[...options,
      { ...options[0], token: 'directory-two', directory: '另一目录' }]}
    disabled={false} onRefresh={() => {}} />);
    fireEvent.click(screen.getByRole('button', { name: '预览分集映射' }));
    await screen.findByRole('button', { name: '确认并记住此映射' });
    fireEvent.change(screen.getByLabelText('待确认目录或文件'), { target: { value: 'directory-two' } });
    expect(screen.queryByRole('button', { name: '确认并记住此映射' })).toBeNull();
  });

  it('late unmounted preview cannot refresh or save another selection', async () => {
    let finish!: (value: unknown) => void;
    request.mockReturnValue(new Promise(resolve => { finish = resolve; }));
    const refresh = vi.fn();
    const view = render(<SourceIdentityPanel sourceToken="share-one" options={options} disabled={false} onRefresh={refresh} />);
    fireEvent.click(screen.getByRole('button', { name: '预览分集映射' }));
    view.unmount();
    await act(async () => { finish({ code: 0, ...preview }); });
    expect(refresh).not.toHaveBeenCalled();
    expect(request).toHaveBeenCalledTimes(1);
  });
});
