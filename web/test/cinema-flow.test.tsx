import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/preact';
import CinemaPage from '../src/pages/cinema/CinemaPage';
import { backgroundJob, session } from '../src/state/session';

const { request, confirm } = vi.hoisted(() => ({ request: vi.fn(), confirm: vi.fn() }));
vi.mock('../src/core/http', () => ({ api: request }));
vi.mock('../src/state/dialog', () => ({ confirmDialog: confirm }));
vi.mock('../src/state/workspace', () => ({ maintainWork: vi.fn() }));
const item = { id: 42, title: '流程验证剧集', media_type: 'tv' };
const source = { token: 'synthetic-source', name: '流程验证剧集 S01E01' };
const catalogue = { item, season: 1, seasons: [{ number: 1 }], episodes: [
  { number: 1, name: '第一集', aired: true }, { number: 2, name: '第二集', aired: true },
] };
function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: Error) => void;
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}
function fixture(extra: (path: string, options?: RequestInit) => unknown) {
  request.mockImplementation(async (path: string, options?: RequestInit) => {
    if (path.endsWith('/discovery')) return { saved: [item], watching: [], trending: [] };
    if (path.endsWith('/catalogue')) return catalogue;
    return extra(path, options);
  });
}
async function openWork() {
  render(<CinemaPage />);
  fireEvent.click(await screen.findByRole('button', { name: '流程验证剧集' }));
  await screen.findByRole('button', { name: '第 1 集 第一集' });
}
const count = (suffix: string) => request.mock.calls.filter(([path]) => String(path).endsWith(suffix)).length;
const click = (id: string) => fireEvent.click(document.getElementById(id)!);
beforeEach(() => {
  request.mockReset();
  confirm.mockReset();
  confirm.mockResolvedValue(true);
  session.disconnect();
  backgroundJob.value = null;
  vi.spyOn(HTMLMediaElement.prototype, 'play').mockResolvedValue();
  vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => {});
  vi.spyOn(HTMLMediaElement.prototype, 'load').mockImplementation(() => {});
});

