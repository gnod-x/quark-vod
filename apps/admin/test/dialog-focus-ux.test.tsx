import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, waitFor } from '@testing-library/preact';
import { BusinessDialog } from '../src/components/BusinessDialog';
import { ConfirmDialog } from '../src/components/ConfirmDialog';
import { Shell } from '../src/components/Shell';
import { cancelFocusReturn, returnFocus } from '../src/core/focus';
import { cancelDialogs, confirmDialog } from '../src/state/dialog';
import { dirtyRegistry } from '../src/state/dirty';
import { clearNotifications } from '../src/state/feedback';
import { startRouter, stopRouter } from '../src/state/router';
import { authenticated, disconnect } from '../src/state/session';
import { adminAttentionCount, cinemaHeroVisible } from '../src/state/workspace';

let frameId = 0;
let frames = new Map<number, FrameRequestCallback>();
beforeEach(() => {
  frames = new Map();
  vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => {
    const id = ++frameId;
    frames.set(id, callback);
    return id;
  });
  vi.stubGlobal('cancelAnimationFrame', (id: number) => frames.delete(id));
  vi.spyOn(window, 'scrollTo').mockImplementation(() => {});
});
afterEach(() => {
  cancelDialogs(); cancelFocusReturn(); stopRouter(); dirtyRegistry.clear();
  clearNotifications(); disconnect(); frames.clear(); vi.unstubAllGlobals();
  vi.useRealTimers();
});
async function paint(count = 1) {
  for (let index = 0; index < count; index++) {
    const callbacks = [...frames.values()];
    frames.clear();
    await act(async () => { for (const callback of callbacks) callback(performance.now()); });
  }
}
async function settle() { await act(async () => {}); }
function element(id: string) { return document.getElementById(id)!; }

