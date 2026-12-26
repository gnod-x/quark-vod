import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/preact';
import { useState } from 'preact/hooks';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import OperationEditor from '../src/pages/enhance/OperationEditor';
import MemoryDisclosure from '../src/pages/enhance/MemoryDisclosure';
import AutomationPage from '../src/pages/tasks/AutomationPage';
import TransfersPage from '../src/pages/tasks/TransfersPage';
import RunDetailCard from '../src/pages/tasks/RunDetailCard';
import { emptyScope, normalizeEpisodes, registeredScope, type Operation, type ScopeState } from '../src/pages/enhance/types';

const mocks = vi.hoisted(() => ({ request: vi.fn(), confirm: vi.fn(), navigate: vi.fn(), notify: vi.fn(), scroll: vi.fn() }));
vi.mock('../src/core/http', () => ({ api: mocks.request }));
vi.mock('../src/core/scroll', () => ({ scrollToListStart: mocks.scroll }));
vi.mock('../src/state/dialog', () => ({ confirmDialog: mocks.confirm }));
vi.mock('../src/state/router', () => ({ navigate: mocks.navigate }));
vi.mock('../src/state/feedback', () => ({ notify: mocks.notify }));
const settings = () => ({ revision: 7, enabled: false, timezone: 'Asia/Shanghai', source: 'server', ai: { enabled: false, base_url: '', primary_model: '', fallback_models: [], reasoning: {} }, tasks: { digest: { enabled: false, schedules: ['0 8 * * *'],
  timeout_seconds: 300 }, auto_sync: { enabled: false, schedules: ['0 2 * * *'], timeout_seconds: 3600 } } });
const scope: ScopeState = { work: { key: 'registered-work', title: '合成剧集', media_type: 'tv' }, season: '2', episode: '3', seasons: new Map([[2, [3, 4]], [4, [1]]]) };
const op: Operation = { id: 'skip_rule', title: '片头片尾规则', scopes: ['work', 'season', 'episode'], preview: true, parameters: { properties: { intro_end: { type: 'number', default: 0, min: 0, max: 3600 } } } };
const preview = () => ({ preview_id: 'frozen-1', summary: { files_checked: 1 }, changes: [], warnings: [], executable: true, expires_at: new Date(Date.now() + 15 * 60_000).toISOString() });
function editor() { return render(<OperationEditor operation={op} scope={scope} kind="episode" onKind={() => {}} onScope={() => {}} onClose={() => {}} />); }
function bodyAt(path: string) {
  const found = mocks.request.mock.calls.find(([url]) => url === path);
  return found?.[1]?.body ? JSON.parse(found[1].body as string) as Record<string, unknown> : undefined;
}
async function settle() { await act(async () => { await Promise.resolve(); await Promise.resolve(); }); }
beforeEach(() => {
  mocks.request.mockReset(); mocks.confirm.mockReset().mockResolvedValue(true);
  mocks.navigate.mockReset().mockResolvedValue(true); mocks.notify.mockReset(); mocks.scroll.mockReset();
  Object.defineProperty(document, 'hidden', { configurable: true, value: false });
});
afterEach(() => { cleanup(); vi.useRealTimers(); });

