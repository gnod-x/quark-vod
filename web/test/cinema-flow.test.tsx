import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/preact';
import CinemaPage from '../src/pages/cinema/CinemaPage';
import { getQualityBadge } from '../src/pages/cinema/quality';
import type { QualityHint, Source } from '../src/pages/cinema/types';
import { ToastRegion } from '../src/components/ToastRegion';
import { ConfirmDialog } from '../src/components/ConfirmDialog';
import { cancelDialogs, confirmDialog as mockedConfirm } from '../src/state/dialog';
import { clearNotifications, notices } from '../src/state/feedback';
import { backgroundJob, session } from '../src/state/session';

const { request, confirm } = vi.hoisted(() => ({ request: vi.fn(), confirm: vi.fn() }));
vi.mock('../src/core/http', () => ({ api: request }));
vi.mock('../src/state/dialog', async importOriginal => ({
  ...await importOriginal<typeof import('../src/state/dialog')>(), confirmDialog: confirm,
}));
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
const qualityCases: Array<{ quality?: QualityHint; text: string; title: string; tone: '4k' | 'hd' | 'unknown' }> = [
  { quality: { level: '4k', label: '4K 标注·待实测' }, text: '4K', title: '4K 标注·待实测', tone: '4k' },
  { quality: { level: '4K' }, text: '4K', title: '4K 标注·待实测', tone: '4k' },
  { quality: { level: 'hd', label: '1080p 标注' }, text: '1080P', title: '1080p 标注', tone: 'hd' },
  { quality: { level: 'hd', label: '720p 标注' }, text: '720P', title: '720p 标注', tone: 'hd' },
  { quality: { level: 'hd', label: '2160×1080 标注' }, text: '2160×1080', title: '2160×1080 标注', tone: 'hd' },
  { quality: { level: 'hd' }, text: 'HD', title: 'HD', tone: 'hd' },
  { quality: { level: 'unknown', label: '分辨率未标注' }, text: '未标注', title: '分辨率未标注', tone: 'unknown' },
  { text: '未标注', title: '分辨率未标注', tone: 'unknown' },
  { quality: { level: '   ', label: '   ' }, text: '未标注', title: '分辨率未标注', tone: 'unknown' },
  { quality: { level: ' 4K ', label: ' 4K 标注·待实测 ' }, text: '4K', title: '4K 标注·待实测', tone: '4k' },
  { quality: { level: '4k', label: '   ' }, text: '4K', title: '4K 标注·待实测', tone: '4k' },
  { quality: { level: ' hd ', label: '   ' }, text: 'HD', title: 'HD', tone: 'hd' },
  { quality: { level: ' unknown ', label: '   ' }, text: '未标注', title: '分辨率未标注', tone: 'unknown' },
  { quality: { level: ' hd ', label: ' 1080p 标注 ' }, text: '1080P', title: '1080p 标注', tone: 'hd' },
];
function expectQualityChips(root: Element, fullLabel = false) {
  const chips = root.querySelectorAll('.quality-chip');
  expect(chips).toHaveLength(qualityCases.length);
  qualityCases.forEach((entry, index) => {
    expect(chips[index].textContent).toBe(fullLabel ? entry.quality?.label?.trim() || entry.text : entry.text);
    expect(chips[index].getAttribute('title')).toBe(entry.title);
    expect(chips[index].className).toBe('chip quality-chip' + (entry.tone === '4k' ? '' : ` quality-chip-${entry.tone}`));
  });
}
beforeEach(() => {
  clearNotifications();
  cancelDialogs();
  request.mockReset();
  confirm.mockReset();
  confirm.mockResolvedValue(true);
  session.disconnect();
  backgroundJob.value = null;
  vi.spyOn(HTMLMediaElement.prototype, 'play').mockResolvedValue();
  vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => {});
  vi.spyOn(HTMLMediaElement.prototype, 'load').mockImplementation(() => {});
});