describe('dialog focus ownership', () => {
  it('captures the invoker before busy disables it and returns after the caller releases it', async () => {
    render(<><button id="invoker">开始操作</button><ConfirmDialog /></>);
    const invoker = element('invoker') as HTMLButtonElement;
    invoker.focus();
    const pending = confirmDialog({ title: '停止新任务', body: '当前操作继续完成。' });
    invoker.disabled = true;
    await settle();
    expect(document.activeElement?.id).toBe('confirmDialogCancel');
    fireEvent(element('confirmDialog'), new Event('cancel', { cancelable: true }));
    await expect(pending).resolves.toBe(false);
    await settle(); await paint(2);
    expect(document.activeElement).not.toBe(invoker);
    invoker.disabled = false;
    await paint();
    expect(document.activeElement).toBe(invoker);
  });

  it('waits for a slow save without counting frames and cleans up its bounded observer deadline', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    render(<><button id="invoker">保存入口</button><dialog id="source" /></>);
    const invoker = element('invoker') as HTMLButtonElement;
    invoker.disabled = true;
    returnFocus(invoker, { source: element('source') as HTMLDialogElement });
    await paint();
    expect(frames.size).toBe(0);
    await act(async () => { await vi.advanceTimersByTimeAsync(2500); });
    invoker.disabled = false;
    await settle();
    expect(document.activeElement).toBe(invoker);
    expect(vi.getTimerCount()).toBe(0);
  });

  it.each(['focus', 'pointer', 'keyboard', 'window-blur'])('does not take focus back after a later %s action', async action => {
    render(<><button id="invoker">开始</button><button id="elsewhere">另一个操作</button><ConfirmDialog /></>);
    const invoker = element('invoker') as HTMLButtonElement;
    invoker.focus();
    const pending = confirmDialog({ title: '确认', body: '可以取消。' });
    invoker.disabled = true;
    await settle();
    fireEvent.click(element('confirmDialogCancel'));
    await pending; await settle(); await paint();
    const elsewhere = element('elsewhere');
    if (action === 'focus') elsewhere.focus();
    else if (action === 'pointer') fireEvent(elsewhere, new Event('pointerdown', { bubbles: true }));
    else if (action === 'keyboard') fireEvent.keyDown(document, { key: 'Tab' });
    else window.dispatchEvent(new Event('blur'));
    invoker.disabled = false;
    await paint(2);
    expect(document.activeElement).not.toBe(invoker);
  });

  it('returns a nested confirmation to the still-open parent dialog', async () => {
    render(<><BusinessDialog id="parent" titleId="parentTitle" title="驱动详情" closeId="parentClose" onClose={() => {}}>
      <button id="nestedInvoker">停止接单</button>
    </BusinessDialog><ConfirmDialog /></>);
    const invoker = element('nestedInvoker') as HTMLButtonElement;
    invoker.focus();
    const pending = confirmDialog({ title: '停止接收新任务？', body: '在途操作继续。' });
    invoker.disabled = true;
    await settle();
    fireEvent.click(element('confirmDialogCancel'));
    await pending; await settle();
    invoker.disabled = false;
    await paint();
    expect((element('parent') as HTMLDialogElement).open).toBe(true);
    expect(document.activeElement).toBe(invoker);
  });

  it('leaves a newer modal in control while a return is pending', async () => {
    const { container } = render(<><button id="invoker">开始</button><dialog id="closed" /><dialog id="newer"><button>新窗口</button></dialog></>);
    const invoker = element('invoker') as HTMLButtonElement;
    invoker.disabled = true;
    returnFocus(invoker, { source: element('closed') as HTMLDialogElement });
    element('newer').setAttribute('open', '');
    invoker.disabled = false;
    await paint(2);
    expect(document.activeElement).not.toBe(invoker);
    container.querySelector('#newer')?.remove();
    await paint();
    expect(document.activeElement).not.toBe(invoker);
  });

  it('keeps queued confirmations modal and restores the external invoker only after the last one', async () => {
    render(<><button id="invoker">批次操作</button><ConfirmDialog /></>);
    const invoker = element('invoker');
    invoker.focus();
    const first = confirmDialog({ title: '第一项', body: '先核对第一项。' });
    await settle();
    const second = confirmDialog({ title: '第二项', body: '再核对第二项。' });
    fireEvent.click(element('confirmDialogAccept'));
    await first; await settle(); await paint();
    expect(element('confirmDialogTitle').textContent).toBe('第二项');
    expect(document.activeElement?.id).toBe('confirmDialogCancel');
    fireEvent.click(element('confirmDialogCancel'));
    await second; await settle(); await paint();
    expect(document.activeElement).toBe(invoker);
  });

  it('cancels a pending return when the confirmation component unmounts', async () => {
    const invoker = document.createElement('button');
    document.body.append(invoker); invoker.focus();
    const view = render(<ConfirmDialog />);
    const pending = confirmDialog({ title: '确认', body: '等待释放控件。' });
    invoker.disabled = true;
    await settle();
    fireEvent.click(element('confirmDialogCancel'));
    await pending; await settle(); await paint();
    view.unmount();
    invoker.disabled = false;
    await paint(2);
    expect(document.activeElement).not.toBe(invoker);
    invoker.remove();
  });

  it('uses the business dialog fallback when its original entry has been removed', async () => {
    const original = document.createElement('button');
    const fallback = document.createElement('button');
    document.body.append(original, fallback);
    const { rerender } = render(<BusinessDialog id="business" titleId="businessTitle" title="详情" closeId="businessClose" onClose={() => {}}
      returnFocus={original} fallbackFocus={() => fallback}><p>记录详情</p></BusinessDialog>);
    original.remove();
    rerender(<BusinessDialog id="business" titleId="businessTitle"
      title="详情" closeId="businessClose" open={false} onClose={() => {}}
      fallbackFocus={() => fallback}><p>记录详情</p></BusinessDialog>);
    await settle(); await paint();
    expect(document.activeElement).toBe(fallback);
    fallback.remove();
  });

  it('cancels a business dialog return if its mounted editor is removed while the entry stays disabled', async () => {
    const origin = document.createElement('button');
    document.body.append(origin); origin.focus();
    const view = render(<BusinessDialog id="business" titleId="businessTitle" title="配置" closeId="businessClose"
      onClose={() => {}} returnFocus={origin}><p>保存中</p></BusinessDialog>);
    origin.disabled = true;
    view.rerender(<BusinessDialog id="business" titleId="businessTitle" title="配置" closeId="businessClose"
      open={false} onClose={() => {}} returnFocus={origin}><p>保存中</p></BusinessDialog>);
    await settle(); await paint();
    view.unmount();
    origin.disabled = false;
    await paint(2);
    expect(document.activeElement).not.toBe(origin);
    origin.remove();
  });

  it('returns an unmounted business window to an available entry without leaving a deferred task', async () => {
    const origin = document.createElement('button');
    document.body.append(origin); origin.focus();
    const view = render(<BusinessDialog id="business" titleId="businessTitle" title="详情" closeId="businessClose"
      onClose={() => {}} returnFocus={origin}><p>详情</p></BusinessDialog>);
    view.unmount();
    expect(document.activeElement).toBe(origin);
    expect(frames.size).toBe(0);
    origin.remove();
  });

  it('uses an available recent-result fallback when a conditional window unmounts while its entry is busy', async () => {
    const origin = document.createElement('button');
    const fallback = document.createElement('button');
    document.body.append(origin, fallback); origin.focus();
    const view = render(<BusinessDialog id="business" titleId="businessTitle" title="检查" closeId="businessClose"
      onClose={() => {}} returnFocus={origin} fallbackFocus={() => fallback}><p>检查继续进行</p></BusinessDialog>);
    origin.disabled = true;
    view.unmount();
    expect(document.activeElement).toBe(fallback);
    origin.disabled = false;
    await settle(); await paint(2);
    expect(document.activeElement).toBe(fallback);
    origin.remove(); fallback.remove();
  });

  it('returns a mounted busy editor to its explicit usable fallback and stays there after save completes', async () => {
    const origin = document.createElement('button');
    const fallback = document.createElement('div');
    fallback.tabIndex = -1;
    document.body.append(origin, fallback); origin.focus();
    const view = render(<BusinessDialog id="business" titleId="businessTitle" title="搜索源" closeId="businessClose"
      onClose={() => {}} returnFocus={origin} fallbackFocus={() => fallback}><p>保存中</p></BusinessDialog>);
    origin.disabled = true;
    view.rerender(<BusinessDialog id="business" titleId="businessTitle" title="搜索源" closeId="businessClose"
      open={false} onClose={() => {}} returnFocus={origin} fallbackFocus={() => fallback}><p>保存中</p></BusinessDialog>);
    await settle(); await paint();
    expect(document.activeElement).toBe(fallback);
    origin.disabled = false;
    await settle(); await paint(2);
    expect(document.activeElement).toBe(fallback);
    origin.remove(); fallback.remove();
  });
});