describe('registered maintenance scopes and frozen preview', () => {
  it('accepts only server registered season/episode pairs including season zero', () => {
    const normalized = normalizeEpisodes({ key: 'w', title: 't', season: 0 }, [1, { season: 4, episode: 2 }, { season: 4, episode: 2 }, { season: 2, episode: -1 }]);
    expect([...normalized]).toEqual([[0, [1]], [4, [2]]]);
    expect(registeredScope('episode', scope, ['episode'])).toEqual({ work_key: 'registered-work', season: 2, episode: 3 });
    expect(() => registeredScope('episode', { ...scope, episode: '99' }, ['episode'])).toThrow('已登记集数');
    expect(() => registeredScope('season', { ...scope, season: '99' }, ['season'])).toThrow('已登记季号');
    expect(() => registeredScope('work', emptyScope(), ['work'])).toThrow('已登记作品');
  });
  it('requires explicit consent and posts revision with the same frozen identity', async () => {
    mocks.request.mockImplementation(async (path: string) => path.endsWith('/preview') ? preview() : path === '/api/admin/automation' ? { revision: 7 } : { run_id: 'run-1' });
    editor(); fireEvent.click(screen.getByText('生成只读预检')); await screen.findByText('确认执行');
    const execute = screen.getByText('确认执行') as HTMLButtonElement;
    expect(execute.disabled).toBe(true);
    fireEvent.click(screen.getByLabelText('我已核对作品范围、差异与警告，确认执行此次操作')); fireEvent.click(execute);
    await waitFor(() => expect(mocks.navigate).toHaveBeenCalledWith('#tasks/run-1'));
    expect(bodyAt('/api/admin/workbench/preview')).toEqual({ operation_id: 'skip_rule', scope: { work_key: 'registered-work', season: 2, episode: 3 }, parameters: { intro_end: 0 } });
    expect(bodyAt('/api/admin/workbench/run')).toMatchObject({ preview_id: 'frozen-1', revision: 7 });
    expect(String(bodyAt('/api/admin/workbench/run')?.idempotency_key).length).toBeGreaterThanOrEqual(8);
  });
  it('invalidates a pending preview immediately when a parameter changes', async () => {
    let resolve: (value: unknown) => void = () => {};
    mocks.request.mockImplementation(() => new Promise(value => { resolve = value; }));
    const view = editor(); fireEvent.click(screen.getByText('生成只读预检'));
    fireEvent.input(view.container.querySelector('[name="intro_end"]') as HTMLInputElement, { target: { value: '85' } });
    await act(async () => resolve(preview()));
    expect(screen.queryByText('确认执行')).toBeNull();
  });
  it('expires the consent and blocks execution after the countdown reaches zero', async () => {
    mocks.request.mockResolvedValue({ ...preview(), expires_at: new Date(Date.now() + 1000).toISOString() });
    editor(); fireEvent.click(screen.getByText('生成只读预检')); await screen.findByText('确认执行');
    fireEvent.click(screen.getByLabelText('我已核对作品范围、差异与警告，确认执行此次操作'));
    vi.useFakeTimers(); vi.setSystemTime(Date.now() + 2000); await act(async () => { await vi.advanceTimersByTimeAsync(1100); });
    // The interval was scheduled with real timers; rerender at the advanced clock to flush the deadline.
    vi.useRealTimers(); await new Promise(resolve => setTimeout(resolve, 1050)); await settle();
    expect((screen.getByText('确认执行') as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByLabelText('我已核对作品范围、差异与警告，确认执行此次操作') as HTMLInputElement).checked).toBe(false);
  });
  it('blocks a run when scope changes while the revision is being read', async () => {
    let revision: (value: unknown) => void = () => {};
    mocks.request.mockImplementation((path: string) => path.endsWith('/preview') ? Promise.resolve(preview()) : path === '/api/admin/automation' ? new Promise(resolve => { revision = resolve; }) : Promise.resolve({ run_id: 'bad' }));
    function Harness() { const [value, setValue] = useState(scope); return <><button onClick={() => setValue({ ...value, episode: '4' })}>切换登记集</button><OperationEditor operation={op} scope={value} kind="episode" onKind={() => {}} onScope={setValue} onClose={() => {}} /></>; }
    render(<Harness />); fireEvent.click(screen.getByText('生成只读预检')); await screen.findByText('确认执行');
    fireEvent.click(screen.getByLabelText('我已核对作品范围、差异与警告，确认执行此次操作')); fireEvent.click(screen.getByText('确认执行')); await settle();
    fireEvent.click(screen.getByText('切换登记集')); await act(async () => revision({ revision: 7 }));
    expect(mocks.request.mock.calls.some(([path]) => path === '/api/admin/workbench/run')).toBe(false);
  });
});

