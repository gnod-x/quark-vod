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
    { title: '旧作', next_air_date: '2000-01-02' },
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
  expect(refresh).not.toHaveBeenCalled();
  expect(request.mock.calls.map(call => call[0])).toEqual(Array(4).fill('/api/admin/staging'));
});