describe('cinema quality badges', () => {
  it.each(qualityCases)('resolves $text with $title', ({ quality, text, title, tone }) => {
    expect(getQualityBadge(quality)).toEqual({ text, title, tone });
  });
  it.each([
    ['2160 i 标注', '2160I'], ['1080 P 标注', '1080P'], ['576p 标注', '576P'], ['480p 标注', '480P'],
    ['1920 x 1080 标注', '1920×1080'], ['1920X1080 标注', '1920×1080'],
    ['1920×1080 / 720p 标注', '720P'],
    ['1480p / 720p 标注', '720P'], ['123456x1080 / 1920×1080 标注', '1920×1080'],
  ])('extracts %s as %s', (label, text) => {
    expect(getQualityBadge({ level: 'HD', label })).toEqual({ text, title: label, tone: 'hd' });
  });
  it.each(['1480p', '1080px', '720pixel', '123456x1080', '1920x108000', '123456×108000'])(
    'does not extract resolution or dimensions from invalid substring %s', label => {
      expect(getQualityBadge({ level: 'hd', label })).toEqual({ text: 'HD', title: label, tone: 'hd' });
    },
  );
  it('uses explicit levels as fallback and preserves backend evidence labels', () => {
    expect(getQualityBadge({ level: '1080p' })).toEqual({ text: '1080P', title: '1080P', tone: 'hd' });
    expect(getQualityBadge({ level: 'hd', label: '高清标注' })).toEqual({ text: 'HD', title: '高清标注', tone: 'hd' });
    const label = '分享标注 4K·文件未标注';
    expect(getQualityBadge({ level: '4k', label, evidence: 'share', verified: false })).toEqual({ text: '4K', title: label, tone: '4k' });
  });
  it.each([
    undefined, {}, { level: '' }, { level: '   ', label: '   ' }, { level: ' unknown ' },
    { level: 'unknown' }, { level: 'UNKNOWN', label: '分享标注 4K·文件未标注' },
  ])(
    'omits unknown saved-file quality for %j', quality => {
      expect(getQualityBadge(quality, true)).toBeNull();
      expect(getQualityBadge(quality)?.text).toBe('未标注');
      expect(getQualityBadge(quality)?.title).toBe(quality?.label?.trim() || '分辨率未标注');
    },
  );
  it('keeps explicit quality on saved files', () => {
    expect(getQualityBadge({ level: '4K' }, true)?.text).toBe('4K');
    expect(getQualityBadge({ level: 'hd', label: '720p 标注' }, true)?.text).toBe('720P');
  });
  it('renders concrete source and expanded-file quality while keeping saved badges', async () => {
    const rows: Source[] = qualityCases.map(({ quality }, index) => ({ ...source, token: `quality-${index}`, quality }));
    const saved: Source[] = [undefined, { level: 'unknown' }].map((quality, index) => ({
      ...source, token: `saved-${index}`, name: `已存文件${index}`, reuse_saved: true, quality,
    }));
    fixture(path => {
      if (path.endsWith('/sources')) return { candidates: [...rows, ...saved] };
      if (path.endsWith('/files')) return { files: [...rows, ...saved] };
      return {};
    });
    await openWork();
    click('cinemaSourcesButton');
    await screen.findByText('已存文件0');
    const table = document.getElementById('cinemaSourcesTable')!;
    expectQualityChips(table);
    for (const row of Array.from(table.querySelectorAll('tr')).slice(-2)) {
      expect(row.querySelector('.quality-chip')).toBeNull();
      expect(row.querySelector('.done')?.textContent).toBe('已保存');
      expect(row.textContent).not.toContain('未标注');
    }
    fireEvent.click(screen.getAllByRole('button', { name: '检查包内文件' })[0]);
    await waitFor(() => expect(document.querySelectorAll('#cinemaFilesTable > tr')).toHaveLength(rows.length + saved.length));
    expectQualityChips(document.querySelector('#cinemaFiles #cinemaFilesTable')!);
    expect(document.querySelectorAll('#cinemaFiles .done')).toHaveLength(2);
  });
  it('renders full raw-search labels with shared tones and fallback quality', async () => {
    fixture(path => path.includes('/raw-search?') ? {
      items: qualityCases.map(({ quality }, index) => ({ name: `直搜分享${index}`, share_url: `https://pan.quark.cn/s/raw${index}`, quality })),
    } : {});
    render(<CinemaPage />);
    await screen.findByRole('button', { name: item.title });
    fireEvent.input(document.getElementById('cinemaKeyword')!, { target: { value: '直搜分享' } });
    click('cinemaRawSearch');
    await screen.findByText('直搜分享0');
    expectQualityChips(document.getElementById('cinemaRawTable')!, true);
  });
});