describe('transfer filter scrolling', () => {
  const rows = (title = '原转存列表') => ({
    items: [{ id: 1, title, status: 'failed' }], total: 1, page: 1, size: 30,
  });
  it('posts the exact preheat scope as JSON and confirms submission', async () => {
    mocks.request.mockResolvedValueOnce({
      ...rows(), items: [{ ...rows().items[0], cat: '剧集', season: 2, episode: 7, variant: 'hdr' }],
    }).mockResolvedValueOnce({ ok: true, status: 'queued' });
    render(<TransfersPage />);
    fireEvent.click(await screen.findByRole('button', { name: '预热' }));
    await settle();
    expect(mocks.request).toHaveBeenCalledWith('/preheat', expect.objectContaining({ method: 'POST' }));
    expect(bodyAt('/preheat')).toEqual({ cat: '剧集', t: '原转存列表', s: 2, e: 7, variant: 'hdr' });
    expect(mocks.notify).toHaveBeenCalledWith('“原转存列表”预热已提交。', 'success');
  });
  it('applies one status at a time and keeps the title across both ways of filtering', async () => {
    mocks.request.mockResolvedValue(rows());
    render(<TransfersPage />);
    await screen.findByText('原转存列表', { selector: '#transfers strong' });
    const other = screen.getByLabelText('其他任务状态') as HTMLSelectElement;
    const saved = screen.getByRole('button', { name: '已保存' });
    fireEvent.input(screen.getByLabelText('片名'), { target: { value: '  远山  ' } });
    for (const status of ['pending', 'searching', 'found', 'cleaned']) {
      fireEvent.change(other, { target: { value: status } });
      await settle();
      expect(mocks.request.mock.calls.at(-1)?.[0]).toBe(
        '/api/admin/transfers?' + new URLSearchParams({ status, q: '远山', page: '1', size: '30' }),
      );
      expect(document.querySelector('#transferStatusFilters [aria-pressed=true]')).toBeNull();
    }
    fireEvent.click(saved);
    await settle();
    expect(other.value).toBe('');
    expect(saved.getAttribute('aria-pressed')).toBe('true');
    expect(mocks.request.mock.calls.at(-1)?.[0]).toContain('status=done&q=' + encodeURIComponent('远山'));
    expect(mocks.request).toHaveBeenCalledTimes(6);
  });

  it('keeps the latest identical filter request loading and scrolls after its success', async () => {
    const pending: Array<{ resolve: (value: unknown) => void; reject: (error: Error) => void }> = [];
    mocks.request.mockResolvedValueOnce(rows()).mockImplementation(() => new Promise((resolve, reject) => {
      pending.push({ resolve, reject });
    }));
    render(<TransfersPage />);
    await screen.findByText('原转存列表', { selector: '#transfers strong' });
    fireEvent.click(screen.getByText('失败', { selector: 'button' })); await settle();
    fireEvent.click(screen.getByText('失败', { selector: 'button' })); await settle();
    expect(pending).toHaveLength(2);
    await act(async () => pending[0]!.reject(Error('被后续同条件请求取消')));
    expect((screen.getByText('筛选任务') as HTMLButtonElement).disabled).toBe(true);
    expect(mocks.scroll).not.toHaveBeenCalled();
    await act(async () => pending[1]!.resolve(rows('最新筛选结果')));
    await screen.findByText('最新筛选结果', { selector: '#transfers strong' });
    expect(mocks.scroll).toHaveBeenCalledTimes(1);
    expect((screen.getByText('筛选任务') as HTMLButtonElement).disabled).toBe(false);
  });
  it('does not reuse failed filter scrolling when a normal refresh succeeds', async () => {
    mocks.request.mockResolvedValueOnce(rows()).mockRejectedValueOnce(Error('筛选请求失败')).mockResolvedValue(rows('刷新后的列表'));
    render(<TransfersPage />);
    await screen.findByText('原转存列表', { selector: '#transfers strong' });
    fireEvent.click(screen.getByText('失败', { selector: 'button' })); await settle();
    expect(mocks.scroll).not.toHaveBeenCalled();
    fireEvent.click(screen.getByText('刷新任务'));
    await screen.findByText('刷新后的列表', { selector: '#transfers strong' });
    expect(mocks.scroll).not.toHaveBeenCalled();
  });
});

