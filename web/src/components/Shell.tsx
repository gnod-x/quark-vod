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
  const rail = useRef<HTMLElement>(null);
  const toggle = useRef<HTMLButtonElement>(null);
  const content = useRef<HTMLElement>(null);
  const current = route.value.tab;
  const drawer = drawerRoute === current;
  const setDrawer = (open: boolean) => setDrawerRoute(open ? route.value.tab : null);
  const activeGroup = groupFor(current);
  const activeGroupEntry = groups.find(([id]) => id === activeGroup);
  const activeGroupTitle = activeGroupEntry?.[1] ?? '影视';
  const info = pageInfo[current] ?? pageInfo.cinema;
  const dirty = dirtyTabs.value;
  useEffect(() => { document.documentElement.dataset.theme = theme.value; }, [theme.value]);
  useLayoutEffect(() => {
    const media = matchMedia('(max-width: 900px)');
    const resize = () => { if (!media.matches) setDrawer(false); if (rail.current) rail.current.inert = media.matches && !drawer; };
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
    element.querySelector<HTMLButtonElement>('[aria-current="page"]')?.focus({ preventScroll: true });
    const keydown = (event: KeyboardEvent) => {
      if (document.querySelector('dialog[open]')) return;
      if (event.key === 'Escape') { event.preventDefault(); setDrawer(false); }
      if (event.key !== 'Tab') return;
      const controls = [...element.querySelectorAll<HTMLButtonElement>('button:not([disabled])')];
      const first = controls[0]; const last = controls.at(-1);
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
    };
    document.addEventListener('keydown', keydown);
    return () => {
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
    }
  };
  const logout = () => {
    disconnect(); cancelDialogs(); dirtyRegistry.clear(); setDrawer(false); clearNotifications();
    notify('已退出管理，当前页面令牌已清除。');
  };
  return <>
    <a className="skip-link" href="#workspaceHeading">跳转到主要内容</a>
    <header className="topbar">
      <div className="brand-area">
        {authenticated.value && <button id="mobileNavToggle" ref={toggle} className="mobile-nav-toggle icon-button"
          type="button" aria-label={drawer ? '收起工作台导航' : '展开工作台导航'}
          aria-controls="workspaceRail" aria-expanded={drawer} onClick={() => setDrawer(!drawer)}><Icon name="menu" /></button>}
        <a className="brand" href="#cinema" onClick={(event) => { event.preventDefault(); void move('cinema'); }}>
          <span className="brand-mark"><Icon name="cinema" /></span>
          <span>Quark <strong>VOD</strong><small>影视工作台</small></span>
        </a>
        {authenticated.value && <>
          <span className="topbar-divider" aria-hidden="true" />
          <span className="topbar-breadcrumb" aria-label="当前位置">
            <span>{activeGroupTitle}</span>
            <span aria-hidden="true">/</span>
            <strong>{info[0]}</strong>
          </span>
        </>}
      </div>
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
        <div className="rail-heading"><span>工作空间</span><button id="mobileNavClose" type="button"
          className="icon-button" aria-label="关闭导航" onClick={() => setDrawer(false)}><Icon name="close" /></button></div>
        <nav id="workbenchNav">{groups.map(([id, title, tabs]) => {
          const changed = tabs.some((tab) => dirty.includes(tab));
          return <div key={id} className="rail-group"><button data-group={id} data-dirty={String(changed)} type="button"
            className={changed ? 'is-dirty' : undefined} aria-current={activeGroup === id ? 'page' : undefined}
            aria-label={title + (changed ? '，有未保存的更改' : '')} onClick={() => void move(tabs[0])}>
            <Icon name={id} /><span className="rail-group-label">{title}<small>{({
              cinema: '找片 · 选集 · 播放', enhance: '元数据与字幕', tasks: '转存进度与计划',
              storage: '容量与观看保护', settings: '服务接入与诊断',
            } as Record<string, string>)[id]}</small></span>{changed && <span className="dirty-dot" aria-hidden="true" />}
          </button>
          {activeGroup === id && <div className="rail-pages">{tabs.map(tab => <button key={tab} type="button"
            className="rail-page" aria-current={current === tab ? 'page' : undefined} onClick={() => void move(tab)}>
            {pageInfo[tab]?.[0]}{dirty.includes(tab) && <span className="dirty-dot" aria-hidden="true" />}
          </button>)}</div>}
          </div>;
        })}</nav>
      </aside>
      <main id="workspaceHeading" className="workspace-content" ref={content} tabIndex={-1} aria-label={info[0]}>
        <nav className="tabs" role="tablist" aria-label="当前分组页面">{activeGroupEntry?.[2].map((tab) =>
          <button id={'tab-' + tab} key={tab} type="button" data-tab={tab} role="tab"
            aria-selected={current === tab} aria-controls={'panel-' + tab}
            aria-current={current === tab ? 'page' : undefined} data-dirty={String(dirty.includes(tab))}
            className={dirty.includes(tab) ? 'is-dirty' : undefined} onClick={() => void move(tab)}>
            {pageInfo[tab]?.[0]}{dirty.includes(tab) && <span className="dirty-dot" aria-hidden="true" />}
          </button>)}</nav>
        {backgroundJob.value && <div className="background-job"><span>{backgroundJob.value.title} · {state(backgroundJob.value.status ?? 'running')}</span>
          <button type="button" className="button-secondary" onClick={() => void navigate('#cinema')}>查看任务</button></div>}
        <section id={'panel-' + current} className="panel" aria-labelledby={'tab-' + current}>{children}</section>
      </main>
    </div>}
  </>;
}
