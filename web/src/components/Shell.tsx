import type { ComponentChildren } from 'preact';
import { useEffect, useLayoutEffect, useRef, useState } from 'preact/hooks';
import { groups, groupFor, pageInfo, state } from '../core/model';
import { route, navigate } from '../state/router';
import { authenticated, disconnect, health, theme, toggleTheme, backgroundJob } from '../state/session';
import { dirtyRegistry, dirtyTabs } from '../state/dirty';
import { cancelDialogs } from '../state/dialog';
import { clearNotifications, notify } from '../state/feedback';
import { ConnectScreen } from './ConnectScreen';
import { Icon } from './Icons';

export function Shell({ children }: { children?: ComponentChildren }) {
  const [drawerRoute, setDrawerRoute] = useState<string | null>(null);
  const [narrow, setNarrow] = useState(() => matchMedia('(max-width: 960px)').matches);
  const rail = useRef<HTMLElement>(null);
  const toggle = useRef<HTMLButtonElement>(null);
  const content = useRef<HTMLElement>(null);
  const tabSelection = useRef(0);
  const current = route.value.tab;
  const previousTab = useRef(current);
  const drawer = drawerRoute === current;
  const setDrawer = (open: boolean) => setDrawerRoute(open ? route.value.tab : null);
  const activeGroup = groupFor(current);
  const activeGroupEntry = groups.find(([id]) => id === activeGroup);
  const info = pageInfo[current] ?? pageInfo.cinema;
  const dirty = dirtyTabs.value;
  useEffect(() => { document.documentElement.dataset.theme = theme.value; }, [theme.value]);
  useLayoutEffect(() => {
    const previous = previousTab.current;
    previousTab.current = current;
    if (previous !== current && groupFor(previous) === 'storage' && activeGroup === 'storage') {
      window.scrollTo({ top: 0, behavior: 'instant' });
    }
  }, [activeGroup, current]);
  useLayoutEffect(() => {
    const media = matchMedia('(max-width: 960px)');
    const resize = () => {
      setNarrow(media.matches);
      if (!media.matches) setDrawer(false);
      if (rail.current) rail.current.inert = media.matches && !drawer;
    };
    resize(); media.addEventListener('change', resize);
    return () => media.removeEventListener('change', resize);
  }, [drawer, authenticated.value]);
  useLayoutEffect(() => {
    if (!drawer || !rail.current) return;
    const element = rail.current;
    element.inert = false;
    const backgrounds = [...document.querySelectorAll<HTMLElement>('.topbar, .foot, .skip-link, .toast-region')];
    const inertState = new Map(backgrounds.map((node) => [node, node.inert]));
    for (const node of backgrounds) node.inert = true;
    content.current?.setAttribute('inert', '');
    document.body.classList.add('navigation-open');
    const controls = () => [...element.querySelectorAll<HTMLElement>('button:not([disabled]), a[href]')]
      .filter(node => node.getClientRects().length > 0);
    // Visibility can settle after multiple frames, including reduced-motion transitions.
    let focusFrame = 0;
    const focusWhenVisible = () => {
      if (!element.isConnected || element.inert || document.querySelector('dialog[open]')) return;
      if (element.contains(document.activeElement)) return;
      if (getComputedStyle(element).visibility === 'visible') {
        const selected = element.querySelector<HTMLElement>('[aria-current="page"]');
        (selected || controls()[0])?.focus({ preventScroll: true });
        if (element.contains(document.activeElement)) return;
      }
      focusFrame = requestAnimationFrame(focusWhenVisible);
    };
    focusFrame = requestAnimationFrame(focusWhenVisible);
    const keydown = (event: KeyboardEvent) => {
      if (document.querySelector('dialog[open]')) return;
      if (event.key === 'Escape') { event.preventDefault(); setDrawer(false); return; }
      if (event.key !== 'Tab') return;
      const available = controls();
      const first = available[0]; const last = available.at(-1);
      if (!element.contains(document.activeElement)) {
        event.preventDefault(); (event.shiftKey ? last : first)?.focus({ preventScroll: true }); return;
      }
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
    };
    document.addEventListener('keydown', keydown);
    return () => {
      cancelAnimationFrame(focusFrame);
      document.removeEventListener('keydown', keydown);
      content.current?.removeAttribute('inert');
      for (const [node, previous] of inertState) node.inert = previous;
      document.body.classList.remove('navigation-open');
      toggle.current?.focus({ preventScroll: true });
    };
  }, [drawer]);
  useLayoutEffect(() => {
    setDrawerRoute(openRoute => openRoute === current ? openRoute : null);
  }, [current]);
  useEffect(() => { document.title = info[0] + ' · Quark VOD'; }, [current, info]);
  const move = async (tab: string) => {
    const previous = route.value.tab;
    if (await navigate('#' + tab)) {
      if (tab === previous) setDrawer(false);
      clearNotifications();
      return true;
    }
    return false;
  };
  const moveGroupTab = async (tab: string) => {
    const selection = ++tabSelection.current;
    await move(tab);
    if (selection === tabSelection.current) {
      document.getElementById('tab-' + route.value.tab)?.focus({ preventScroll: true });
    }
  };
  const logout = () => {
    disconnect(); cancelDialogs(); dirtyRegistry.clear(); setDrawer(false); clearNotifications();
    notify('已退出管理，当前页面令牌已清除。');
  };
  const navigation = <nav id="workbenchNav" aria-label="工作台分组">{groups.map(([id, title, tabs]) => {
    const changed = tabs.some((tab) => dirty.includes(tab));
    return <div key={id} className="rail-group">
      <div className="rail-group-heading"><Icon name={id} /><span className="rail-group-label">{title}</span>
        {changed && <span className="dirty-dot" aria-hidden="true" />}</div>
      <div className="rail-pages">{tabs.map((tab, index) => <button key={tab} type="button"
      data-group={index === 0 ? id : undefined} data-dirty={index === 0 ? String(changed) : undefined}
      className="rail-page" data-page={tab} aria-label={index === 0 ? pageInfo[tab]?.[0] + (changed ? '，有未保存的更改' : '') : undefined}
      aria-current={current === tab ? 'page' : undefined} onClick={() => void move(tab)}>
      {pageInfo[tab]?.[0]}{dirty.includes(tab) && <span className="dirty-dot" aria-hidden="true" />}
    </button>)}</div>
    </div>;
  })}</nav>;
  return <>
    <a className="skip-link" href="#workspaceHeading" onClick={event => {
      event.preventDefault();
      const target = content.current || document.getElementById('token');
      target?.focus({ preventScroll: true });
      target?.scrollIntoView({ block: 'start', behavior: 'instant' });
    }}>跳转到主要内容</a>
    <header className={'topbar' + (authenticated.value ? ' has-workbench' : '')}>
      <div className="brand-area">
        {authenticated.value && <button id="mobileNavToggle" ref={toggle} className="mobile-nav-toggle icon-button"
          type="button" aria-label={drawer ? '收起工作台导航' : '展开工作台导航'}
          aria-controls="workspaceRail" aria-expanded={drawer} onClick={() => setDrawer(!drawer)}><Icon name="menu" /></button>}
        {narrow && <a className="brand" href="#cinema" onClick={(event) => { event.preventDefault(); void move('cinema'); }}>
          <span className="brand-mark" aria-hidden="true"><i /><i /><i /></span>
          <span>Quark <strong>VOD</strong></span>
        </a>}
      </div>
      {authenticated.value && <div className="topbar-page"><span>{activeGroupEntry?.[1]}</span><strong>{info[0]}</strong></div>}
      {authenticated.value && backgroundJob.value && <div className="topbar-task" role="status" aria-live="polite">
        <i aria-hidden="true" /><span>{backgroundJob.value.title}</span><b>{state(backgroundJob.value.status ?? 'running')}</b>
        <button type="button" className="button-secondary" onClick={() => void navigate('#cinema')}>查看任务</button>
      </div>}
      <div className="top-actions">
        <span id="health" className={'health ' + (health.value.version ? 'online' : '')}
          aria-label={health.value.status} title={health.value.status}><i aria-hidden="true" /><span>{health.value.status}</span></span>
        <button id="themeToggle" type="button" className="theme-toggle button-secondary" onClick={toggleTheme}
          aria-label={'切换' + (theme.value === 'dark' ? '浅色' : '深色') + '主题'}>
          <Icon name="theme" /><span>{theme.value === 'dark' ? '浅色' : '深色'}</span>
        </button>
        {authenticated.value && <button id="disconnect" type="button" className="button-secondary" onClick={logout}>退出管理</button>}
      </div>
    </header>
    {!authenticated.value ? <ConnectScreen /> : <div id="workspace" className="workspace">
      {drawer && <button id="navigationBackdrop" className="navigation-backdrop" type="button"
        aria-label="关闭工作台导航" onClick={() => setDrawer(false)} />}
      <aside id="workspaceRail" ref={rail} className={'workspace-rail' + (drawer ? ' is-open' : '')}
        aria-label="工作台导航" role={drawer ? 'dialog' : undefined} aria-modal={drawer ? true : undefined}>
        <div className="rail-brand"><a className="brand" href="#cinema" onClick={(event) => { event.preventDefault(); void move('cinema'); }}>
          <span className="brand-mark" aria-hidden="true"><i /><i /><i /></span>
          <span>Quark <strong>VOD</strong><small>影视工作台</small></span>
        </a></div>
        <div className="rail-heading"><span>工作台</span><button id="mobileNavClose" type="button"
          className="icon-button" aria-label="关闭导航" onClick={() => setDrawer(false)}><Icon name="close" /></button></div>
        {navigation}
      </aside>
      <main id="workspaceHeading" className="workspace-content" ref={content} tabIndex={-1} aria-label={info[0]}>
        <nav id={activeGroup === 'storage' ? 'storageGroupTabs' : undefined}
          className={'tabs subtabs' + (activeGroup === 'storage' ? ' storage-subtabs' : '')}
          role="tablist" aria-label="当前分组页面" onKeyDown={event => {
            if (event.altKey || event.ctrlKey || event.metaKey
              || !['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
            event.preventDefault();
            const tabs = activeGroupEntry?.[2] || [];
            const index = tabs.indexOf(route.value.tab);
            const next = event.key === 'Home' ? 0 : event.key === 'End' ? tabs.length - 1
              : (index + (event.key === 'ArrowRight' ? 1 : -1) + tabs.length) % tabs.length;
            if (tabs[next]) void moveGroupTab(tabs[next]);
          }}>{activeGroupEntry?.[2].map((tab) =>
          <button id={'tab-' + tab} key={tab} type="button" data-tab={tab} role="tab"
            aria-selected={current === tab} aria-controls={'panel-' + tab}
            tabIndex={current === tab ? 0 : -1}
            aria-current={current === tab ? 'page' : undefined} data-dirty={String(dirty.includes(tab))}
            className={dirty.includes(tab) ? 'is-dirty' : undefined} onClick={() => void moveGroupTab(tab)}>
            {pageInfo[tab]?.[0]}{dirty.includes(tab) && <span className="dirty-dot" aria-hidden="true" />}
          </button>)}</nav>
        <section id={'panel-' + current} className="panel" role="tabpanel" aria-labelledby={'tab-' + current}>{children}</section>
      </main>
    </div>}
  </>;
}