describe('memory revisions', () => {
  it('does not rebase an open editor when a later search returns a new list revision', async () => {
    let revision = 'revision-A';
    const item = { raw_name: 'legacy.collection', clean_title: '合集', media_type: 'collection', year: null, season: null, episode: null, tags: [], is_ad: false };
    mocks.request.mockImplementation(async (_path: string, options?: RequestInit) => {
      if (options?.method === 'PUT') throw Error('版本冲突');
      return { revision, items: [item], total: 1 };
    });
    const view = render(<MemoryDisclosure />);
    fireEvent.click(view.container.querySelector('#memoryDisclosureTrigger')!);
    await screen.findByText('legacy.collection → 合集');
    fireEvent.click(screen.getByText('legacy.collection → 合集')); fireEvent.input(view.container.querySelector('#memory-clean_title') as HTMLInputElement, { target: { value: '未保存标题' } });
    fireEvent.click(view.container.querySelector('#memoryDisclosureClose')!);
    fireEvent.click(view.container.querySelector('#memoryDisclosureTrigger')!);
    expect((view.container.querySelector('#memory-clean_title') as HTMLInputElement).value).toBe('未保存标题');
    expect(mocks.request.mock.calls.filter(([, options]) => options?.method === 'PUT')).toHaveLength(0);
    revision = 'revision-B'; fireEvent.submit(view.container.querySelector('#memorySearch') as HTMLFormElement); await waitFor(() => expect(mocks.request.mock.calls.length).toBeGreaterThanOrEqual(2)); await settle();
    fireEvent.submit(view.container.querySelector('#memoryForm') as HTMLFormElement); await screen.findByText(/版本冲突/);
    const put = mocks.request.mock.calls.find(([, options]) => options?.method === 'PUT');
    expect(JSON.parse(put?.[1]?.body as string)).toMatchObject({ revision: 'revision-A', item: { clean_title: '未保存标题', media_type: 'collection' } });
    expect((view.container.querySelector('#memory-clean_title') as HTMLInputElement).value).toBe('未保存标题');
  });
});

describe('authoritative memory refresh', () => {
  it('strips response-only fields and keeps the saved editor revision when the refreshed list advances', async () => {
    let listReads = 0;
    let writes = 0;
    const item = { raw_name: 'manual.mkv', clean_title: '手动记忆', media_type: 'movie', year: 2026,
      season: null, episode: null, tags: [], is_ad: false, manual_override: true };
    mocks.request.mockImplementation(async (_path: string, options?: RequestInit) => {
      if (options?.method === 'PUT') {
        if (++writes > 1) throw Error('版本冲突');
        return { revision: 'saved-B' };
      }
      return { revision: ++listReads === 1 ? 'list-A' : 'newer-list-C', items: [item], total: 1 };
    });
    const view = render(<MemoryDisclosure />);
    fireEvent.click(view.container.querySelector('#memoryDisclosureTrigger')!);
    await screen.findByText('manual.mkv → 手动记忆 · 手动覆盖');
    fireEvent.click(screen.getByText('manual.mkv → 手动记忆 · 手动覆盖'));
    fireEvent.input(view.container.querySelector('#memory-clean_title') as HTMLInputElement, { target: { value: '已保存标题' } });
    fireEvent.submit(view.container.querySelector('#memoryForm') as HTMLFormElement);
    await screen.findByText('识别记忆已保存，没有触发任务。');
    const first = mocks.request.mock.calls.find(([, options]) => options?.method === 'PUT');
    const firstBody = JSON.parse(first?.[1]?.body as string) as { revision: string; item: Record<string, unknown> };
    expect(Object.keys(firstBody.item).sort()).toEqual(['clean_title', 'episode', 'is_ad', 'media_type', 'raw_name', 'season', 'tags', 'year']);
    fireEvent.input(view.container.querySelector('#memory-clean_title') as HTMLInputElement, { target: { value: '再次编辑' } });
    fireEvent.submit(view.container.querySelector('#memoryForm') as HTMLFormElement);
    await screen.findByText(/版本冲突/);
    const puts = mocks.request.mock.calls.filter(([, options]) => options?.method === 'PUT');
    expect(JSON.parse(puts[1][1].body as string).revision).toBe('saved-B');
  });
});

