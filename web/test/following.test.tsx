import { beforeEach, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/preact';
import { Following } from '../src/pages/cinema/Following';
import { resetCinemaHistory } from '../src/state/cinemaHistory';

const request = vi.hoisted(() => vi.fn());
vi.mock('../src/core/http', () => ({ api: request }));

beforeEach(() => {
  request.mockReset();
  resetCinemaHistory('following');
});

function mount() {
  const refresh = vi.fn();
  const open = vi.fn();
  render(<Following items={[
    { id: 1, title: '回声', media_type: 'tv', season: 0, next_air_date: '9999-12-31' },
    { id: 2, title: '有风的季节', media_type: 'tv', season: 3, variety: true, next_air_date: '2001-03-04' },
  ]} loading={false} onRefresh={refresh} openWork={open} poster={() => null} />);
  return { refresh, open };
}

const switchTo = (name: string) => fireEvent.click(screen.getByRole('tab', { name }));

it('keeps season identity and never infers an active subscription from a saved title', () => {
  const { refresh, open } = mount();
  expect(screen.queryByText(/自动检查已开启|9999-12-31/)).toBeNull();
  expect(screen.getByText('排期 2001-03-04')).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: /查看季集.*回声.*特别篇/ }));
  expect(open).toHaveBeenCalledWith(expect.objectContaining({ id: 1, season: 0 }), expect.any(String));
  fireEvent.click(screen.getByLabelText('刷新在看作品'));
  expect(refresh).toHaveBeenCalledOnce();
  expect(request).not.toHaveBeenCalled();
});

it('groups dates without dropping seasons, keeps server order on ties, and leaves unknown dates last', async () => {
  request.mockResolvedValue({ calendar: [
    { title: '未定', next_air_date: '2025-02-29' },
    { title: '新作', season: 2, next_air_date: '2098-01-02', typical_air_hour: 0 },
    { title: '旧作', next_air_date: '2000-01-02', is_user_watching: true },
    { title: '新作', season: 1, next_air_date: '2098-01-02' },
    { title: '首播', next_air_date: '2098-01-01' },
  ] });
  mount();
  switchTo('追更日历');
  await screen.findByText('日期待确认');
  expect(screen.getAllByRole('listitem').map(el => el.querySelector('strong')?.textContent))
    .toEqual(['首播', '新作', '新作', '旧作', '未定']);
  expect(screen.getAllByText('2098-01-02')).toHaveLength(1);
  expect(screen.getAllByRole('listitem')[1]?.textContent).toContain('第 2 季');
  expect(screen.getByText('常见 00:00')).toBeTruthy();
  switchTo('在看作品');
  switchTo('追更日历');
  expect(request).toHaveBeenCalledOnce();
});

it('excludes stale schedules after seven local calendar days and opens the right season', async () => {
  const ago = (days: number) => {
    const now = new Date();
    return new Date(Date.UTC(now.getFullYear(), now.getMonth(), now.getDate() - days)).toISOString().slice(0, 10);
  };
  request.mockResolvedValue({ calendar: [
    { title: '上周', tmdb_id: 31, season: 2, cat: '综艺', next_air_date: ago(7) },
    { title: '陈旧', tmdb_id: 32, next_air_date: ago(8) },
    { title: '旧剧', tmdb_id: 33, next_air_date: '9999-12-31', is_user_watching: true },
    { title: '完结', tmdb_id: 34, lane: 'retired', next_air_date: ago(1) },
    { title: '未知日期', tmdb_id: 0 },
  ] });
  const { open } = mount();
  switchTo('追更日历');
  fireEvent.click(await screen.findByRole('button', { name: /上周.*第 2 季/ }));
  expect(open).toHaveBeenCalledWith({
    id: 31, media_type: 'tv', title: '上周', cat: '综艺', season: 2, variety: true, poster: '',
  }, '#calendar-work-31-2');
  expect(screen.getByRole('button', { name: '有效排期' }).getAttribute('aria-pressed')).toBe('true');
  expect(screen.queryByText(/陈旧|完结|旧剧/)).toBeNull();
  expect(screen.getByText('未知日期').closest('button')).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: '全部日历' }));
  expect(screen.getByText('陈旧')).toBeTruthy();
  const group = screen.getByRole('heading', { name: '已完结' }).closest('section')!;
  expect(group.querySelectorAll('li')).toHaveLength(2);
  expect(group.textContent).toContain('旧剧');
  expect(screen.getByText('日期待确认').closest('section')!.querySelectorAll('li')).toHaveLength(1);
  expect(request).toHaveBeenCalledOnce();
});

it('refreshes discovery and calendar together and stays busy until both finish', async () => {
  request.mockResolvedValueOnce({ calendar: [{ title: '旧排期' }] })
    .mockResolvedValueOnce({ calendar: [{ title: '新排期' }] });
  const refresh = vi.fn();
  const page = (loading: boolean) => <Following items={[]} loading={loading}
    onRefresh={refresh} openWork={vi.fn()} poster={() => null} />;
  const { rerender } = render(page(false));
  switchTo('追更日历');
  await screen.findByText('旧排期');
  const button = document.querySelector<HTMLButtonElement>('#cinemaRefresh')!;
  fireEvent.click(button);
  expect(refresh).toHaveBeenCalledOnce();
  expect(request.mock.calls.map(call => call[0])).toEqual(Array(2).fill('/api/admin/staging?include_retired=1'));
  expect(button.disabled).toBe(true);
  expect(button.querySelector('.is-spinning')).toBeTruthy();
  rerender(page(true));
  await screen.findByText('新排期');
  expect(screen.queryByText('旧排期')).toBeNull();
  expect(button.disabled).toBe(true);
  expect(button.querySelector('.is-spinning')).toBeTruthy();
  rerender(page(false));
  expect(button.disabled).toBe(false);
  expect(button.querySelector('.is-spinning')).toBeNull();
});

it('distinguishes load failure, empty calendar and stale rows after refresh', async () => {
  request.mockRejectedValueOnce(new Error('offline'))
    .mockResolvedValueOnce({ calendar: [{ title: '合成日程' }] })
    .mockRejectedValueOnce(new Error('offline'))
    .mockResolvedValueOnce({ calendar: [] });
  const { refresh } = mount();
  switchTo('追更日历');
  await screen.findByText('暂时无法读取追更日历。');
  expect(screen.queryByText('目前没有追更日程安排。')).toBeNull();
  fireEvent.click(screen.getByText('重试'));
  await screen.findByText('合成日程');
  fireEvent.click(screen.getByLabelText('刷新追更日历'));
  await screen.findByText('刷新失败，仍显示上次的日历。');
  expect(screen.getByText('合成日程')).toBeTruthy();
  fireEvent.click(screen.getByText('重试'));
  await screen.findByText('目前没有追更日程安排。');
  expect(screen.queryByText('合成日程')).toBeNull();
  expect(refresh).toHaveBeenCalledOnce();
  expect(request.mock.calls.map(call => call[0])).toEqual(Array(4).fill('/api/admin/staging?include_retired=1'));
});