describe('cinema action feedback and isolation', () => {
  it('mixes lazy TMDB posters and deterministic covers while rejecting untrusted image URLs', async () => {
    const poster = 'https://image.tmdb.org/t/p/w500/synthetic.jpg';
    const unsafe = ['https://untrusted.invalid/poster.jpg', `${poster}?token=private`, `${poster}#fragment`,
      'https://image.tmdb.org:443/t/p/w500/synthetic.jpg', 'https://image.tmdb.org/t/p/w500/../synthetic.jpg'];
    request.mockImplementation(async (path: string) => path.endsWith('/discovery') ? {
      saved: [{ ...item, poster, rating: 8.2, year: 2026 },
        { id: 43, title: '午夜列车', media_type: 'movie', year: 2025 },
        ...unsafe.map((poster, index) => ({ id: 44 + index, title: `不可信图像${index}`, media_type: 'movie', poster }))],
      watching: [], trending: [],
    } : catalogue);
    render(<CinemaPage />);
    await screen.findByRole('button', { name: item.title });
    const grid = document.getElementById('cinemaLibraryTable')!;
    expect(grid.getAttribute('role')).toBe('list');
    expect(grid.querySelectorAll('[role="listitem"]')).toHaveLength(7);
    const images = grid.querySelectorAll('img');
    expect(images).toHaveLength(1);
    expect(images[0].getAttribute('src')).toBe(poster);
    expect(images[0].getAttribute('loading')).toBe('lazy');
    expect(images[0].getAttribute('decoding')).toBe('async');
    expect(images[0].getAttribute('referrerpolicy')).toBe('no-referrer');
    expect(grid.querySelectorAll('.cinema-cover-type')).toHaveLength(6);
    expect(grid.textContent).toContain('8.2');
    expect(grid.textContent).not.toContain('暂无海报');
    expect(grid.innerHTML).not.toContain('untrusted.invalid');
    fireEvent.error(images[0]);
    await waitFor(() => expect(grid.querySelectorAll('.cinema-cover-type')).toHaveLength(7));
    expect(grid.querySelectorAll('img')).toHaveLength(0);
    expect(document.querySelectorAll('#cinemaLibraryTabs [role="tab"]')).toHaveLength(4);
  });
  it('keeps one season control and preserves its stable selection contract', async () => {
    fixture(() => ({}));
    await openWork();
    expect(document.querySelectorAll('#cinemaSeason')).toHaveLength(1);
    expect(document.querySelectorAll('.season-pills')).toHaveLength(0);
    expect((document.getElementById('cinemaSeason') as HTMLSelectElement).value).toBe('1');
    expect(document.getElementById('cinemaVariant')).toBeTruthy();
    expect(document.querySelectorAll('#cinemaPoster .cinema-artwork')).toHaveLength(1);
  });
  it('immediately reports search and submission, prevents double submit, then exposes playback', async () => {
    const search = deferred<unknown>(), add = deferred<unknown>();
    fixture(path => {
      if (path.endsWith('/sources')) return search.promise;
      if (path.endsWith('/add')) return add.promise;
      if (path.includes('/job?')) return { state: 'ready', message: '入口读取已核验', play_url: '/play?id=fixture' };
      return {};
    });
    await openWork();
    click('cinemaSmart');
    click('cinemaSmart');
    expect(document.getElementById('cinemaSmart')?.getAttribute('aria-busy')).toBe('true');
    expect(document.getElementById('cinemaPlaybackStatus')?.textContent).toContain('正在检索片源');
    expect(document.querySelectorAll('.cinema-steps li')).toHaveLength(4);
    expect(document.querySelector('.cinema-steps [aria-current="step"]')?.textContent).toContain('检索候选');
    expect(count('/sources')).toBe(1);
    expect(count('/add')).toBe(0);
    search.resolve({ candidates: [source, { ...source, token: 'second' }] });
    await waitFor(() => expect(count('/add')).toBe(1));
    expect(document.getElementById('cinemaPlaybackStatus')?.textContent).toContain('正在提交点播任务');
    expect(document.querySelector('.cinema-steps [aria-current="step"]')?.textContent).toContain('云端转存');
    const sent = request.mock.calls.find(([path]) => String(path).endsWith('/add'))!;
    expect(JSON.parse(sent[1].body)).toEqual({ token: source.token });
    add.resolve({ job: 'ready-flow' });
    await screen.findByText('播放入口已就绪');
    expect(document.querySelector('.cinema-steps [aria-current="step"]')?.textContent).toContain('播放就绪');
    expect((document.getElementById('cinemaPreview') as HTMLButtonElement).hidden).toBe(false);
    expect(document.getElementById('cinemaPlayer')?.getAttribute('src')).toBeNull();
  });
  it('does not submit when there are no candidates and allows a fresh lookup', async () => {
    fixture(path => path.endsWith('/sources') ? { candidates: [] } : {});
    await openWork();
    click('cinemaSmart');
    await screen.findByText(/暂未找到候选片源/);
    expect(count('/add')).toBe(0);
    expect((document.getElementById('cinemaSmart') as HTMLButtonElement).disabled).toBe(false);
    click('cinemaSourcesButton');
    await waitFor(() => expect(count('/sources')).toBe(2));
  });
  it('separates a found share from a package with no matching episode file', async () => {
    fixture(path => {
      if (path.endsWith('/sources')) return { candidates: [source] };
      if (path.endsWith('/files')) return { files: [] };
      return {};
    });
    await openWork();
    click('cinemaSourcesButton');
    await screen.findByText('尚未检查');
    fireEvent.click(await screen.findByRole('button', { name: '检查包内文件' }));
    await screen.findByText('未找到当前集文件');
    expect((screen.getByRole('button', { name: '点播此源' }) as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByText(/分享目录已读取，但没有找到符合当前作品和季集的文件/)).toBeTruthy();
    expect(document.getElementById('cinemaSourceMessage')?.textContent).not.toContain('正在读取分享包');
  });
  it('shows source or submission failures and releases the action gate', async () => {
    let failSearch = true;
    fixture(path => {
      if (path.endsWith('/sources')) {
        if (failSearch) throw new Error('搜索节点暂不可用');
        return { candidates: [source] };
      }
      if (path.endsWith('/add')) throw new Error('提交结果需要核实，请查看转存记录');
      return {};
    });
    await openWork();
    click('cinemaSmart');
    await screen.findByText('搜索节点暂不可用');
    expect(count('/add')).toBe(0);
    failSearch = false;
    click('cinemaSmart');
    await screen.findByText('提交结果需要核实，请查看转存记录');
    expect(count('/add')).toBe(1);
    expect((document.getElementById('cinemaTask') as HTMLElement).hidden).toBe(true);
    expect((document.getElementById('cinemaSmart') as HTMLButtonElement).disabled).toBe(false);
  });
  it('keeps a new episode operation busy when an old search completes late', async () => {
    const first = deferred<unknown>(), second = deferred<unknown>();
    let searches = 0;
    fixture(path => {
      if (path.endsWith('/sources')) return ++searches === 1 ? first.promise : second.promise;
      return {};
    });
    await openWork();
    click('cinemaSmart');
    fireEvent.click(screen.getByRole('button', { name: '第 2 集 第二集' }));
    click('cinemaSmart');
    first.resolve({ candidates: [source] });
    await new Promise(resolve => setTimeout(resolve, 0));
    expect(count('/add')).toBe(0);
    expect(document.getElementById('cinemaSmart')?.getAttribute('aria-busy')).toBe('true');
    second.resolve({ candidates: [] });
    await screen.findByText(/暂未找到候选片源/);
    expect((document.getElementById('cinemaSmart') as HTMLButtonElement).disabled).toBe(false);
  });
  it('retains the last server state on a poll error and recovers with refresh', async () => {
    let failPoll = true;
    fixture(path => {
      if (path.endsWith('/sources')) return { candidates: [source] };
      if (path.endsWith('/add')) return { job: 'poll-flow', msg: '任务已排队' };
      if (path.includes('/job?')) {
        if (failPoll) throw new Error('状态连接中断');
        return { state: 'preserved', message: '原入口保持原样', play_url: '/play?id=fixture' };
      }
      return {};
    });
    await openWork();
    click('cinemaSmart');
    await screen.findByText(/状态连接中断；任务结果尚未更新/);
    expect(document.getElementById('cinemaTaskMessage')?.textContent).toContain('任务已排队');
    expect(document.getElementById('cinemaPlaybackStatus')?.textContent).not.toContain('点播未完成');
    failPoll = false;
    click('cinemaRetryStatus');
    await screen.findByText('保留原有播放入口');
    expect(document.getElementById('cinemaPlaybackStatus')?.textContent).toContain('没有重新验证入口可读性');
    expect(document.getElementById('cinemaPlaybackStatus')?.textContent).not.toContain('播放入口已就绪');
    expect(document.querySelectorAll('.cinema-steps .is-complete')).toHaveLength(0);
    expect(document.querySelector('.cinema-steps [aria-current="step"]')).toBeNull();
  });
  it('copies the advertised share without starting a transfer or exposing the source token', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
    const share = 'https://pan.quark.cn/s/synthetic';
    fixture(path => path.endsWith('/sources') ? {
      candidates: [{ ...source, share_url: share, sources: ['合成节点'], quality: { level: '4k' } }],
    } : {});
    await openWork();
    click('cinemaSourcesButton');
    await screen.findByText('合成节点');
    const more = document.querySelector<HTMLDetailsElement>('#cinemaSources .source-more')!;
    more.open = true;
    fireEvent.click(screen.getByRole('button', { name: '复制链接' }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(share));
    expect(count('/add')).toBe(0);
    expect(document.documentElement.outerHTML).not.toContain(source.token);
  });
  it('cancelled replacement performs no write', async () => {
    fixture(path => path.endsWith('/sources') ? { candidates: [source] } : {});
    confirm.mockResolvedValue(false);
    await openWork();
    click('cinemaSourcesButton');
    fireEvent.click(await screen.findByRole('button', { name: '换用此源' }));
    click('cinemaReplace');
    await waitFor(() => expect(confirm).toHaveBeenCalledOnce());
    await waitFor(() => expect((document.getElementById('cinemaReplace') as HTMLButtonElement).disabled).toBe(false));
    expect(count('/replace')).toBe(0);
  });
  it('reports clipboard refusal instead of claiming success', async () => {
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: {
      writeText: vi.fn().mockRejectedValue(new Error('浏览器拒绝复制')),
    } });
    fixture(path => path.includes('/raw-search?') ? { items: [{ name: '合成分享', share_url: 'https://pan.quark.cn/s/synthetic' }] } : {});
    render(<CinemaPage />);
    await screen.findByRole('button', { name: '流程验证剧集' });
    fireEvent.input(document.getElementById('cinemaKeyword')!, { target: { value: '合成分享' } });
    click('cinemaRawSearch');
    fireEvent.click(await screen.findByRole('button', { name: '复制链接' }));
    await screen.findByText('浏览器拒绝复制');
    expect(screen.queryByText('已复制分享链接。')).toBeNull();
  });
});