describe('task polling and schedule safety', () => {
  it('renders safe Chinese task errors, failure counts and partial results without raw diagnostics', async () => {
    const diagnostic = 'https://upstream.invalid/private?token=synthetic-only Bearer synthetic-only';
    mocks.request.mockImplementation(async (path: string) => path.includes('/events?') ? {
      events: [
        { cursor: 0, stage: 'airing_item_failure', error_code: 'upstream_unavailable', message: diagnostic, count: 2, total: 5 },
        { cursor: 1, stage: 'result', message: '本轮处理结束', count: 3, total: 5 },
      ], next_cursor: 2,
    } : {
      run: { id: 'synthetic-partial', status: 'partial', task: 'airing_chase', operation_title: '剧集追更', error: 'airing_execution_failed' },
      result: { completed: 3, failed: 2, error: diagnostic }, cancellable: false,
    });
    const view = render(<RunDetailCard runId="synthetic-partial" />);
    await screen.findByText('上游服务暂时不可用');
    expect(screen.getByText('追更条目未完成')).toBeTruthy();
    expect(screen.getByText('失败 2 / 5 项')).toBeTruthy();
    expect(screen.getByText('已处理 3 / 5')).toBeTruthy();
    expect(screen.getByText('追更任务未完成，请核对任务配置与日历状态')).toBeTruthy();
    expect(view.container.querySelector('.run-report')?.textContent).toContain('已完成3');
    expect(view.container.querySelector('.run-report')?.textContent).toContain('失败2');
    expect(view.container.textContent).not.toMatch(/upstream\.invalid|synthetic-only|Bearer/);
    expect(screen.queryByText('请求安全取消')).toBeNull();
    expect(mocks.request.mock.calls).toHaveLength(2);
  });
  function taskFixture(status = 'complete') {
mocks.request.mockImplementation(async (path: string) => path === '/api/admin/automation' ? settings() : path.endsWith('/jobs') ? { jobs: [{ id: 'digest', label: '每日简报' }, { id: 'auto_sync', label: '旧同步' }] } : path.endsWith('/runs') ? { runs: [{
      id: 'r1', status, operation_title: '作品巡检', scope_summary: '合成电影（2026）' }] } : { run_id: 'r2' });
  }
  it('reveals invalid AI fields inside a closed disclosure and keeps the unsaved draft', async () => {
    taskFixture(); const view = render(<AutomationPage />); await screen.findByText('每日简报');
    const disclosure = view.container.querySelector<HTMLDialogElement>('#automationAiDisclosureDialog')!;
    fireEvent.click(view.container.querySelector('#automationAiDisclosureTrigger')!);
    fireEvent.click(view.container.querySelector('#automationAiEnabled')!);
    fireEvent.click(view.container.querySelector('#automationAiDisclosureClose')!);
    fireEvent.submit(view.container.querySelector('#automationForm')!);
    await waitFor(() => expect(disclosure.open).toBe(true));
    expect((view.container.querySelector('#automationAiEnabled') as HTMLInputElement).checked).toBe(true);
    expect(mocks.request.mock.calls.some(([, options]) => options?.method === 'PUT')).toBe(false);
  });
  it('loads runs once initially and makes no idle request on visibility return', async () => {
    taskFixture(); render(<AutomationPage />); await screen.findByText('作品巡检'); await settle();
    expect(mocks.request.mock.calls.filter(([path]) => path === '/api/admin/automation/runs')).toHaveLength(1);
    Object.defineProperty(document, 'hidden', { configurable: true, value: true }); fireEvent(document, new Event('visibilitychange'));
    Object.defineProperty(document, 'hidden', { configurable: true, value: false }); fireEvent(document, new Event('visibilitychange')); await settle();
    expect(mocks.request.mock.calls.filter(([path]) => path === '/api/admin/automation/runs')).toHaveLength(1);
    expect(screen.getByText('合成电影（2026）')).toBeTruthy();
  });
  it('switches to task plans directly and preserves the selected view without another runs read', async () => {
    taskFixture();
    const view = render(<AutomationPage />);
    await screen.findByText('作品巡检');
    const records = view.container.querySelector<HTMLButtonElement>('#automationRunsTab')!;
    const settings = view.container.querySelector<HTMLButtonElement>('#automationSettingsTab')!;
    expect(records.getAttribute('aria-selected')).toBe('true');
    expect(view.container.querySelector('#automationReload')).toBeNull();
    expect(view.container.querySelector('#automationMessage')?.textContent).toBe('');
    fireEvent.click(settings);
    expect(settings.getAttribute('aria-selected')).toBe('true');
    expect(view.container.querySelector('#automationReload')).toBeTruthy();
    expect(view.container.querySelector('#automationMessage')?.textContent).toContain('已读取配置');
    expect(view.container.querySelector('#automationSettingsPanel')?.hasAttribute('hidden')).toBe(false);
    expect(view.container.querySelector('#automationRunsPanel')?.hasAttribute('hidden')).toBe(true);
    expect(view.container.querySelectorAll('#automationJobs article[data-job]')).toHaveLength(2);
    expect(mocks.request.mock.calls.filter(([path]) => path === '/api/admin/automation/runs')).toHaveLength(1);
    fireEvent.click(view.container.querySelector('#automationReload')!);
    await waitFor(() => expect(mocks.request.mock.calls.filter(([path]) => path === '/api/admin/automation')).toHaveLength(2));
    expect(settings.getAttribute('aria-selected')).toBe('true');
    fireEvent.keyDown(settings, { key: 'Home' });
    expect(records.getAttribute('aria-selected')).toBe('true');
    expect(view.container.querySelector('#automationRunsPanel')?.hasAttribute('hidden')).toBe(false);
    expect(mocks.request.mock.calls.filter(([path]) => path === '/api/admin/automation/runs')).toHaveLength(1);
  });
  it('polls active visible runs every five seconds and clears the timer on unmount', async () => {
    vi.useFakeTimers(); taskFixture('running'); const view = render(<AutomationPage />); await settle();
    await act(async () => { await vi.advanceTimersByTimeAsync(4999); });
    expect(mocks.request.mock.calls.filter(([path]) => path === '/api/admin/automation/runs')).toHaveLength(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(mocks.request.mock.calls.filter(([path]) => path === '/api/admin/automation/runs')).toHaveLength(2);
    view.unmount(); await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
    expect(mocks.request.mock.calls.filter(([path]) => path === '/api/admin/automation/runs')).toHaveLength(2);
  });
  it('clears native cron validation after reloading a valid server schedule', async () => {
    taskFixture();
    const view = render(<AutomationPage />);
    await screen.findByText('每日简报');
    fireEvent.click(view.container.querySelector('#automationSettingsTab')!);
    const cron = view.container.querySelector('[data-job="digest"] [data-field="schedules"]') as HTMLTextAreaElement;
    fireEvent.input(cron, { target: { value: '99 99 * * *' } });
    expect(cron.validationMessage).not.toBe('');
    fireEvent.click(screen.getByText('重新读取设置'));
    await waitFor(() => expect(mocks.request.mock.calls.filter(([path]) => path === '/api/admin/automation')).toHaveLength(2));
    await settle();
    expect(cron.value).toBe('0 8 * * *');
    expect(cron.validationMessage).toBe('');
    expect(cron.getAttribute('aria-invalid')).toBe('false');
  });
  it('keeps auto_sync read-only and sends manual_run without changing schedule enablement', async () => {
    taskFixture(); const view = render(<AutomationPage />); await screen.findByText('每日简报');
    expect(view.container.querySelector('[data-job="auto_sync"] input')).toBeNull();
    const button = Array.from(view.container.querySelectorAll('[data-job="digest"] button')).find(button => button.textContent === '运行一次')!;
    fireEvent.click(button);
    await waitFor(() => expect(mocks.request.mock.calls.some(([path]) => path === '/api/admin/automation/tasks/digest/run')).toBe(true));
    expect(bodyAt('/api/admin/automation/tasks/digest/run')).toEqual({ revision: 7, dry_run: false, manual_run: true });
    expect(settings().tasks.digest.enabled).toBe(false);
    expect(mocks.confirm).toHaveBeenCalledWith(expect.objectContaining({ title: '单次运行“每日简报”？' }));
  });
});

describe('transfer scope confirmations', () => {
  it('requires a frozen inspection and explicit duplicate consent before recovery', async () => {
    const item = { id: 17, title: '合成剧集', cat: '欧美剧集', season: 1, episode: 1, status: 'failed', recovery_available: true };
    mocks.request.mockImplementation(async (path: string, options?: RequestInit) => {
      if (path.endsWith('/recovery')) return options?.method === 'POST' ? { transfer_id: 18, preserved_transfer_id: 17 } : {
        preview_id: 'frozen-recovery', revision: 'a'.repeat(64), expires_at: Date.now() / 1000 + 600,
        action: 'restart', duplicate_risk: true, summary: '旧任务保留，可能产生重复文件。',
      };
      return { items: [item], total: 1, page: 1, size: 30 };
    });
    mocks.confirm.mockResolvedValueOnce(false).mockResolvedValueOnce(true);
    render(<TransfersPage />);
    fireEvent.click(await screen.findByText('核验并恢复')); await settle();
    expect(mocks.request.mock.calls.some(([, options]) => options?.method === 'POST')).toBe(false);
    fireEvent.click(await screen.findByText('核验并恢复'));
    await screen.findByText(/原任务 #17 继续保留/);
    expect(mocks.confirm).toHaveBeenCalledWith(expect.objectContaining({
      tone: 'danger', confirmText: '接受重复文件风险并转存',
      details: expect.arrayContaining([{ label: '原任务 ID', value: '17' }]),
    }));
    const call = mocks.request.mock.calls.find(([, options]) => options?.method === 'POST');
    expect(JSON.parse(call?.[1]?.body as string)).toMatchObject({
      preview_id: 'frozen-recovery', revision: 'a'.repeat(64), accept_duplicate_risk: true,
    });
  });
  it('does not execute a recovery whose preview expired while confirming', async () => {
    mocks.request.mockImplementation(async (path: string) => path.endsWith('/recovery') ? {
      preview_id: 'expired-recovery', revision: 'a'.repeat(64), expires_at: 1,
      action: 'restart', duplicate_risk: true, summary: 'synthetic',
    } : { items: [{ id: 17, title: '合成剧集', status: 'failed', recovery_available: true }], total: 1, page: 1, size: 30 });
    render(<TransfersPage />); fireEvent.click(await screen.findByText('核验并恢复'));
    await screen.findByText('核验已过期，请重新核验。');
    expect(mocks.request.mock.calls.some(([, options]) => options?.method === 'POST')).toBe(false);
  });
  it('shows concrete ID/version/protection context and filters back to page one', async () => {
    mocks.request.mockImplementation(async (_path: string, options?: RequestInit) => options?.method ? {} : { items: [{ id: 42, title: '合成电影', cat: '电影', season: 0, episode: 0, variant: 'hdr', status: 'done', protected: true }], total: 1, page: 1, size: 30 });
    render(<TransfersPage />); await screen.findByText('合成电影', { selector: '#transfers .transfer-identity > strong' }); fireEvent.click(screen.getByText('核查并强制重置'));
    await waitFor(() => expect(mocks.confirm).toHaveBeenCalled());
    expect(mocks.confirm).toHaveBeenCalledWith(expect.objectContaining({ title: '核查并强制重置这条转存？', tone: 'danger', details: expect.arrayContaining([{ label: '任务 ID', value: '42' }, { label: '季集与版本', value: '电影 · S00 E00 · hdr' }]) }));
    await settle(); fireEvent.click(screen.getByText('失败', { selector: 'button' })); await settle();
    expect(mocks.request.mock.calls.some(([path]) => path.includes('status=failed') && path.includes('page=1'))).toBe(true);
  });
});
