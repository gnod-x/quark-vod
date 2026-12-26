import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, renderHook, screen, waitFor, within } from '@testing-library/preact';
import CinemaPage from '../src/pages/cinema/CinemaPage';
import { useCinema } from '../src/pages/cinema/useCinema';
import { formatDuration, formatQualityCounts, formatSeasons, getQualityBadge } from '../src/pages/cinema/quality';
import type { InspectionState, QualityCounts, QualityHint, ShareSummary, Source, TreeDirGroup } from '../src/pages/cinema/types';
import { ToastRegion } from '../src/components/ToastRegion';
import { ConfirmDialog } from '../src/components/ConfirmDialog';
import { cancelDialogs, confirmDialog as mockedConfirm } from '../src/state/dialog';
import { clearNotifications, notices } from '../src/state/feedback';
import { backgroundJob, session } from '../src/state/session';
import { adminAttentionCount, playbackDock } from '../src/state/workspace';
import { cinemaVisit, resetCinemaHistory } from '../src/state/cinemaHistory';
import { startRouter, stopRouter, visitCinema } from '../src/state/router';

const { request, confirm } = vi.hoisted(() => ({ request: vi.fn(), confirm: vi.fn() }));
vi.mock('../src/core/http', () => ({ api: request }));
vi.mock('../src/state/dialog', async importOriginal => ({
  ...await importOriginal<typeof import('../src/state/dialog')>(), confirmDialog: confirm,
}));
vi.mock('../src/state/workspace', async importOriginal => ({
  ...await importOriginal<typeof import('../src/state/workspace')>(),
  maintainWork: vi.fn(),
}));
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
function fixture(extra: (path: string, options?: RequestInit) => unknown,
  getCatalogue: (body: { season?: number; variant: string }) => unknown = () => catalogue) {
  request.mockImplementation(async (path: string, options?: RequestInit) => {
    if (path.endsWith('/discovery')) return { saved: [item], watching: [], trending: [] };
    if (path.endsWith('/catalogue')) return getCatalogue(JSON.parse(String(options?.body)));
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
afterEach(stopRouter);

beforeEach(async () => {
  clearNotifications();
  cancelDialogs();
  request.mockReset();
  confirm.mockReset();
  confirm.mockResolvedValue(true);
  session.disconnect();
  backgroundJob.value = null;
  resetCinemaHistory();
  window.history.replaceState(null, '', '#cinema');
  await startRouter();
  adminAttentionCount.value = 0;
  vi.spyOn(HTMLMediaElement.prototype, 'play').mockResolvedValue();
  vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => {});
  vi.spyOn(HTMLMediaElement.prototype, 'load').mockImplementation(() => {});
});

describe('cinema collections', () => {
  it('opens a confirmed saved file without inspecting or deep searching', async () => {
    fixture(path => path.endsWith('/sources') ? {
      candidates: [{ ...source, reuse_saved: true }], can_deep_search: true, batch_inspect_available: false,
    } : { job: 'saved-task', state: 'ready' });
    await openWork();
    click('cinemaSmart');
    await waitFor(() => expect(count('/add')).toBe(1));
    expect(count('/sources')).toBe(1);
    expect(count('/inspect-batch')).toBe(0);
    expect(count('/replace')).toBe(0);
  });

  it('keeps replacement manual when a saved file cannot be confirmed', async () => {
    fixture(() => ({ candidates: [source], saved_unconfirmed: true, can_deep_search: true }));
    await openWork();
    click('cinemaSmart');
    await screen.findByText(/无法确认已转存文件，已重新查源/);
    expect(screen.getByText('换用此源')).toBeTruthy();
    expect(count('/sources')).toBe(1);
    expect(count('/add') + count('/replace')).toBe(0);
  });

  it('prefers saved files only on the initial smart request, never on manual or deep search', async () => {
    const bodies: Record<string, unknown>[] = [];
    fixture((path, options) => {
      if (path.endsWith('/sources')) bodies.push(JSON.parse(String(options?.body)));
      return { candidates: [], can_deep_search: true };
    });
    await openWork();
    click('cinemaSourcesButton');
    await waitFor(() => expect(document.getElementById('cinemaSmart')!.hasAttribute('disabled')).toBe(false));
    click('cinemaSmart');
    await waitFor(() => expect(bodies).toHaveLength(3));
    expect(bodies[0]).not.toHaveProperty('prefer_saved');
    expect(bodies[1].prefer_saved).toBe(true);
    expect(bodies[2].deep).toBe(true);
    expect(bodies[2]).not.toHaveProperty('prefer_saved');
  });

  it('retains the home catalogue during silent refresh and keeps only watched seasons in following', async () => {
    const next = deferred<unknown>();
    const saved = { ...item, id: 88, title: '仅转存' };
    const watched = { ...item, season: 1 };
    request.mockImplementation((path: string) => {
      if (path.endsWith('/discovery')) return count('/discovery') === 1
        ? { saved: [saved], watching: [], trending: [item] } : next.promise;
      if (path.endsWith('/catalogue')) return { ...catalogue, subscribed: false };
      return { code: 0 };
    });
    await openWork();
    click('cinemaSubscribe');
    await screen.findByRole('button', { name: '取消追更' });
    expect(screen.getByText('已订阅')).toBeTruthy();
    await act(async () => { await visitCinema({ section: 'today' }); });
    expect(screen.getByRole('button', { name: saved.title })).toBeTruthy();
    next.resolve({ saved: [saved], watching: [watched, watched, { ...watched, season: 2 }], trending: [] });
    await screen.findByRole('button', { name: /流程验证剧集 第 2 季/ });
    await act(async () => { await visitCinema({ section: 'following' }); });
    expect(screen.getAllByRole('button', { name: /查看季集/ })).toHaveLength(2);
    expect(screen.queryByText(saved.title)).toBeNull();
  });

  it('cancels one watched season, refreshes without clearing discovery and sends no follow field', async () => {
    fixture(() => ({ code: 0 }), () => ({ ...catalogue, subscribed: true }));
    await openWork();
    click('cinemaUnsubscribe');
    await screen.findByRole('button', { name: '加入追更' });
    expect(count('/discovery')).toBe(2);
    const [, options] = request.mock.calls.find(([path]) => path.endsWith('/unsubscribe'))!;
    const body = JSON.parse(options.body);
    expect(body).toMatchObject({ id: 42, season: 1, media_type: 'tv' });
    expect(body).not.toHaveProperty('follow');
  });

  it('paginates local results and ignores a slow previous filter', async () => {
    const slow = deferred<unknown>();
    const queries: URLSearchParams[] = [];
    fixture(path => {
      const query = new URL(path, 'http://localhost').searchParams;
      queries.push(query);
      if (query.get('q') === '慢') return slow.promise;
      const offset = Number(query.get('offset'));
      return { items: [{ ...item, id: offset + 10, title: '本地' + offset }],
        total: 2, offset, limit: 60, has_more: offset === 0 };
    });
    await visitCinema({ section: 'library' });
    render(<CinemaPage />);
    await screen.findByText('已显示 1 / 共 2 部作品');
    fireEvent.click(screen.getByRole('button', { name: '加载更多' }));
    await screen.findByText('已显示 2 / 共 2 部作品');
    expect(queries[1].get('offset')).toBe('1');
    expect(screen.queryByRole('button', { name: '加载更多' })).toBeNull();
    const input = document.getElementById('cinemaLocalFilter')!;
    fireEvent.input(input, { target: { value: '慢' } });
    await waitFor(() => expect(queries.at(-1)?.get('q')).toBe('慢'));
    fireEvent.input(input, { target: { value: '快' } });
    click('cinemaTab-tv');
    fireEvent.change(screen.getByLabelText('排序方式'), { target: { value: 'year' } });
    fireEvent.click(screen.getByRole('button', { name: '仅看已转存' }));
    await screen.findByText('已显示 1 / 共 2 部作品');
    expect(Object.fromEntries(queries.at(-1)!)).toMatchObject({
      q: '快', category: 'tv', saved_only: '1', sort: 'year', offset: '0',
    });
    expect(queries.filter(query => query.get('q') === '快')).toHaveLength(1);
    await act(async () => slow.resolve({ items: [], offset: 0, total: 0, has_more: false }));
    expect(screen.getByRole('button', { name: '本地0' })).toBeTruthy();
  });
});

describe('variety programming', () => {
  it('retains a local segment on another version and selects the latest aired main segment on a new season', async () => {
    fixture(() => ({}), ({ season = 1, variant }) => ({
      ...catalogue, season, seasons: [{ number: 1 }, { number: 2 }],
      programme: { subscribed: false, follow: 'main', status: 'ok', pending: [] },
      episodes: [
        { number: 1, issue: 1, part: '上', name: '第一集', kind: 'main', aired: true, local: true },
        { number: 2, issue: 1, part: '下', kind: 'main', aired: true },
        { number: 3, issue: 1, kind: 'bonus', aired: true },
        { number: 4, issue: 2, kind: 'main', aired: false },
      ].filter(ep => !ep.local || variant !== 'remux'),
    }));
    render(<CinemaPage />);
    fireEvent.click(await screen.findByRole('button', { name: item.title }));
    const upper = () => screen.getByRole('button', { name: /第1期上/ });
    const lower = () => screen.getByRole('button', { name: /第1期下/ });
    await waitFor(() => expect(lower().getAttribute('aria-pressed')).toBe('true'));
    fireEvent.click(upper());
    fireEvent.change(document.getElementById('cinemaVariant')!, { target: { value: 'hdr' } });
    await waitFor(() => expect(upper().getAttribute('aria-pressed')).toBe('true'));
    fireEvent.change(document.getElementById('cinemaSeason')!, { target: { value: '2' } });
    await waitFor(() => expect(lower().getAttribute('aria-pressed')).toBe('true'));
    fireEvent.click(upper());
    fireEvent.change(document.getElementById('cinemaVariant')!, { target: { value: 'remux' } });
    await screen.findByText('当前版本暂无第 1 集，已切换到第 2 集');
    expect(lower().getAttribute('aria-pressed')).toBe('true');
  });

  it('keeps verified season, groups parts by issue and submits only the correct action fields', async () => {
    const variety = { ...item, title: '旅行节目', variety: true, season: 2 };
    const received: Record<string, unknown>[] = [];
    request.mockImplementation(async (path: string, options?: RequestInit) => {
      if (path.endsWith('/discovery')) return { saved: [variety], watching: [], trending: [] };
      received.push(JSON.parse(String(options?.body)));
      if (path.endsWith('/catalogue')) return {
        item: variety, season: 2, seasons: [{ number: 2 }],
        programme: { subscribed: false, follow: 'main', status: 'ok', pending: [
          { kind: 'main', issue: 10, part: '上', air_date: '2025-12-16' },
          { kind: 'behind', label: '拍摄日记', air_date: '2025-12-15' },
        ] },
        episodes: [
          { number: 17, issue: 9, kind: 'main', part: '上', aired: true, local: true, saved: true },
          { number: 18, issue: 9, kind: 'main', part: '下', aired: true },
          { number: 19, issue: 9, kind: 'bonus', aired: true },
        ],
      };
      if (path.endsWith('/subscribe')) return { code: 0, msg: '已追更' };
      return { candidates: [], partial: false };
    });
    render(<CinemaPage />);
    fireEvent.click(await screen.findByRole('button', { name: '旅行节目 第 2 季' }));
    const upper = await screen.findByRole('button', { name: /第9期上/ });
    expect(received[0]).toMatchObject({ id: 42, season: 2, episode: 0 });
    expect(screen.getByRole('button', { name: /第9期下/ }).getAttribute('aria-pressed')).toBe('true');
    expect(screen.queryByRole('button', { name: /第10期/ })).toBeNull();
    expect(screen.getByText(/网盘已发现/)).toBeTruthy();
    expect(document.querySelectorAll('#cinemaEpisodes details')).toHaveLength(1);
    fireEvent.click(upper);
    fireEvent.change(screen.getByLabelText('追更范围'), { target: { value: 'bonus' } });
    click('cinemaSubscribe');
    expect(upper.hasAttribute('disabled')).toBe(true);
    await screen.findByText('已追更');
    expect(screen.getByRole('button', { name: '更新追更' })).toBeTruthy();
    expect(screen.getByRole('button', { name: '取消追更' })).toBeTruthy();
    expect(upper.hasAttribute('disabled')).toBe(false);
    expect(received[1]).toMatchObject({ episode: 17, season: 2, follow: 'bonus' });
    fireEvent.click(screen.getByText('检查新一期'));
    await waitFor(() => expect(received[2]).toMatchObject({ season: 2, episode: 0, refresh_variety: true }));
    await waitFor(() => expect(screen.getByRole('button', { name: /第9期上/ }).getAttribute('aria-pressed')).toBe('true'));
    click('cinemaSourcesButton');
    await waitFor(() => expect(received[3]).toEqual({ id: 42, media_type: 'tv', season: 2, episode: 17, variant: '' }));
  });
});

describe('cinema scope and preview', () => {
  const change = (id: string, value: string) => fireEvent.change(document.getElementById(id)!, { target: { value } });
  const selected = () => document.querySelector('#cinemaEpisodes [aria-pressed="true"]')?.textContent;
  const series = {
    ...catalogue, seasons: [{ number: 1 }, { number: 2 }],
    episodes: [...catalogue.episodes, { number: 7, name: '第七集', aired: true, local: true }],
  };
  const seventh = () => screen.getByRole('button', { name: '第 7 集 第七集' });

  it.each([
    ['cinemaSeason', '2'],
    ['cinemaVariant', 'hdr'],
  ])('restores the selected episode and unsubscribe target after a failed %s change', async (id, value) => {
    fixture(() => ({ code: 0 }), ({ season, variant }) => season === 2 || variant === 'hdr'
      ? { code: 1, msg: '季集读取失败' }
      : { ...series, subscribed: true });
    await openWork();
    fireEvent.click(seventh());
    change(id, value);
    await screen.findByText('季集读取失败');
    expect(document.querySelector<HTMLSelectElement>('#cinemaSeason')?.value).toBe('1');
    expect(document.querySelector<HTMLSelectElement>('#cinemaVariant')?.value).toBe('');
    expect(selected()).toBe('7');
    click('cinemaUnsubscribe');
    await screen.findByRole('button', { name: '加入追更' });
    const [, options] = request.mock.calls.find(([path]) => path.endsWith('/unsubscribe'))!;
    expect(JSON.parse(options.body)).toMatchObject({ id: 42, season: 1, episode: 7, variant: '' });
  });

  it('disables playback and subscription when the first catalogue request fails', async () => {
    const movie = { ...item, media_type: 'movie' };
    request.mockImplementation((path: string) => path.endsWith('/discovery')
      ? { saved: [movie], watching: [], trending: [] } : { code: 1, msg: '作品读取失败' });
    render(<CinemaPage />);
    fireEvent.click(await screen.findByRole('button', { name: movie.title }));
    await screen.findByText('作品读取失败');
    for (const id of ['cinemaSmart', 'cinemaSourcesButton', 'cinemaSubscribe']) {
      expect(document.getElementById(id)?.hasAttribute('disabled')).toBe(true);
    }
  });

  it('rejects subscription changes when the retained season and catalogue disagree', async () => {
    fixture(() => ({ code: 0 }));
    backgroundJob.value = {
      work: { id: 42, media_type: 'tv', season: 2, episode: 1, variant: '' },
      catalogue: { ...catalogue, item: { ...item, media_type: 'tv' } },
      job: { id: 'mismatched', title: item.title, data: { state: 'failed', message: '' }, message: '' },
    };
    const { result } = renderHook(() => useCinema());
    await act(async () => { await result.current.subscribe(); });
    await act(async () => { await result.current.unsubscribe(); });
    expect(count('/subscribe')).toBe(0);
    expect(count('/unsubscribe')).toBe(0);
    expect(result.current.sourceNotice).toMatchObject({ tone: 'error', text: expect.stringMatching(/季/) });
  });

  it('allows following and unfollowing an unaired season without enabling playback', async () => {
    fixture(() => ({ code: 0 }), ({ season = 1 }) => season === 2
      ? { ...series, season, episodes: [{ number: 1, name: '首播', aired: false }] } : series);
    await openWork();
    change('cinemaSeason', '2');
    await screen.findByRole('button', { name: /首播 尚未播出/ });
    expect(selected()).toBeUndefined();
    expect(document.getElementById('cinemaSmart')?.hasAttribute('disabled')).toBe(true);
    expect(document.getElementById('cinemaSourcesButton')?.hasAttribute('disabled')).toBe(true);
    const subscribe = screen.getByRole('button', { name: '加入追更' });
    expect(subscribe.hasAttribute('disabled')).toBe(false);
    fireEvent.click(subscribe);
    const unsubscribe = await screen.findByRole('button', { name: '取消追更' });
    expect(unsubscribe.hasAttribute('disabled')).toBe(false);
    fireEvent.click(unsubscribe);
    await screen.findByRole('button', { name: '加入追更' });
    for (const endpoint of ['/subscribe', '/unsubscribe']) {
      const [, options] = request.mock.calls.find(([path]) => path.endsWith(endpoint))!;
      expect(JSON.parse(options.body)).toMatchObject({ id: 42, season: 2, episode: 0 });
    }
  });

  it.each([false, true])('hides season subscriptions on specials even when subscribed is %s', async subscribed => {
    fixture(() => ({}), ({ season = 1 }) => ({
      ...series, season, seasons: [{ number: 0 }, { number: 1 }], subscribed,
    }));
    await openWork();
    change('cinemaSeason', '0');
    await screen.findByRole('button', { name: '第 1 集 第一集' });
    expect(document.querySelector<HTMLSelectElement>('#cinemaSeason')?.value).toBe('0');
    expect(document.getElementById('cinemaSubscribe')?.hidden).toBe(true);
    expect(screen.queryByRole('button', { name: '取消追更' })).toBeNull();
    expect(document.getElementById('cinemaSmart')?.hasAttribute('disabled')).toBe(false);
  });

  it('keeps the aired episode across variants, sends it to source selection and resets on season change', async () => {
    fixture(() => ({ candidates: [] }), ({ season = 1 }) => ({ ...series, season }));
    await openWork();
    fireEvent.click(seventh());
    for (const variant of ['hdr', 'sdr', 'dubbed', 'remux']) {
      change('cinemaVariant', variant);
      await waitFor(() => expect(selected()).toBe('7'));
    }
    click('cinemaSourcesButton');
    const lookup = request.mock.calls.find(([path]) => String(path).endsWith('/sources'))!;
    expect(JSON.parse(lookup[1].body)).toMatchObject({ season: 1, episode: 7, variant: 'remux' });
    await screen.findByText(/暂未找到候选片源/);
    change('cinemaSeason', '2');
    await waitFor(() => expect(selected()).toBe('1'));
    expect(document.getElementById('cinemaSourceMessage')?.textContent).not.toContain('暂无第');
  });

  it.each(['missing', 'unaired', 'none'])('announces a variant fallback when the selected episode is %s', async mode => {
    fixture(() => ({}), ({ variant }) => {
      if (!variant) return series;
      const episodes = mode === 'missing' ? catalogue.episodes
        : series.episodes.map(ep => ({ ...ep, aired: mode !== 'none' && ep.number !== 7 }));
      return { ...series, episodes };
    });
    await openWork();
    fireEvent.click(seventh());
    change('cinemaVariant', 'hdr');
    const message = mode === 'none' ? '当前版本暂无第 7 集，暂无可播集' : '当前版本暂无第 7 集，已切换到第 1 集';
    await screen.findByText(message);
    expect(selected()).toBe(mode === 'none' ? undefined : '1');
    expect(document.getElementById('cinemaSmart')?.hasAttribute('disabled')).toBe(mode === 'none');
  });

  it.each([
    ['/play?t=a%20b&web=1&v=7', '/play?t=a%20b&web=1&v=7'],
    ['/play?t=a%20b&v=7', '/play?t=a%20b&v=7&web=1'],
    ['/play', '/play?web=1'],
    ['/play?t=demo&web=0', '/play?t=demo&web=1'],
    ['/play?web=1&t=demo&web=0', '/play?web=1&t=demo'],
    ['https://outside.invalid/play?web=1', null],
  ])('only starts same-origin web playback for %s', async (url, expected) => {
    fixture(path => {
      if (path.endsWith('/sources')) return { candidates: [source] };
      if (path.endsWith('/add')) return { job: 'web-job' };
      return { state: 'ready', message: '已完成', play_url: url };
    });
    await openWork();
    click('cinemaSmart');
    await screen.findByText('播放入口已就绪');
    click('cinemaPreview');
    expect(document.getElementById('cinemaPlayer')?.getAttribute('src')).toBe(expected);
  });

  it.each(['add', 'replace'])('rejects scope changes before the first render of %s', async action => {
    const submission = deferred<unknown>();
    fixture(path => path.endsWith('/' + action) ? submission.promise : { state: 'saving', message: '合成任务处理中' });
    const { result } = renderHook(() => useCinema());
    const scope = { id: 42, media_type: 'tv' as const, season: 1, episode: 2, variant: 'hdr' };
    await act(async () => { await result.current.loadCatalogue(scope); });
    const before = result.current;
    const version = before.generation.current;
    act(() => {
      void before.start(source, version, action === 'replace');
      before.chooseEpisode(catalogue.episodes[0]);
      void before.loadCatalogue({ ...scope, variant: 'sdr' });
    });
    await waitFor(() => expect(count('/' + action)).toBe(1));
    expect(result.current.work).toEqual(scope);
    expect(result.current.generation.current).toBe(version);
    expect(count('/catalogue')).toBe(1);
    submission.resolve({ job: 'manual-job' });
    await waitFor(() => expect(result.current.job?.id).toBe('manual-job'));
    act(() => { result.current.chooseEpisode(catalogue.episodes[0]); });
    expect(result.current.parked).toMatchObject({ work: scope, job: { id: 'manual-job' } });
  });

  it('locks pending submissions and restores the same job after episode, variant, season and home changes', async () => {
    const add = deferred<unknown>();
    fixture(path => {
      if (path.endsWith('/sources')) return { candidates: [source] };
      if (path.endsWith('/add')) return add.promise;
      return { state: 'saving', message: '正在转存第七集' };
    }, ({ season = 1 }) => ({ ...series, season }));
    await openWork();
    change('cinemaSeason', '2');
    await waitFor(() => expect(selected()).toBe('1'));
    change('cinemaVariant', 'hdr');
    await waitFor(() => expect(selected()).toBe('1'));
    fireEvent.click(seventh());
    click('cinemaSmart');
    await waitFor(() => expect(count('/add')).toBe(1));
    const controls = '#cinemaSeason, #cinemaVariant, #cinemaEpisodes button';
    expect(document.querySelectorAll(controls)).toHaveLength(5);
    expect([...document.querySelectorAll(controls)].every(node => node.hasAttribute('disabled'))).toBe(true);
    change('cinemaSeason', '1');
    change('cinemaVariant', 'sdr');
    fireEvent.click(screen.getByRole('button', { name: '第 2 集 第二集' }));
    expect(count('/catalogue')).toBe(3);
    expect(selected()).toBe('7');
    add.resolve({ job: 'seven-job' });
    await screen.findByText('正在转存第七集');
    expect([...document.querySelectorAll(controls)].every(node => !node.hasAttribute('disabled'))).toBe(true);
    for (const action of [
      () => fireEvent.click(screen.getByRole('button', { name: '第 2 集 第二集' })),
      () => change('cinemaVariant', 'sdr'),
      () => change('cinemaSeason', '1'),
      () => window.history.back(),
    ]) {
      action();
      fireEvent.click(await screen.findByRole('button', { name: '恢复作品与任务' }));
      await waitFor(() => expect(document.getElementById('cinemaTask')?.textContent).toContain('seven-job'));
      expect(selected()).toBe('7');
      expect((document.getElementById('cinemaVariant') as HTMLSelectElement).value).toBe('hdr');
      expect((document.getElementById('cinemaSeason') as HTMLSelectElement).value).toBe('2');
      expect(cinemaVisit.value.item).toMatchObject({ id: 42, media_type: 'tv', season: 2, episode: 7, variant: 'hdr' });
      expect(cinemaVisit.value.focus).toBe('#cinemaPlaybackStatus');
    }
    expect(count('/add')).toBe(1);
  });
});

describe('cinema history', () => {
  it('restores a ready episode by job ID and refreshes its playback link without repeating the add', async () => {
    let polls = 0;
    fixture(path => {
      if (path.endsWith('/sources')) return { candidates: [source] };
      if (path.endsWith('/add')) return { job: 'ready-job' };
      if (path.includes('/job?')) return {
        state: 'ready', message: '播放就绪', play_url: '/play?revision=' + ++polls,
      };
      return {};
    });
    const first = render(<CinemaPage />);
    fireEvent.click(await screen.findByRole('button', { name: item.title }));
    fireEvent.click(await screen.findByRole('button', { name: '第 2 集 第二集' }));
    click('cinemaSmart');
    await waitFor(() => expect(playbackDock.value?.playUrl).toBe('/play?revision=1'));
    first.unmount();
    expect(playbackDock.value).toBeNull();
    expect(backgroundJob.value?.work.episode).toBe(2);
    expect(backgroundJob.value?.job.data?.play_url).toBeUndefined();

    const next = render(<CinemaPage />);
    await waitFor(() => expect(playbackDock.value?.playUrl).toBe('/play?revision=2'));
    expect(document.getElementById('cinemaPlayer')?.getAttribute('src')).toBeNull();
    expect(count('/add')).toBe(1);
    expect(polls).toBe(2);
    fireEvent.click(screen.getByRole('button', { name: '第 1 集 第一集' }));
    next.unmount();
    expect(backgroundJob.value).toBeNull();
  });

  it('restores a search result on Back and reopens the work on Forward without repeating the search', async () => {
    fixture(path => path.includes('/search?') ? { data: [item] } : {});
    render(<CinemaPage />);
    await screen.findByRole('button', { name: item.title });
    await act(async () => { await visitCinema({ section: 'today', search: true }); });
    const sheet = document.getElementById('cinemaSearchSheet') as HTMLDialogElement;
    const field = document.getElementById('cinemaKeyword') as HTMLInputElement;
    fireEvent.input(field, { target: { value: '仅内存关键词' } });
    fireEvent.submit(document.getElementById('cinemaSearch')!);
    fireEvent.click(await within(sheet).findByRole('button', { name: item.title }));
    await screen.findByRole('button', { name: '第 1 集 第一集' });
    expect(document.getElementById('cinemaBackToLibrary')).toBeNull();
    expect(JSON.stringify(history.state)).not.toMatch(/仅内存关键词|流程验证剧集/);
    expect(location.hash).toBe('#cinema');
    fireEvent.click(screen.getByRole('button', { name: '第 2 集 第二集' }));
    window.history.back();
    await waitFor(() => expect(sheet.open).toBe(true));
    expect(field.value).toBe('仅内存关键词');
    expect(document.getElementById('cinemaWork')!.hidden).toBe(true);
    expect(await within(sheet).findByRole('button', { name: item.title })).toBeTruthy();
    window.history.forward();
    await waitFor(() => expect(sheet.open).toBe(false));
    await screen.findByRole('button', { name: '第 1 集 第一集' });
    expect(request.mock.calls.filter(([path]) => path.includes('/search?'))).toHaveLength(1);
    expect(count('/add')).toBe(0);
  });

  it('parks an active task on Back and reconnects to that job on Forward without adding it again', async () => {
    fixture(path => {
      if (path.endsWith('/sources')) return { candidates: [source] };
      if (path.endsWith('/add')) return { job: 'history-job' };
      if (path.includes('/job?')) return { state: 'saving', message: '任务仍在执行' };
      return {};
    });
    await openWork();
    click('cinemaSmart');
    await screen.findByText('任务仍在执行');
    window.history.back();
    await waitFor(() => expect(document.getElementById('cinemaBackgroundTask')).toBeTruthy());
    expect(document.getElementById('cinemaTask')!.hidden).toBe(true);
    window.history.forward();
    await waitFor(() => expect(document.getElementById('cinemaTask')!.hidden).toBe(false));
    expect(document.getElementById('cinemaBackgroundTask')).toBeNull();
    expect(document.getElementById('cinemaTask')!.textContent).toContain('history-job');
    expect(count('/add')).toBe(1);
  });

  it('drops visits on session rotation and ignores the old Forward entry', async () => {
    fixture(() => ({}));
    await openWork();
    window.history.back();
    await waitFor(() => expect(document.getElementById('cinemaWork')!.hidden).toBe(true));
    const previous = history.state;
    resetCinemaHistory();
    window.history.forward();
    await waitFor(() => expect(history.state).not.toEqual(previous));
    expect(cinemaVisit.value.item).toBeUndefined();
    expect(document.getElementById('cinemaWork')!.hidden).toBe(true);
    expect(count('/catalogue')).toBe(1);
  });
});

describe('search sheet feedback', () => {
  const modes = ['search', 'smart', 'raw'] as const;
  function submitSearch(mode: typeof modes[number]) {
    return mode === 'search'
      ? fireEvent.submit(document.getElementById('cinemaSearch')!)
      : click(mode === 'smart' ? 'cinemaSmartSearch' : 'cinemaRawSearch');
  }

  async function searchSheet() {
    render(<CinemaPage />);
    await screen.findByRole('button', { name: '流程验证剧集' });
    await act(async () => { await visitCinema({ section: 'today', search: true }); });
    await waitFor(() => expect((document.getElementById('cinemaSearchSheet') as HTMLDialogElement).open).toBe(true));
    fireEvent.input(document.getElementById('cinemaKeyword')!, { target: { value: '待查作品' } });
    return within(document.getElementById('cinemaSearchSheet')!);
  }

  it.each(modes)('shows %s errors in the sheet and preserves the query for retry', async mode => {
    let fail = true;
    fixture(path => {
      if (path.includes('/search?') || path.includes('/raw-search?')) {
        if (fail) throw new Error('合成搜索服务暂不可用');
        return path.includes('/raw-search?') ? { items: [] } : { data: [] };
      }
      return {};
    });
    const sheet = await searchSheet();
    const submit = () => submitSearch(mode);
    submit();
    await sheet.findByText('合成搜索服务暂不可用');
    expect(document.getElementById('cinemaMessage')!.textContent).not.toContain('合成搜索服务暂不可用');
    expect(sheet.queryByText('站内匹配作品')).toBeNull();
    expect((document.getElementById('cinemaKeyword') as HTMLInputElement).value).toBe('待查作品');
    fail = false;
    submit();
    await sheet.findByText(mode === 'raw'
      ? '网盘直搜暂未找到相关分享，可更换关键词或检查搜索源活性。'
      : '没有匹配的作品，可尝试「AI 扩搜」或「直搜网盘」。');
    expect(sheet.queryByText('合成搜索服务暂不可用')).toBeNull();
  });

  it.each(modes.flatMap(mode => ['', '流程'].map(value => ({ mode, value }))))(
    'resets a failed $mode query when edited to "$value" without another request', async ({ mode, value }) => {
      fixture(() => { throw new Error('旧查询失败'); });
      const sheet = await searchSheet();
      submitSearch(mode);
      await sheet.findByText('旧查询失败');
      const calls = request.mock.calls.length;
      fireEvent.input(document.getElementById('cinemaKeyword')!, { target: { value } });
      await sheet.findByText(value ? '站内匹配作品' : '最近片目');
      expect(document.getElementById('cinemaSearchMessage')!.hidden).toBe(true);
      expect(sheet.getByRole('button', { name: /流程验证剧集/ })).toBeTruthy();
      expect(Boolean(document.getElementById('cinemaClearSearch'))).toBe(Boolean(value));
      expect(request.mock.calls).toHaveLength(calls);
    },
  );

  it.each(modes)('reopens a failed %s query with its keyword and usable quick matches', async mode => {
    fixture(() => { throw new Error('关闭前的查询失败'); });
    const sheet = await searchSheet();
    submitSearch(mode);
    await sheet.findByText('关闭前的查询失败');
    fireEvent.click(sheet.getByRole('button', { name: '关闭搜索' }));
    await act(async () => { await visitCinema({ section: 'today', search: true }); });
    await waitFor(() => expect((document.getElementById('cinemaSearchSheet') as HTMLDialogElement).open).toBe(true));
    await sheet.findByText('站内匹配作品');
    expect(document.getElementById('cinemaSearchMessage')!.hidden).toBe(true);
    expect((document.getElementById('cinemaKeyword') as HTMLInputElement).value).toBe('待查作品');
    expect(document.getElementById('cinemaClearSearch')).toBeTruthy();
  });

  it.each(modes)('resets a %s error on discovery refresh before reopening the sheet', async mode => {
    fixture(() => { throw new Error('刷新前的查询失败'); });
    const sheet = await searchSheet();
    submitSearch(mode);
    await sheet.findByText('刷新前的查询失败');
    fireEvent.click(sheet.getByRole('button', { name: '关闭搜索' }));
    click('cinemaRefresh');
    await waitFor(() => expect(count('/discovery')).toBe(2));
    await waitFor(() => expect(document.getElementById('cinemaSearchMessage')!.hidden).toBe(true));
    expect((document.getElementById('cinemaKeyword') as HTMLInputElement).value).toBe('待查作品');
  });

  it.each(modes)('can explicitly reset a failed %s query without a successful search', async mode => {
    fixture(() => { throw new Error('手动清除前失败'); });
    const sheet = await searchSheet();
    submitSearch(mode);
    await sheet.findByText('手动清除前失败');
    click('cinemaClearSearch');
    expect(document.getElementById('cinemaSearchMessage')!.hidden).toBe(true);
    expect((document.getElementById('cinemaKeyword') as HTMLInputElement).value).toBe('');
    expect(request.mock.calls.filter(([path]) => String(path).includes('search?'))).toHaveLength(1);
  });

  it.each(modes.flatMap(mode => ['resolve', 'reject'].map(outcome => ({ mode, outcome }))))(
    'aborts an edited $mode query and ignores its late $outcome after the next result', async ({ mode, outcome }) => {
      const pending = deferred<unknown>();
      let signal: AbortSignal | undefined;
      let attempts = 0;
      fixture((path, options) => {
        if (!path.includes('search?')) return {};
        if (++attempts === 1) {
          signal = options?.signal as AbortSignal;
          return pending.promise;
        }
        return { data: [{ ...item, title: '当前查询结果' }] };
      });
      const sheet = await searchSheet();
      submitSearch(mode);
      await waitFor(() => expect(attempts).toBe(1));
      expect(signal?.aborted).toBe(false);
      fireEvent.input(document.getElementById('cinemaKeyword')!, { target: { value: '当前查询' } });
      expect(signal?.aborted).toBe(true);
      expect(document.getElementById('cinemaSearchMessage')!.hidden).toBe(true);
      fireEvent.submit(document.getElementById('cinemaSearch')!);
      await sheet.findByRole('button', { name: '当前查询结果' });
      await act(async () => {
        if (outcome === 'reject') pending.reject(new Error('迟到的旧查询错误'));
        else pending.resolve(mode === 'raw' ? { items: [] } : { data: [{ ...item, title: '迟到的旧结果' }] });
      });
      expect(sheet.getByRole('button', { name: '当前查询结果' })).toBeTruthy();
      expect(sheet.queryByText('迟到的旧查询错误')).toBeNull();
      expect(sheet.queryByRole('button', { name: '迟到的旧结果' })).toBeNull();
      expect(document.getElementById('cinemaRawResults')).toBeNull();
      expect((document.getElementById('cinemaKeyword') as HTMLInputElement).value).toBe('当前查询');
    },
  );

  it('keeps ordinary results on reopen without a duplicate success notice', async () => {
    fixture(path => path.includes('/search?') ? { data: [{ ...item, title: '保留的搜索结果' }] } : {});
    const sheet = await searchSheet();
    submitSearch('search');
    await sheet.findByRole('button', { name: '保留的搜索结果' });
    expect(sheet.getByText('搜索结果（1）')).toBeTruthy();
    expect(document.getElementById('cinemaSearchMessage')!.hidden).toBe(true);
    fireEvent.click(sheet.getByRole('button', { name: '关闭搜索' }));
    await act(async () => { await visitCinema({ section: 'today', search: true }); });
    await waitFor(() => expect((document.getElementById('cinemaSearchSheet') as HTMLDialogElement).open).toBe(true));
    expect(sheet.getByRole('button', { name: '保留的搜索结果' })).toBeTruthy();
  });

  it.each(['resolve', 'reject'])('ignores a late %s after clearing the input without submitting again', async outcome => {
    const pending = deferred<unknown>();
    fixture(() => pending.promise);
    const sheet = await searchSheet();
    submitSearch('search');
    await sheet.findByText('正在查找作品…');
    fireEvent.input(document.getElementById('cinemaKeyword')!, { target: { value: '' } });
    await sheet.findByText('最近片目');
    await act(async () => {
      if (outcome === 'reject') pending.reject(new Error('清空后的旧错误'));
      else pending.resolve({ data: [{ ...item, title: '清空后的旧结果' }] });
    });
    expect(sheet.getByText('最近片目')).toBeTruthy();
    expect(document.getElementById('cinemaSearchMessage')!.hidden).toBe(true);
    expect(document.getElementById('cinemaSearchTable')).toBeNull();
    expect(document.getElementById('cinemaClearSearch')).toBeNull();
    expect((document.getElementById('cinemaKeyword') as HTMLInputElement).value).toBe('');
  });

  it.each(modes)('clears pending %s feedback when choosing a work after closing the sheet', async mode => {
    const pending = deferred<unknown>();
    fixture(() => pending.promise);
    const sheet = await searchSheet();
    submitSearch(mode);
    await waitFor(() => expect(document.querySelector('#cinemaSearch [aria-busy="true"]')).toBeTruthy());
    fireEvent.click(sheet.getByRole('button', { name: '关闭搜索' }));
    fireEvent.click(await screen.findByRole('button', { name: item.title }));
    await screen.findByRole('button', { name: '第 1 集 第一集' });
    await act(async () => { pending.reject(new Error('已取消的查询失败')); });
    await act(async () => { await visitCinema({ section: 'today', search: true }); });
    await waitFor(() => expect((document.getElementById('cinemaSearchSheet') as HTMLDialogElement).open).toBe(true));
    expect(document.getElementById('cinemaSearchMessage')!.hidden).toBe(true);
    expect(sheet.getByText('站内匹配作品')).toBeTruthy();
    expect((document.getElementById('cinemaKeyword') as HTMLInputElement).value).toBe('待查作品');
  });

  it.each(['smart', 'raw'] as const)('clears successful %s metadata when the keyword changes', async mode => {
    fixture(path => path.includes('/raw-search?') ? {
      items: [{ name: '旧网盘结果', share_url: 'https://pan.quark.cn/s/synthetic-edited-query' }],
    } : {
      data: [{ ...item, title: '旧智能结果' }],
      meta: { corrected_query: '纠错片名', original_query: '待查作品', correction_source: 'ai' },
    });
    const sheet = await searchSheet();
    submitSearch(mode);
    if (mode === 'raw') await sheet.findByText('旧网盘结果');
    else await sheet.findByRole('button', { name: '旧智能结果' });
    fireEvent.input(document.getElementById('cinemaKeyword')!, { target: { value: '流程' } });
    await sheet.findByText('站内匹配作品');
    expect(document.getElementById('cinemaSearchMessage')!.hidden).toBe(true);
    expect(document.getElementById('cinemaCorrectionNotice')).toBeNull();
    expect(document.getElementById('cinemaRawResults')).toBeNull();
    expect(document.getElementById('cinemaSearchTable')).toBeNull();
  });

  it('removes stale results while loading and does not present them as the failed query', async () => {
    const pending = deferred<unknown>();
    let attempts = 0;
    fixture(path => path.includes('/search?') ? ++attempts === 1 ? { data: [{ ...item, title: '旧查询结果' }] } : pending.promise : {});
    const sheet = await searchSheet();
    fireEvent.submit(document.getElementById('cinemaSearch')!);
    await sheet.findByRole('button', { name: '旧查询结果' });
    fireEvent.input(document.getElementById('cinemaKeyword')!, { target: { value: '新查询' } });
    fireEvent.submit(document.getElementById('cinemaSearch')!);
    await sheet.findByText('正在查找作品…');
    expect(sheet.queryByRole('button', { name: '旧查询结果' })).toBeNull();
    pending.reject(new Error('新查询失败'));
    await sheet.findByText('新查询失败');
    expect(sheet.queryByText('站内匹配作品')).toBeNull();
    click('cinemaClearSearch');
    await waitFor(() => expect(document.getElementById('cinemaSearchMessage')!.hidden).toBe(true));
  });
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
    render(<CinemaPage />);
    fireEvent.click(await screen.findByRole('button', { name: '流程验证剧集' }));
    await screen.findByRole('button', { name: /第 1 集 第一集/ });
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
    await act(async () => { await visitCinema({ section: 'today', search: true }); });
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
    render(<CinemaPage />);
    fireEvent.click(await screen.findByRole('button', { name: '流程验证剧集' }));
    await screen.findByRole('button', { name: /第 1 集 第一集/ });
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
    render(<CinemaPage />);
    fireEvent.click(await screen.findByRole('button', { name: '流程验证剧集' }));
    await screen.findByRole('button', { name: /第 1 集 第一集/ });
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
  it('renders saved, pending and empty episode states with the season lock strip', async () => {
    const lockedCatalogue = {
      ...catalogue,
      season_lock: {
        has_lock: true, share_title: '流程验证季包', dir_prefix: 'S01/1080P', preferred_tier: '1080p',
        library_episodes: 2, saved_episodes: 1, aired_episodes: 2, locked_episodes: 2,
      },
      episodes: [
        { number: 1, name: '第一集', aired: true, saved: true, in_library: true, strm_state: 'live', locked_tier: '1080p' },
        { number: 2, name: '第二集', aired: true, in_library: true, strm_state: 'pending', locked_tier: '1080p' },
        { number: 3, name: '第三集', aired: true },
      ],
    };
    request.mockImplementation(async (path: string) => path.endsWith('/discovery')
      ? { saved: [item], watching: [], trending: [] } : path.endsWith('/catalogue') ? lockedCatalogue : {});
    render(<CinemaPage />);
    fireEvent.click(await screen.findByRole('button', { name: '流程验证剧集' }));
    await screen.findByRole('button', { name: /第 1 集 第一集/ });
    expect(document.getElementById('cinemaSeasonLock')?.textContent).toContain('1080P');
    expect(document.getElementById('cinemaSeasonLock')?.textContent).toContain('已入库 2/2 集');
    expect(document.querySelector('#cinemaEpisodes .episode-saved')).toBeTruthy();
    expect(document.querySelector('#cinemaEpisodes .episode-in-library')).toBeTruthy();
    expect(document.querySelector('#cinemaEpisodes button[title*="未入库"]')).toBeTruthy();
    expect(document.querySelector('.cinema-episode-legend')?.textContent).toContain('已入库占位');
  });

  it('populates a season and silently refreshes the episode inventory', async () => {
    let catalogueCalls = 0;
    const initial = { ...catalogue, episodes: catalogue.episodes.map(episode => ({ ...episode })) };
    const refreshed = { ...initial, season_lock: { has_lock: true, library_episodes: 2, saved_episodes: 1, aired_episodes: 2 },
      episodes: initial.episodes.map((episode, index) => index < 2 ? { ...episode, in_library: true, strm_state: 'pending' as const } : episode) };
    request.mockImplementation(async (path: string) => {
      if (path.endsWith('/discovery')) return { saved: [item], watching: [], trending: [] };
      if (path.endsWith('/catalogue')) return ++catalogueCalls === 1 ? initial : refreshed;
      if (path.endsWith('/sources')) return { candidates: [{ ...source, season_locked: true }] };
      if (path.endsWith('/populate-season')) return { populated_count: 2, locked_count: 2, preferred_tier: '1080p' };
      return {};
    });
    render(<CinemaPage />);
    fireEvent.click(await screen.findByRole('button', { name: '流程验证剧集' }));
    await screen.findByRole('button', { name: /第 1 集 第一集/ });
    click('cinemaSourcesButton');
    await screen.findByText(source.name);
    fireEvent.click(document.querySelector<HTMLDetailsElement>('#cinemaSources .source-more > summary')!);
    fireEvent.click(document.querySelector<HTMLButtonElement>('#cinemaSources .source-more-actions button:last-child')!);
    await waitFor(() => expect(count('/populate-season')).toBe(1));
    await waitFor(() => expect(document.getElementById('cinemaSeasonLock')?.textContent).toContain('已入库 2/2 集'));
    expect(count('/catalogue')).toBe(2);
    expect(notices.value.some(item => item.message.includes('不占网盘空间'))).toBe(true);
    expect(document.getElementById('cinemaTask')?.hasAttribute('hidden')).toBe(true);
  });

  it('defaults replacement to season sync and sends an explicit false when unchecked', async () => {
    fixture(path => {
      if (path.endsWith('/sources')) return { candidates: [source] };
      if (path.endsWith('/replace')) return { job: 'replacement-season-flow' };
      return {};
    });
    await openWork();
    click('cinemaSourcesButton');
    fireEvent.click(await screen.findByRole('button', { name: '换用此源' }));
    expect((document.getElementById('cinemaApplySeason') as HTMLInputElement).checked).toBe(true);
    fireEvent.click(document.getElementById('cinemaApplySeason')!);
    click('cinemaReplace');
    await waitFor(() => expect(count('/replace')).toBe(1));
    const body = JSON.parse(request.mock.calls.find(([path]) => String(path).endsWith('/replace'))![1].body);
    expect(body).toMatchObject({ token: source.token, reason: 'corrupted', apply_season: false });
  });

  it('refreshes catalogue once when a job becomes ready while retaining the job and active player', async () => {
    let catalogueCalls = 0;
    const refreshed = { ...catalogue, season_lock: { has_lock: true, library_episodes: 1, saved_episodes: 1, aired_episodes: 2 } };
    const catalogueRefresh = deferred<typeof refreshed>();
    request.mockImplementation(async (path: string) => {
      if (path.endsWith('/discovery')) return { saved: [item], watching: [], trending: [] };
      if (path.endsWith('/catalogue')) return ++catalogueCalls === 1 ? catalogue : catalogueRefresh.promise;
      if (path.endsWith('/sources')) return { candidates: [source] };
      if (path.endsWith('/add')) return { job: 'ready-refresh-flow' };
      if (path.includes('/job?')) return { state: 'ready', message: '入口读取已核验', play_url: '/play?id=fixture' };
      return {};
    });
    await openWork();
    click('cinemaSmart');
    await screen.findByText('播放入口已就绪');
    await waitFor(() => expect(count('/catalogue')).toBe(2));
    click('cinemaPreview');
    const video = document.getElementById('cinemaPlayer') as HTMLVideoElement;
    await waitFor(() => expect(video.hidden).toBe(false));
    const src = video.getAttribute('src');
    const pauses = vi.mocked(HTMLMediaElement.prototype.pause).mock.calls.length;
    const loads = vi.mocked(HTMLMediaElement.prototype.load).mock.calls.length;
    catalogueRefresh.resolve(refreshed);
    await waitFor(() => expect(document.getElementById('cinemaSeasonLock')?.textContent).toContain('已入库 1/2 集'));
    expect(document.getElementById('cinemaTask')?.hasAttribute('hidden')).toBe(false);
    expect(document.getElementById('cinemaTaskMessage')?.textContent).toContain('入口读取已核验');
    expect(document.getElementById('cinemaPlayer')).toBe(video);
    expect(video.getAttribute('src')).toBe(src);
    expect(video.hidden).toBe(false);
    expect(HTMLMediaElement.prototype.pause).toHaveBeenCalledTimes(pauses);
    expect(HTMLMediaElement.prototype.load).toHaveBeenCalledTimes(loads);
    click('cinemaRetryStatus');
    await waitFor(() => expect(request.mock.calls.filter(([path]) => String(path).includes('/job?'))).toHaveLength(2));
    expect(count('/catalogue')).toBe(2);
  });

  it.each(['subscribe', 'unsubscribe'])('ignores a ready-job snapshot that arrives after %s', async action => {
    const initial = { ...catalogue, subscribed: action === 'unsubscribe' };
    const stale = deferred<typeof initial>();
    const latest = deferred<unknown>();
    fixture(path => {
      if (path.endsWith('/sources')) return { candidates: [source] };
      if (path.endsWith('/add')) return { job: 'follow-refresh' };
      if (path.includes('/job?')) return { state: 'ready', message: '入口读取已核验', play_url: '/play?id=fixture' };
      return { code: 0 };
    }, () => count('/catalogue') === 1 ? initial : count('/catalogue') === 2 ? stale.promise : latest.promise);
    await openWork();
    click('cinemaSmart');
    await screen.findByText('播放入口已就绪');
    expect(count('/catalogue')).toBe(2);
    click(initial.subscribed ? 'cinemaUnsubscribe' : 'cinemaSubscribe');
    const nextAction = initial.subscribed ? '加入追更' : '取消追更';
    await screen.findByRole('button', { name: nextAction });
    stale.resolve(initial);
    await waitFor(() => expect(count('/catalogue')).toBe(3));
    expect(screen.getByRole('button', { name: nextAction })).toBeTruthy();
    latest.resolve({
      ...catalogue, subscribed: !initial.subscribed,
      episodes: catalogue.episodes.map(episode => ({ ...episode, saved: true })),
    });
    await screen.findByRole('button', { name: /第 1 集 第一集 已转存/ });
    expect(Boolean(screen.queryByText('已订阅'))).toBe(!initial.subscribed);
    expect(count('/catalogue')).toBe(3);
  });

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
  it('locks smart search and ignores a late result after leaving and reopening detail', async () => {
    const first = deferred<unknown>(), second = deferred<unknown>();
    let searches = 0;
    fixture(path => {
      if (path.endsWith('/sources')) return ++searches === 1 ? first.promise : second.promise;
      return {};
    });
    await openWork();
    click('cinemaSmart');
    expect(screen.getByRole('button', { name: '第 2 集 第二集' }).hasAttribute('disabled')).toBe(true);
    window.history.back();
    await waitFor(() => expect(document.getElementById('cinemaWork')?.hidden).toBe(true));
    window.history.forward();
    await screen.findByRole('button', { name: '第 2 集 第二集' });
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
    await act(async () => { await visitCinema({ section: 'today', search: true }); });
    fireEvent.input(document.getElementById('cinemaKeyword')!, { target: { value: '合成分享' } });
    click('cinemaRawSearch');
    fireEvent.click(await screen.findByRole('button', { name: '复制链接' }));
    await screen.findByText('浏览器拒绝复制');
    expect(screen.queryByText('已复制分享链接。')).toBeNull();
  });
});

const qualityCounts: QualityCounts = { '4k': 12, '2k': 0, '1080p': 31, '720p': 0, sd: 0, unknown: 1 };
const shareSummary: ShareSummary = {
  status: 'ok', quality_counts: qualityCounts, scope_quality_counts: { ...qualityCounts, '4k': 8 },
  best_quality: { tier: '4k' }, scope_best_quality: { tier: '4k' }, matched_best_quality: { tier: '4k' },
  seasons: [1, 2, 5].map((season, index) => ({ season, videos: [8, 10, 12][index], episodes: 8, quality_counts: qualityCounts })),
  match_count: 1, total_videos: 44, banned_videos: 1, archive_count: 2, subtitle_count: 3,
  dir_count: 8, max_depth_seen: 4, truncated: false, truncation_reason: '', checked_at: 1,
};
const shareTree: TreeDirGroup[] = [{ dir: '合成目录/季集/1080P/很长的目录', files: [{
  name: '当前集文件.mkv', relative_path: '合成目录/季集/1080P/当前集文件.mkv', size: 1073741824,
  duration: 5996, quality: { tier: '1080p' }, matched: true,
}, { name: '其他季文件.mkv', relative_path: '合成目录/季集/1080P/其他季文件.mkv', size: 2147483648,
  quality: { tier: '4k' }, filter_reason: '季号不符' }] }];
const sourceTable = () => document.getElementById('cinemaSourcesTable')!;
const candidateNames = () => Array.from(sourceTable().querySelectorAll('.source-identity > strong')).map(node => node.textContent);
const sourceRows = (count: number) => Array.from({ length: count }, (_, index) => ({ ...source, token: `candidate-${index}`, name: `候选分享${index}` }));

describe('share inventory formatters', () => {
  it.each([
    ['1080P (1920×1080)·夸克信息', '1080P', 'hd'], ['4K (3840×2160)·夸克信息', '4K', '4k'],
    ['2K (2560×1440)·夸克信息', '2K', 'hd'], ['720P (1280×720)·夸克信息', '720P', 'hd'],
    ['SD (854×480)·夸克信息', 'SD', 'hd'],
  ])('recognizes native metadata %s', (label, text, tone) => {
    expect(getQualityBadge({ level: text === '4K' ? '4k' : 'hd', label })).toEqual({ text, title: label, tone });
  });
  it('recognizes 2K tiers without changing concrete resolution precedence', () => {
    expect(getQualityBadge({ tier: '2k' })).toEqual({ text: '2K', title: '2K 标注', tone: 'hd' });
    expect(getQualityBadge({ level: 'hd', tier: '2k' })?.text).toBe('2K');
    expect(getQualityBadge({ level: 'hd', label: '2K 标注' })?.text).toBe('2K');
    expect(getQualityBadge({ level: 'hd', tier: '2k', label: '2K / 720p 标注' })?.text).toBe('720P');
    expect(getQualityBadge({ level: 'hd', tier: '2k', label: '1920×1080' })?.text).toBe('1920×1080');
    expect(getQualityBadge({ tier: 'sd' })?.text).toBe('SD');
  });
  it('formats only positive counts in descending tier order', () => {
    expect(formatQualityCounts()).toEqual([]);
    expect(formatQualityCounts({ '4k': 12, '2k': 2, '1080p': 31, '720p': 5, sd: 4, unknown: 1 }).map(badge => badge.text))
      .toEqual(['4K×12', '2K×2', '1080P×31', '720P×5', 'SD×4', '未标注×1']);
    expect(formatQualityCounts(qualityCounts).map(badge => badge.tone)).toEqual(['4k', 'hd', 'unknown']);
    expect(formatQualityCounts({ ...qualityCounts, '4k': -1, '1080p': NaN, unknown: 0 })).toEqual([]);
  });
  it.each([[5996, '100 分钟'], [3600, '60 分钟'], [1, '1 分钟'], [0, ''], [-1, ''], [undefined, ''], [Infinity, '']])(
    'formats duration %s', (seconds, expected) => expect(formatDuration(seconds)).toBe(expected),
  );
  it('formats sorted season counts and honest ranges or gaps', () => {
    expect(formatSeasons()).toBe('');
    expect(formatSeasons(shareSummary.seasons)).toBe('S01(8) · S02(10) · S05(12)');
    const seasons = [1, 2, 3, 4, 5, 6].map(season => ({ season, videos: 8, episodes: 8, quality_counts: qualityCounts }));
    expect(formatSeasons(seasons)).toBe('S01–S06（6 季）');
    expect(formatSeasons([...seasons.slice(0, 5), { ...seasons[0], season: 9 }])).toBe('S01 · S02 · S03 等 6 季');
  });
});

describe('candidate inventory and independent background inspection', () => {
  it.each([undefined, false])('never adds background requests without explicit capability %s', async flag => {
    fixture(path => path.endsWith('/sources') ? { candidates: sourceRows(8), batch_inspect_available: flag } : {});
    await openWork();
    click('cinemaSourcesButton');
    await screen.findByText('候选分享7');
    expect(count('/inspect-batch')).toBe(0);
    expect(document.querySelector('.cinema-inspect-bar')).toBeNull();
  });
  it('seeds cached rows, inspects only the first five unchecked shares, and continues with five', async () => {
    const rows = sourceRows(11);
    const saved = { ...source, token: 'saved', name: '已存文件', reuse_saved: true };
    const cached = { ...source, token: 'cached', name: '缓存分享', inspection_state: 'matched', match_count: 3, summary: shareSummary };
    fixture((path, options) => {
      if (path.endsWith('/sources')) return { candidates: [saved, cached, ...rows], batch_inspect_available: true };
      if (path.endsWith('/inspect-batch')) return { results: JSON.parse(String(options?.body)).tokens.map((token: string) => ({
        token, state: 'matched', match_count: 1, summary: shareSummary, quality: { tier: '4k' },
      })) };
      return {};
    });
    await openWork();
    click('cinemaSourcesButton');
    await waitFor(() => expect(document.querySelector('.cinema-inspect-bar')?.textContent).toContain('已预检 6/12'));
    expect(sourceTable().textContent).toContain('找到 3 个文件');
    const sent = () => request.mock.calls.filter(([path]) => String(path).endsWith('/inspect-batch')).map(([, options]) => JSON.parse(options.body).tokens);
    expect(sent()).toEqual([rows.slice(0, 5).map(row => row.token)]);
    fireEvent.click(screen.getByRole('button', { name: '继续预检 5 条' }));
    await waitFor(() => expect(document.querySelector('.cinema-inspect-bar')?.textContent).toContain('已预检 11/12'));
    expect(sent()[1]).toEqual(rows.slice(5, 10).map(row => row.token));
    expect(sourceTable().querySelectorAll('.source-inventory-meta')).toHaveLength(11);
  });
  it('waits for batch inspection and submits a confirmed candidate', async () => {
    const batch = deferred<unknown>();
    const rows = sourceRows(2);
    fixture((path, options) => path.endsWith('/sources') ? { candidates: rows, batch_inspect_available: true }
      : path.endsWith('/inspect-batch') ? batch.promise
      : path.endsWith('/add') ? { job: 'confirmed-batch' } : {});
    await openWork();
    click('cinemaSmart');
    await waitFor(() => expect(count('/inspect-batch')).toBe(1));
    expect(count('/add')).toBe(0);
    expect(document.querySelector('.cinema-inspect-bar')?.textContent).toContain('正在预检');
    batch.resolve({ results: rows.map((row, index) => ({
      token: row.token, state: index === 0 ? 'missing' : 'matched',
      match_count: index === 0 ? 0 : 1, summary: shareSummary,
    })) });
    await waitFor(() => expect(count('/add')).toBe(1));
    const add = request.mock.calls.find(([path]) => String(path).endsWith('/add'));
    expect(JSON.parse(String(add?.[1]?.body)).token).toBe(rows[1].token);
    await waitFor(() => expect(document.querySelector('.cinema-inspect-bar')?.textContent).toContain('已预检 2/2'));
  });
  it('submits immediately for reuse_saved without waiting for batch inspection rounds', async () => {
    const batch = deferred<unknown>();
    const rows = sourceRows(12).map((row, index) => index === 0 ? { ...row, reuse_saved: true } : row);
    fixture(path => path.endsWith('/sources') ? { candidates: rows, batch_inspect_available: true }
      : path.endsWith('/inspect-batch') ? batch.promise
      : path.endsWith('/add') ? { job: 'instant-saved' } : {});
    await openWork();
    click('cinemaSmart');
    await waitFor(() => expect(count('/add')).toBe(1));
    const add = request.mock.calls.find(([path]) => String(path).endsWith('/add'));
    expect(JSON.parse(String(add?.[1]?.body)).token).toBe(rows[0].token);
    expect(count('/inspect-batch')).toBe(1);
  });
  it('stops batch inspection early once the first batch finds a matched candidate', async () => {
    const rows = sourceRows(15);
    fixture((path, options) => {
      if (path.endsWith('/sources')) return { candidates: rows, batch_inspect_available: true };
      if (path.endsWith('/inspect-batch')) {
        const tokens: string[] = JSON.parse(String(options?.body)).tokens;
        return { results: tokens.map((token, index) => ({
          token, state: index === 0 ? 'matched' : 'missing',
          match_count: index === 0 ? 1 : 0, summary: shareSummary,
        })) };
      }
      if (path.endsWith('/add')) return { job: 'early-stop-batch' };
      return {};
    });
    await openWork();
    click('cinemaSmart');
    await waitFor(() => expect(count('/add')).toBe(1));
    expect(count('/inspect-batch')).toBe(1);
    const add = request.mock.calls.find(([path]) => String(path).endsWith('/add'));
    expect(JSON.parse(String(add?.[1]?.body)).token).toBe(rows[0].token);
  });
  it('does not show check-more warning when smart playback finds zero candidates', async () => {
    fixture(path => path.endsWith('/sources') ? { candidates: [], batch_inspect_available: true } : {});
    await openWork();
    click('cinemaSmart');
    await waitFor(() => expect(count('/sources')).toBe(1));
    expect(count('/add')).toBe(0);
    expect(document.body.textContent).not.toContain('可检查更多候选后再点播');
  });
  it('allows foreground inspection and prevents an older batch from replacing its files or summary', async () => {
    const batch = deferred<unknown>();
    fixture(path => path.endsWith('/sources') ? { candidates: [source], batch_inspect_available: true }
      : path.endsWith('/inspect-batch') ? batch.promise : path.endsWith('/files') ? {
        state: 'matched', files: [{ ...source, token: 'exact-file', name: '精确叶文件' }], summary: shareSummary, tree: shareTree,
      } : {});
    await openWork();
    click('cinemaSourcesButton');
    fireEvent.click(await screen.findByRole('button', { name: '检查包内文件' }));
    await screen.findByText('精确叶文件');
    batch.resolve({ results: [{ token: source.token, state: 'dead', match_count: 0 }] });
    await waitFor(() => expect(document.querySelector('.cinema-inspect-bar button[aria-busy]')).toBeNull());
    expect(document.querySelector('#cinemaSources')?.textContent).toContain('找到 1 个文件');
    expect(document.querySelector('#cinemaFiles')?.textContent).toContain('全包清晰度');
    expect(document.querySelector('#cinemaFilesTable')?.textContent).toContain('精确叶文件');
  });
  it('records batch failure per row and releases controls for a manual retry', async () => {
    fixture(path => {
      if (path.endsWith('/sources')) return { candidates: [source], batch_inspect_available: true };
      if (path.endsWith('/inspect-batch')) throw new Error('合成批量失败');
      if (path.endsWith('/files')) return { files: [], state: 'zip_only', summary: { ...shareSummary, status: 'zip_only' } };
      return {};
    });
    await openWork();
    click('cinemaSourcesButton');
    await screen.findByText(source.name);
    await waitFor(() => expect(sourceTable().textContent).toContain('检查失败'));
    fireEvent.click(screen.getByRole('button', { name: '检查包内文件' }));
    await waitFor(() => expect(sourceTable().textContent).toContain('仅压缩包'));
    click('cinemaFilesClose');
    expect((screen.getByRole('button', { name: '点播此源' }) as HTMLButtonElement).disabled).toBe(true);
  });
  it.each(['episode', 'variant', 'season', 'work', 'unmount'])('aborts and ignores stale batches after %s changes', async change => {
    const batch = deferred<unknown>();
    fixture(path => path.endsWith('/sources') ? { candidates: [source], batch_inspect_available: true }
      : path.endsWith('/inspect-batch') ? batch.promise : {});
    const mounted = render(<CinemaPage />);
    fireEvent.click(await screen.findByRole('button', { name: item.title }));
    await screen.findByRole('button', { name: '第 1 集 第一集' });
    click('cinemaSourcesButton');
    await waitFor(() => expect(count('/inspect-batch')).toBe(1));
    const batchSignal = request.mock.calls.find(([path]) => String(path).endsWith('/inspect-batch'))![1].signal as AbortSignal;
    if (change === 'episode') fireEvent.click(screen.getByRole('button', { name: '第 2 集 第二集' }));
    if (change === 'variant') fireEvent.change(document.getElementById('cinemaVariant')!, { target: { value: 'hdr' } });
    if (change === 'season') fireEvent.change(document.getElementById('cinemaSeason')!, { target: { value: '1' } });
    if (change === 'work') {
      window.history.back();
      await waitFor(() => expect(document.getElementById('cinemaWork')!.hidden).toBe(true));
    }
    if (change === 'unmount') mounted.unmount();
    expect(batchSignal.aborted).toBe(true);
    batch.resolve({ results: [{ token: source.token, state: 'matched', match_count: 99, summary: shareSummary }] });
    await new Promise(resolve => setTimeout(resolve, 0));
    expect(document.querySelector('.cinema-inspect-bar')).toBeNull();
    expect(document.querySelector('#cinemaSources')?.textContent || '').not.toContain('99');
  });
  it('retains each candidate inspection when a second share is opened', async () => {
    const rows = sourceRows(2);
    fixture((path, options) => path.endsWith('/sources') ? { candidates: rows } : path.endsWith('/files') ? {
      files: JSON.parse(String(options?.body)).token === rows[0].token ? [{ ...source, name: '第一分享文件' }] : [],
    } : {});
    await openWork();
    click('cinemaSourcesButton');
    fireEvent.click((await screen.findAllByRole('button', { name: '检查包内文件' }))[0]);
    await screen.findByText('第一分享文件');
    click('cinemaFilesClose');
    fireEvent.click(screen.getAllByRole('button', { name: '检查包内文件' })[1]);
    await screen.findByText('未找到当前集文件');
    click('cinemaFilesClose');
    expect(sourceTable().textContent).toContain('找到 1 个文件');
    expect(sourceTable().textContent).toContain('没有匹配文件');
    expect((screen.getAllByRole('button', { name: '点播此源' })[0] as HTMLButtonElement).disabled).toBe(false);
    expect((screen.getAllByRole('button', { name: '点播此源' })[1] as HTMLButtonElement).disabled).toBe(true);
  });
  it('keeps saved files first, sorts resolved matches by tier, and filters without losing rows', async () => {
    const rows: Source[] = [
      { token: 'dead', name: '失效源', inspection_state: 'dead' }, { token: 'unchecked', name: '未检查源' },
      ...(['sd', '720p', '1080p', '2k', '4k', 'unknown'] as const).map(tier => ({
        token: tier, name: `匹配-${tier}`, quality: { tier }, inspection_state: 'matched' as const, match_count: 2,
      })), { token: 'saved', name: '已存文件', reuse_saved: true },
    ];
    fixture(path => path.endsWith('/sources') ? { candidates: rows } : {});
    await openWork();
    click('cinemaSourcesButton');
    fireEvent.click(await screen.findByRole('button', { name: '按画质排序' }));
    expect(candidateNames()).toEqual(['已存文件', '匹配-4k', '匹配-2k', '匹配-1080p', '匹配-720p', '匹配-sd', '匹配-unknown', '未检查源', '失效源']);
    const toggle = screen.getByRole('button', { name: '仅看有匹配' });
    fireEvent.click(toggle);
    expect(toggle.getAttribute('aria-pressed')).toBe('true');
    expect(candidateNames()).not.toContain('失效源');
    expect(candidateNames()).not.toContain('未检查源');
    fireEvent.click(toggle);
    expect(candidateNames()).toHaveLength(rows.length);
  });
  it.each<InspectionState>(['missing', 'dead', 'zip_only', 'empty_media'])('disables playback of cached %s rows', async state => {
    fixture(path => path.endsWith('/sources') ? { candidates: [{ ...source, inspection_state: state }] } : {});
    await openWork();
    click('cinemaSourcesButton');
    const play = await screen.findByRole('button', { name: '点播此源' });
    expect((play as HTMLButtonElement).disabled).toBe(true);
    expect(play.title).toContain('无法点播');
    fireEvent.click(play);
    expect(count('/add')).toBe(0);
  });
});

describe('profile dialogs and strictly read-only recursive trees', () => {
  it('shows summary, path and duration, and supports keyboard tabs with no tree playback actions', async () => {
    fixture(path => path.endsWith('/sources') ? { candidates: [source] } : path.endsWith('/files') ? {
      files: [{ ...source, name: '精确文件.mkv', path: '版本/1080P/精确文件.mkv', duration: 5996 }],
      summary: { ...shareSummary, truncated: true, truncation_reason: 'max_dirs', pending_count: 1,
        runtime_minutes: 94, duration_warnings: 1,
        reasons: [{ code: 'unknown_platform', count: 1 }] }, tree: shareTree, state: 'matched',
    } : {});
    await openWork();
    click('cinemaSourcesButton');
    const trigger = await screen.findByRole('button', { name: '检查包内文件' });
    fireEvent.click(trigger);
    await screen.findByText('精确文件.mkv');
    const dialog = document.getElementById('cinemaFiles')!;
    expect(dialog.textContent).toContain('全包清晰度');
    expect(dialog.textContent).toContain('本季清晰度');
    expect(dialog.textContent).toContain('部分扫描');
    expect(dialog.textContent).toContain('有 1 个文件待确认');
    expect(dialog.textContent).toContain('发行平台尚未识别');
    expect(dialog.textContent).toContain('参考片长 94 分钟');
    expect(dialog.textContent).toContain('覆盖季：S01(8) · S02(10) · S05(12)');
    expect(document.getElementById('cinemaFileList')?.textContent).toContain('版本/1080P/精确文件.mkv');
    expect(document.getElementById('cinemaFileList')?.textContent).toContain('100 分钟');
    const matchTab = screen.getByRole('tab', { name: '当前集匹配（1）' });
    fireEvent.keyDown(matchTab, { key: 'ArrowRight' });
    const treeTab = screen.getByRole('tab', { name: '全部文件树（2）' });
    expect(treeTab.getAttribute('aria-selected')).toBe('true');
    expect(document.activeElement).toBe(treeTab);
    const treePanel = document.getElementById('cinemaTreePanel')!;
    expect(treePanel.textContent).toContain('当前集匹配');
    expect(treePanel.textContent).toContain('季号不符');
    expect(treePanel.querySelector('details')?.open).toBe(true);
    expect(treePanel.querySelectorAll('button, a, input, select')).toHaveLength(0);
    expect(document.getElementById('cinemaFileList')?.hidden).toBe(true);
    fireEvent.keyDown(treeTab, { key: 'Home' });
    expect(matchTab.getAttribute('aria-selected')).toBe('true');
    click('cinemaFilesClose');
    await waitFor(() => expect(document.activeElement).toBe(trigger));
    expect(count('/add')).toBe(0);
  });
  it('opens raw inspection immediately, updates cached quality, and restores focus on cancel', async () => {
    const result = deferred<unknown>();
    fixture(path => path.includes('/raw-search?') ? { items: [{ ...source, share_url: 'https://pan.quark.cn/s/synthetic' }] }
      : path.endsWith('/raw-files') ? result.promise : {});
    render(<CinemaPage />);
    await screen.findByRole('button', { name: item.title });
    await act(async () => { await visitCinema({ section: 'today', search: true }); });
    fireEvent.input(document.getElementById('cinemaKeyword')!, { target: { value: '分享' } });
    click('cinemaRawSearch');
    const trigger = await screen.findByRole('button', { name: '检查网盘分享包内文件' });
    fireEvent.click(trigger);
    expect(document.getElementById('cinemaRawFiles')?.hasAttribute('open')).toBe(true);
    expect(document.getElementById('cinemaRawFiles')?.textContent).toContain('正在检查分享');
    result.resolve({ name: source.name, share_url: 'https://pan.quark.cn/s/synthetic', state: 'matched',
      summary: shareSummary, tree: shareTree, quality: { tier: '4k', label: '4K (3840×2160)·夸克信息' } });
    await waitFor(() => expect(document.getElementById('cinemaRawFiles')?.textContent).toContain('全包清晰度'));
    expect(document.querySelector('#cinemaRawFiles .cinema-file-tree')).toBeTruthy();
    expect(document.querySelector('#cinemaRawFiles .cinema-file-tree button')).toBeNull();
    expect(document.getElementById('cinemaRawTable')?.textContent).toContain('4K×12');
    expect(document.getElementById('cinemaRawTable')?.textContent).toContain('4K (3840×2160)·夸克信息');
    fireEvent(document.getElementById('cinemaRawFiles')!, new Event('cancel', { cancelable: true }));
    await waitFor(() => expect(document.getElementById('cinemaRawFiles')).toBeNull());
    expect(document.activeElement).toBe(trigger);
    expect(count('/add')).toBe(0);
    expect(JSON.parse(request.mock.calls.find(([path]) => String(path).endsWith('/raw-files'))![1].body)).toEqual({ token: source.token });
  });
  it('ignores a raw inspection after clearing or starting a new search', async () => {
    const result = deferred<unknown>();
    fixture(path => path.includes('/raw-search?') ? { items: [{ ...source, share_url: 'https://pan.quark.cn/s/synthetic' }] }
      : path.endsWith('/raw-files') ? result.promise : {});
    render(<CinemaPage />);
    await screen.findByRole('button', { name: item.title });
    await act(async () => { await visitCinema({ section: 'today', search: true }); });
    fireEvent.input(document.getElementById('cinemaKeyword')!, { target: { value: '分享' } });
    click('cinemaRawSearch');
    fireEvent.click(await screen.findByRole('button', { name: '检查网盘分享包内文件' }));
    click('cinemaRawFilesClose');
    click('cinemaClearSearch');
    const signal = request.mock.calls.find(([path]) => String(path).endsWith('/raw-files'))![1].signal as AbortSignal;
    expect(signal.aborted).toBe(true);
    result.resolve({ state: 'matched', summary: shareSummary, tree: shareTree });
    await new Promise(resolve => setTimeout(resolve, 0));
    expect(document.getElementById('cinemaRawFiles')).toBeNull();
    expect(document.getElementById('cinemaRawTable')).toBeNull();
  });
  it('shows raw errors locally and supports a read-only retry', async () => {
    let fail = true;
    fixture(path => {
      if (path.includes('/raw-search?')) return { items: [{ ...source, share_url: 'https://pan.quark.cn/s/synthetic' }] };
      if (path.endsWith('/raw-files')) {
        if (fail) throw new Error('合成只读检查失败');
        return { state: 'empty_media', summary: { ...shareSummary, total_videos: 0 }, tree: [] };
      }
      return {};
    });
    render(<CinemaPage />);
    await screen.findByRole('button', { name: item.title });
    await act(async () => { await visitCinema({ section: 'today', search: true }); });
    fireEvent.input(document.getElementById('cinemaKeyword')!, { target: { value: '分享' } });
    click('cinemaRawSearch');
    fireEvent.click(await screen.findByRole('button', { name: '检查网盘分享包内文件' }));
    await screen.findByText('合成只读检查失败');
    fail = false;
    fireEvent.click(screen.getByRole('button', { name: '重新检查包内文件' }));
    await waitFor(() => expect(document.getElementById('cinemaRawFiles')?.textContent).toContain('无视频文件'));
    expect(count('/raw-files')).toBe(2);
    expect(count('/add')).toBe(0);
  });
});

describe('on-demand deep source search', () => {
  it.each([false, true])('offers deep search for empty or populated results: %s', async populated => {
    fixture((path, options) => {
      if (path.endsWith('/sources')) {
        const deep = JSON.parse(String(options?.body)).deep === true;
        return { candidates: deep || populated ? [source] : [], can_deep_search: !deep, deep_searched: deep };
      }
      return {};
    });
    await openWork();
    click('cinemaSourcesButton');
    fireEvent.click(await screen.findByRole('button', { name: '深度查源' }));
    await screen.findByText('已深度查源');
    expect(count('/sources')).toBe(2);
    expect(screen.queryByRole('button', { name: '深度查源' })).toBeNull();
    const calls = request.mock.calls.filter(([path]) => String(path).endsWith('/sources'));
    expect(JSON.parse(calls[0][1].body).deep).toBeUndefined();
    expect(JSON.parse(calls[1][1].body).deep).toBe(true);
  });

  it('automatically deep searches after failed batch checks and submits the new match', async () => {
    fixture((path, options) => {
      const payload = options?.body ? JSON.parse(String(options.body)) : {};
      if (path.endsWith('/sources')) return {
        candidates: [{ ...source, token: payload.deep ? 'deep-source' : 'fast-source' }],
        batch_inspect_available: true, can_deep_search: !payload.deep, deep_searched: Boolean(payload.deep),
      };
      if (path.endsWith('/inspect-batch')) return { results: payload.tokens.map((token: string) => ({
        token, state: token === 'deep-source' ? 'matched' : 'missing', match_count: token === 'deep-source' ? 1 : 0,
      })) };
      if (path.endsWith('/add')) return { job: 'deep-ready' };
      return {};
    });
    await openWork();
    click('cinemaSmart');
    await waitFor(() => expect(count('/add')).toBe(1));
    expect(count('/sources')).toBe(2);
    expect(count('/inspect-batch')).toBe(2);
    const add = request.mock.calls.find(([path]) => String(path).endsWith('/add'));
    expect(JSON.parse(add![1].body).token).toBe('deep-source');
  });

  it('skips an incomplete or unconfirmed candidate even when it has a preview match', async () => {
    fixture(path => path.endsWith('/sources') ? {
      candidates: [
        { ...source, token: 'preview-only', inspection_state: 'matched', match_count: 1,
          summary: { ...shareSummary, truncated: true, can_auto_select: false } },
        { ...source, token: 'confirmed', inspection_state: 'matched', match_count: 1,
          summary: { ...shareSummary, can_auto_select: true } },
      ],
      batch_inspect_available: true,
    } : path.endsWith('/add') ? { job: 'confirmed-job' } : {});
    await openWork();
    click('cinemaSmart');
    await waitFor(() => expect(count('/add')).toBe(1));
    const add = request.mock.calls.find(([path]) => String(path).endsWith('/add'));
    expect(JSON.parse(add![1].body).token).toBe('confirmed');
  });

  it('does not deep search when the fast batch finds a match', async () => {
    fixture(path => path.endsWith('/sources') ? {
      candidates: [{ ...source, inspection_state: 'matched', match_count: 1 }],
      batch_inspect_available: true, can_deep_search: true,
    } : path.endsWith('/add') ? { job: 'fast-ready' } : {});
    await openWork();
    click('cinemaSmart');
    await waitFor(() => expect(count('/add')).toBe(1));
    expect(count('/sources')).toBe(1);
  });

  it('locks episode changes during deep search and clears deep capability on the next episode', async () => {
    const pending = deferred<unknown>();
    fixture((path, options) => path.endsWith('/sources')
      ? JSON.parse(String(options?.body)).deep ? pending.promise : { candidates: [], can_deep_search: true }
      : {});
    await openWork();
    click('cinemaSourcesButton');
    fireEvent.click(await screen.findByRole('button', { name: '深度查源' }));
    const next = screen.getByRole('button', { name: '第 2 集 第二集' });
    expect(next.hasAttribute('disabled')).toBe(true);
    pending.resolve({ candidates: [source], deep_searched: true, can_deep_search: true });
    await waitFor(() => expect(next.hasAttribute('disabled')).toBe(false));
    expect(screen.getByText('已深度查源')).toBeTruthy();
    fireEvent.click(next);
    await waitFor(() => expect(screen.queryByText('已深度查源')).toBeNull());
    expect(screen.queryByRole('button', { name: '深度查源' })).toBeNull();
    expect(count('/add')).toBe(0);
  });
});