describe('cinema business dialogs', () => {
  it('opens inspection immediately, preserves its badge on close, and closes on file playback', async () => {
    const inspection = deferred<unknown>();
    fixture(path => {
      if (path.endsWith('/sources')) return { candidates: [source] };
      if (path.endsWith('/files')) return inspection.promise;
      if (path.endsWith('/add')) return { job: 'file-dialog-flow' };
      return {};
    });
    await openWork();
    click('cinemaSourcesButton');
    const trigger = await screen.findByRole('button', { name: '检查包内文件' });
    trigger.focus();
    fireEvent.click(trigger);
    const dialog = document.getElementById('cinemaFiles')!;
    expect(dialog.tagName).toBe('DIALOG');
    expect(dialog.hasAttribute('open')).toBe(true);
    expect(dialog.textContent).toContain('正在打开分享并核对当前作品、季集和版本');
    click('cinemaFilesClose');
    expect(document.getElementById('cinemaFiles')).toBeNull();
    inspection.resolve({ files: [{ ...source, token: 'file-token', name: '精确文件.mkv' }] });
    await waitFor(() => expect(document.getElementById('cinemaSources')?.textContent).toContain('找到 1 个文件'));
    expect(document.getElementById('cinemaFiles')).toBeNull();
    await waitFor(() => expect(document.activeElement).toBe(trigger));
    fireEvent.click(trigger);
    await screen.findByText('精确文件.mkv');
    fireEvent.click(document.querySelector<HTMLButtonElement>('#cinemaFileList .source-play')!);
    await waitFor(() => expect(count('/add')).toBe(1));
    expect(document.getElementById('cinemaFiles')).toBeNull();
    expect(notices.value.some(item => item.message.includes('已提交点播任务'))).toBe(true);
  });
  it('keeps replacement after dangerous cancellation and closes only after confirmed submission', async () => {
    const actual = await vi.importActual<typeof import('../src/state/dialog')>('../src/state/dialog');
    confirm.mockImplementation(actual.confirmDialog);
    fixture(path => {
      if (path.endsWith('/sources')) return { candidates: [source] };
      if (path.endsWith('/replace')) return { job: 'replacement-flow' };
      return {};
    });
    await openWork();
    render(<ConfirmDialog />);
    click('cinemaSourcesButton');
    fireEvent.click(await screen.findByRole('button', { name: '换用此源' }));
    expect(document.getElementById('cinemaReplacement')?.hasAttribute('open')).toBe(true);
    fireEvent.change(document.getElementById('cinemaReason')!, { target: { value: 'wrong_audio' } });
    click('cinemaReplace');
    await waitFor(() => expect(document.getElementById('confirmDialog')?.hasAttribute('open')).toBe(true));
    expect(document.getElementById('confirmDialog')?.textContent).toContain('音轨不符');
    click('confirmDialogCancel');
    await waitFor(() => expect((document.getElementById('cinemaReplace') as HTMLButtonElement).disabled).toBe(false));
    expect(document.getElementById('cinemaReplacement')?.hasAttribute('open')).toBe(true);
    await waitFor(() => expect(document.activeElement?.id).toBe('cinemaReplace'));
    expect(count('/replace')).toBe(0);
    click('cinemaReplace');
    await waitFor(() => expect(document.getElementById('confirmDialog')?.hasAttribute('open')).toBe(true));
    click('confirmDialogAccept');
    await waitFor(() => expect(count('/replace')).toBe(1));
    await waitFor(() => expect(document.getElementById('cinemaReplacement')).toBeNull());
    expect(JSON.parse(request.mock.calls.find(([path]) => String(path).endsWith('/replace'))![1].body).reason).toBe('wrong_audio');
    expect(mockedConfirm).toHaveBeenCalledTimes(2);
  });
  it.each([true, false])('copies over HTTP with textarea fallback, success=%s', async success => {
    render(<ToastRegion />);
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: undefined });
    Object.defineProperty(document, 'execCommand', { configurable: true, value: vi.fn(() => {
      const textarea = document.querySelector<HTMLTextAreaElement>('textarea.sr-only')!;
      expect(textarea.value).toBe('https://pan.quark.cn/s/synthetic');
      expect(textarea.hasAttribute('style')).toBe(false);
      return success;
    }) });
    fixture(path => path.endsWith('/sources') ? { candidates: [{ ...source, share_url: 'https://pan.quark.cn/s/synthetic' }] } : {});
    await openWork();
    click('cinemaSourcesButton');
    fireEvent.click(await screen.findByRole('button', { name: '复制链接' }));
    await waitFor(() => expect(notices.value.some(item => item.tone === (success ? 'success' : 'error'))).toBe(true));
    expect(notices.value.at(-1)?.message).toContain(success ? '已复制' : '复制失败');
    expect(document.getElementById('notice')?.textContent).toContain(success ? '已复制' : '复制失败');
    if (!success) expect(document.getElementById('cinemaMessage')?.textContent).toContain('复制失败');
    expect(document.querySelector('textarea.sr-only')).toBeNull();
    expect(count('/add')).toBe(0);
  });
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
    click('cinemaFilesClose');
    expect(document.getElementById('cinemaSources')?.textContent).toContain('没有匹配文件');
    expect(document.getElementById('cinemaFiles')).toBeNull();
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
  it('closing inspection dialog does not re-scroll for an existing job', async () => {
    fixture(path => path.endsWith('/sources') ? { candidates: [source] }
      : path.endsWith('/add') ? { job: 'job-existing', msg: '已提交' }
        : path.includes('/job?') ? { state: 'failed', message: '入库或转存暂时失败' }
          : path.endsWith('/files') ? { files: [{ ...source, token: 'file-1', name: '第一集.mkv' }] } : {});
    await openWork();
    click('cinemaSourcesButton');
    const play = await screen.findByRole('button', { name: '点播此源' });
    const status = document.getElementById('cinemaPlaybackStatus')!;
    const scrollIntoView = vi.fn();
    status.scrollIntoView = scrollIntoView;
    status.getBoundingClientRect = () => ({ top: -200, bottom: -40, left: 0, right: 390, width: 390, height: 160, x: 0, y: -200, toJSON: () => ({}) });
    fireEvent.click(play);
    await waitFor(() => expect(scrollIntoView).toHaveBeenCalledTimes(1));
    await screen.findByText('入库或转存暂时失败');
    fireEvent.click(screen.getByRole('button', { name: '检查包内文件' }));
    await screen.findByText('第一集.mkv');
    fireEvent.click(document.getElementById('cinemaFilesClose')!);
    await waitFor(() => expect(document.getElementById('cinemaFiles')).toBeNull());
    expect(scrollIntoView).toHaveBeenCalledTimes(1);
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