describe('shell keyboard navigation', () => {
  async function shell() {
    window.history.replaceState(null, '', '#configuration');
    await act(async () => { await startRouter(); authenticated.value = true; });
    return render(<><Shell><input id="draft" defaultValue="未保存草稿" /></Shell><ConfirmDialog /></>);
  }

  it('skips to the current main without changing the route, history or draft', async () => {
    await shell();
    const hash = location.hash;
    const historyLength = history.length;
    (element('draft') as HTMLInputElement).value = '保留这份输入';
    fireEvent.click(document.querySelector('.skip-link')!);
    await settle();
    expect(document.activeElement?.id).toBe('workspaceHeading');
    expect(location.hash).toBe(hash);
    expect(history.length).toBe(historyLength);
    expect((element('draft') as HTMLInputElement).value).toBe('保留这份输入');
  });

  it('uses the displayed hero state and keeps the management tool named independently of its visual text', async () => {
    window.history.replaceState(null, '', '#cinema');
    await act(async () => { await startRouter(); authenticated.value = true; cinemaHeroVisible.value = true; });
    const view = render(<Shell />);
    expect(document.querySelector('.topbar')!.classList.contains('over-hero')).toBe(true);
    expect(document.querySelector('.admin-tool')!.getAttribute('aria-label')).toBe('管理');
    await act(async () => { cinemaHeroVisible.value = false; adminAttentionCount.value = 3; });
    expect(document.querySelector('.topbar')!.classList.contains('over-hero')).toBe(false);
    expect(document.querySelector('.admin-tool')!.getAttribute('aria-label')).toBe('管理，有 3 项待处理');
    view.unmount();
    adminAttentionCount.value = 0;
  });

  it('isolates the desktop launcher, traps both tab directions and returns focus on Escape', async () => {
    vi.spyOn(HTMLElement.prototype, 'getClientRects').mockReturnValue([{ width: 44, height: 44 }] as unknown as DOMRectList);
    await shell();
    fireEvent.click(element('mobileNavToggle'));
    await settle(); await paint(2);
    const panel = element('launcherPanel');
    const buttons = [...panel.querySelectorAll('button')];
    expect(element('mobileNavToggle').getAttribute('aria-controls')).toBe('launcherPanel');
    expect(panel.getAttribute('aria-modal')).toBe('true');
    expect(element('workspaceHeading').inert).toBe(true);
    expect(element('workspaceRail').inert).toBe(true);
    buttons[0].focus();
    fireEvent.keyDown(buttons[0], { key: 'Tab', shiftKey: true });
    expect(document.activeElement).toBe(buttons.at(-1));
    fireEvent.keyDown(buttons.at(-1)!, { key: 'Tab' });
    expect(document.activeElement).toBe(buttons[0]);
    fireEvent.keyDown(buttons[0], { key: 'Escape' });
    await settle();
    expect(document.getElementById('launcherPanel')).toBeNull();
    expect(element('workspaceHeading').inert).not.toBe(true);
    expect(element('workspaceRail').inert).not.toBe(true);
    expect(document.activeElement).toBe(element('mobileNavToggle'));
  });

  it('supports roving group tabs, directional wrap and Home/End with a labelled panel', async () => {
    await shell();
    element('tab-configuration').focus();
    expect(element('tab-configuration').tabIndex).toBe(0);
    expect(element('tab-sources').tabIndex).toBe(-1);
    fireEvent.keyDown(element('tab-configuration'), { key: 'ArrowRight' });
    await waitFor(() => expect(document.activeElement?.id).toBe('tab-sources'));
    expect(element('tab-sources').getAttribute('aria-current')).toBe('page');
    expect(element('panel-sources').getAttribute('role')).toBe('tabpanel');
    fireEvent.keyDown(element('tab-sources'), { key: 'End' });
    await waitFor(() => expect(document.activeElement?.id).toBe('tab-tools'));
    fireEvent.keyDown(element('tab-tools'), { key: 'ArrowRight' });
    await waitFor(() => expect(document.activeElement?.id).toBe('tab-admin'));
    fireEvent.keyDown(element('tab-admin'), { key: 'End' });
    await waitFor(() => expect(document.activeElement?.id).toBe('tab-tools'));
    fireEvent.keyDown(element('tab-tools'), { key: 'Home' });
    await waitFor(() => expect(document.activeElement?.id).toBe('tab-admin'));
  });

  it('retains the selected tab and its focus when the dirty navigation guard is cancelled', async () => {
    await shell(); dirtyRegistry.set('configuration', true);
    const current = element('tab-configuration');
    current.focus();
    fireEvent.keyDown(current, { key: 'ArrowRight' });
    await settle();
    expect(element('confirmDialogTitle').textContent).toBe('尚有未保存的修改');
    expect(current.getAttribute('aria-current')).toBe('page');
    fireEvent.click(element('confirmDialogCancel'));
    await settle(); await paint(2);
    expect(location.hash).toBe('#configuration');
    expect(document.activeElement).toBe(current);
    expect(current.tabIndex).toBe(0);
    expect(element('tab-sources').tabIndex).toBe(-1);
    element('tab-sources').focus();
    fireEvent.click(document.querySelector<HTMLElement>('#tab-sources')!);
    await settle();
    fireEvent.click(element('confirmDialogCancel'));
    await settle(); await paint(2);
    expect(document.activeElement).toBe(current);
    expect(location.hash).toBe('#configuration');
  });
});
