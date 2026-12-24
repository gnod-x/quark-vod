import type { ComponentChildren } from 'preact';
import { useEffect, useLayoutEffect, useRef, useState } from 'preact/hooks';
import { groups, groupFor, pageInfo, state } from '../core/model';
import { route, navigate, visitCinema } from '../state/router';
import { cinemaSection, cinemaVisit, type CinemaSection } from '../state/cinemaHistory';
import {
  authenticated,
  backgroundJob,
  disconnect,
  health,
  theme,
  toggleTheme,
  revokeBrowserSession,
} from '../state/session';
import { dirtyRegistry, dirtyTabs } from '../state/dirty';
import { cancelDialogs } from '../state/dialog';
import {
  adminAttentionCount,
  cinemaHeroVisible,
  launcherOpenRequested,
  playbackDock,
} from '../state/workspace';
import { clearNotifications, notify } from '../state/feedback';
import { ConnectScreen } from './ConnectScreen';
import { BrandMark, Icon } from './Icons';

const cinemaSections: Array<[CinemaSection, string]> = [
  ['today', '今日'],
  ['library', '片库'],
  ['discover', '发现'],
  ['following', '追更'],
];

const mobileBottomItems: Array<{ key: string; label: string; icon: string; section?: CinemaSection; tab?: string }> = [
  { key: 'today', label: '首页', icon: 'home', section: 'today' },
  { key: 'library', label: '片库', icon: 'grid', section: 'library' },
  { key: 'following', label: '追更', icon: 'clock', section: 'following' },
  { key: 'admin', label: '管理', icon: 'admin', tab: 'admin' },
];

export function Shell({ children }: { children?: ComponentChildren }) {
  const [drawerRoute, setDrawerRoute] = useState<string | null>(null);
  const [launcherOpen, setLauncherOpen] = useState(false);
  const [compactNavigation, setCompactNavigation] = useState(() => matchMedia('(max-width: 960px)').matches);
  const [scrolled, setScrolled] = useState(false);
  const rail = useRef<HTMLElement>(null);
  const launcher = useRef<HTMLDivElement>(null);
  const toggle = useRef<HTMLButtonElement>(null);
  const content = useRef<HTMLElement>(null);
  const tabSelection = useRef(0);
  const current = route.value.tab;
  const previousTab = useRef(current);
  const isCinema = current === 'cinema';
  const drawer = drawerRoute === current;
  const setDrawer = (open: boolean) => setDrawerRoute(open ? route.value.tab : null);
  const activeGroup = groupFor(current);
  const info = pageInfo[current] ?? pageInfo.cinema;
  const dirty = dirtyTabs.value;
  const attentionCount = adminAttentionCount.value;
  const dock = playbackDock.value;

  useEffect(() => {
    document.documentElement.dataset.theme = theme.value;
  }, [theme.value]);

  useEffect(() => {
    const onScroll = () => setScrolled(window.scrollY > 24);
    onScroll();
    window.addEventListener('scroll', onScroll, { passive: true });
    return () => window.removeEventListener('scroll', onScroll);
  }, []);

  useEffect(() => {
    if (!launcherOpenRequested.value) return;
    if (matchMedia('(max-width: 960px)').matches) setDrawer(true);
    else setLauncherOpen(true);
  }, [launcherOpenRequested.value]);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== '/' || event.ctrlKey || event.metaKey || event.altKey) return;
      const target = event.target as HTMLElement | null;
      if (target && (target.matches('input, textarea, select') || target.isContentEditable)) return;
      if (document.querySelector('dialog[open]')) return;
      event.preventDefault();
      void requestSearch();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [current]);

  useLayoutEffect(() => {
    const previous = previousTab.current;
    previousTab.current = current;
    if (previous !== current) {
      setLauncherOpen(false);
      if (groupFor(previous) === activeGroup && !isCinema) {
        window.scrollTo({ top: 0, behavior: 'instant' });
      }
    }
  }, [activeGroup, current, isCinema]);

  useLayoutEffect(() => {
    const media = matchMedia('(max-width: 960px)');
    const resize = () => {
      setCompactNavigation(media.matches);
      if (!media.matches) setDrawer(false);
      else setLauncherOpen(false);
      if (rail.current) rail.current.inert = (media.matches || isCinema) && !drawer;
    };
    resize();
    media.addEventListener('change', resize);
    return () => media.removeEventListener('change', resize);
  }, [drawer, isCinema, authenticated.value]);

  useLayoutEffect(() => {
    const element = drawer ? rail.current : launcherOpen ? launcher.current : null;
    if (!element) return;
    element.inert = false;
    const backgrounds = [...document.querySelectorAll<HTMLElement>(
      '.topbar, .foot, .skip-link, .toast-region, .activity-dock, .mobile-bottom, #workspaceHeading, #workspaceRail',
    )].filter(node => node !== element && !node.contains(element));
    const inertState = new Map(backgrounds.map((node) => [node, node.inert]));
    for (const node of backgrounds) node.inert = true;
    document.body.classList.add('navigation-open');
    const controls = () => [...element.querySelectorAll<HTMLElement>(
      'button:not([disabled]), a[href]',
    )].filter((node) => node.tabIndex >= 0 && node.getClientRects().length > 0);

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
      if (event.key === 'Escape') {
        event.preventDefault();
        setDrawer(false);
        setLauncherOpen(false);
        return;
      }
      if (event.key !== 'Tab') return;
      const available = controls();
      const first = available[0];
      const last = available.at(-1);
      if (!element.contains(document.activeElement)) {
        event.preventDefault();
        (event.shiftKey ? last : first)?.focus({ preventScroll: true });
        return;
      }
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last?.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first?.focus();
      }
    };
    document.addEventListener('keydown', keydown);
    return () => {
      cancelAnimationFrame(focusFrame);
      document.removeEventListener('keydown', keydown);
      for (const [node, previous] of inertState) node.inert = previous;
      if (element !== rail.current && rail.current) {
        rail.current.inert = matchMedia('(max-width: 960px)').matches || route.value.tab === 'cinema';
      }
      document.body.classList.remove('navigation-open');
      if (!document.querySelector('dialog[open]')) toggle.current?.focus({ preventScroll: true });
    };
  }, [drawer, launcherOpen]);

  useLayoutEffect(() => {
    setDrawerRoute((openRoute) => openRoute === current ? openRoute : null);
  }, [current]);

  useEffect(() => {
    document.title = info[0] + ' · Quark VOD';
  }, [current, info]);

  const move = async (tab: string) => {
    const previous = route.value.tab;
    if (await navigate('#' + tab)) {
      if (tab === previous) setDrawer(false);
      setLauncherOpen(false);
      clearNotifications();
      return true;
    }
    return false;
  };

  const moveWithFocus = async (tab: string) => {
    const selection = ++tabSelection.current;
    await move(tab);
    if (selection === tabSelection.current) {
      document.querySelector<HTMLElement>(`#workbenchNav [data-page="${route.value.tab}"]`)
        ?.focus({ preventScroll: true });
    }
  };

  const selectCinemaSection = async (section: CinemaSection) => {
    const visit = cinemaVisit.peek();
    if (!isCinema || visit.section !== section || visit.item || visit.search) {
      if (!await visitCinema({ section })) return;
    }
    setDrawer(false);
    setLauncherOpen(false);
  };

  const openCinema = () => selectCinemaSection('today');

  const requestSearch = async () => {
    const { section, item, search } = cinemaVisit.peek();
    if (isCinema && search) return;
    if (!await visitCinema({ section, item: isCinema ? item : undefined, search: true })) return;
    setDrawer(false);
    setLauncherOpen(false);
  };

  const handleLauncherToggle = () => {
    if (matchMedia('(max-width: 960px)').matches) {
      setDrawer(!drawer);
      setLauncherOpen(false);
    } else {
      setLauncherOpen(!launcherOpen);
    }
  };

  const logout = async () => {
    await revokeBrowserSession();
    disconnect();
    cancelDialogs();
    dirtyRegistry.clear();
    setDrawer(false);
    setLauncherOpen(false);
    clearNotifications();
    notify('已退出管理，当前页面令牌已清除。');
  };

  const allRailTabs = groups.flatMap(([, , tabs]) => tabs);

  const navigation = <nav id="workbenchNav" aria-label="工作台分组"
    onKeyDown={(event) => {
      if (event.altKey || event.ctrlKey || event.metaKey
        || !['ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
      event.preventDefault();
      const index = Math.max(0, allRailTabs.indexOf(current));
      const next = event.key === 'Home' ? 0
        : event.key === 'End' ? allRailTabs.length - 1
          : (index + (event.key === 'ArrowDown' || event.key === 'ArrowRight' ? 1 : -1) + allRailTabs.length)
            % allRailTabs.length;
      if (allRailTabs[next]) void moveWithFocus(allRailTabs[next]);
    }}>
    {groups.map(([id, title, tabs]) => {
      const changed = tabs.some((tab) => dirty.includes(tab));
      return <div key={id} className="rail-group">
        <div className="rail-group-heading">
          <span className="rail-group-label">{title}</span>
          {changed && <span className="dirty-dot" aria-hidden="true" />}
        </div>
        <div className="rail-pages">
          {tabs.map((tab, index) => <button
            key={tab}
            type="button"
            id={'tab-' + tab}
            data-group={index === 0 ? id : undefined}
            data-dirty={index === 0 ? String(changed) : undefined}
            className={'rail-page' + (dirty.includes(tab) ? ' is-dirty' : '')}
            data-page={tab}
            tabIndex={current === tab ? 0 : -1}
            aria-label={index === 0
              ? pageInfo[tab]?.[0] + (changed ? '，有未保存的更改' : '')
              : undefined}
            aria-current={current === tab ? 'page' : undefined}
            onClick={() => void moveWithFocus(tab)}
          >
            <Icon name={tab === 'admin' ? 'admin' : tab} />
            <span className="rail-page-title">{pageInfo[tab]?.[0]}</span>
            {tab === 'transfers' && attentionCount > 0 && <span className="rail-badge">{attentionCount}</span>}
            {dirty.includes(tab) && <span className="dirty-dot" aria-hidden="true" />}
          </button>)}
        </div>
      </div>;
    })}
  </nav>;

  const heroMode = authenticated.value && isCinema && cinemaHeroVisible.value;

  return <>
    <a className="skip-link" href="#workspaceHeading" onClick={(event) => {
      event.preventDefault();
      const target = content.current || document.getElementById('token');
      target?.focus({ preventScroll: true });
      target?.scrollIntoView({ block: 'start', behavior: 'instant' });
    }}>跳转到主要内容</a>

    <header className={'topbar mast'
      + (authenticated.value ? ' has-workbench' : '')
      + (isCinema ? ' is-cinema' : ' is-admin')
      + (heroMode ? ' over-hero' : '')
      + (scrolled ? ' is-scrolled' : '')}>
      <div className="mast-start brand-area">
        <a className="brand" href="#cinema" data-page="cinema" onClick={(event) => {
          event.preventDefault();
          void openCinema();
        }}>
          <BrandMark />
          <span>夸克点播</span>
        </a>
        {authenticated.value && <nav className="cinema-nav" aria-label="影院导航">
          {cinemaSections.map(([section, label]) => <button
            key={section}
            type="button"
            aria-current={isCinema && cinemaSection.value === section ? 'page' : undefined}
            onClick={() => void selectCinemaSection(section)}
          >{label}</button>)}
        </nav>}
      </div>

      <div className="tools top-actions">
        {authenticated.value && <>
          <button type="button" className="topbar-tool search-tool" onClick={() => void requestSearch()}
            aria-label="搜索作品">
            <Icon name="search" />
            <span>搜索</span>
          </button>
          <button
            type="button"
            className={'topbar-tool admin-tool' + (attentionCount > 0 ? ' has-attention' : '')}
            aria-label={attentionCount > 0 ? `管理，有 ${attentionCount} 项待处理` : '管理'}
            aria-current={!isCinema ? 'page' : undefined}
            onClick={() => void move(isCinema ? 'admin' : 'admin')}
          >
            <Icon name="admin" />
            <span>管理</span>
            {attentionCount > 0 && <i className="attention-dot" aria-label={'有 ' + attentionCount + ' 项待处理'} />}
          </button>
        </>}
        <button
          id="themeToggle"
          type="button"
          className="topbar-tool theme-toggle"
          onClick={toggleTheme}
          aria-label={'切换' + (theme.value === 'dark' ? '浅色' : '深色') + '主题'}
          title={'切换' + (theme.value === 'dark' ? '浅色' : '深色') + '主题'}
        >
          <Icon name="theme" />
          <span className="theme-label">{theme.value === 'dark' ? '浅色' : '深色'}</span>
        </button>
        {authenticated.value && <button
          id="mobileNavToggle"
          ref={toggle}
          className="topbar-tool launcher-tool mobile-nav-toggle"
          type="button"
          aria-label={drawer || launcherOpen ? '关闭全部功能导航' : '打开全部功能导航'}
          aria-controls={compactNavigation ? 'workspaceRail' : 'launcherPanel'}
          aria-expanded={drawer || launcherOpen}
          onClick={handleLauncherToggle}
        ><Icon name="launcher" /></button>}
      </div>
    </header>

    {authenticated.value && launcherOpen && <>
      <button type="button" className="launcher-backdrop" tabIndex={-1} aria-label="关闭功能面板" onClick={() => setLauncherOpen(false)} />
      <div id="launcherPanel" ref={launcher} className="launcher-panel" role="dialog" aria-modal="true" aria-label="全部功能与工作台状态">
        <div className="launcher-head">
          <div>
            <strong>全部功能</strong>
            <small>{health.value.status}</small>
          </div>
          <button type="button" className="icon-button" aria-label="关闭全部功能" onClick={() => setLauncherOpen(false)}>
            <Icon name="close" />
          </button>
        </div>
        <div className="launcher-grid">
          <div className="launcher-col">
            <span className="launcher-title">影院点播</span>
            {cinemaSections.map(([section, label]) => <button key={section} type="button"
              className={isCinema && cinemaSection.value === section ? 'is-current' : undefined}
              onClick={() => void selectCinemaSection(section)}>{label}</button>)}
            <button type="button" onClick={() => void requestSearch()}>全库搜索与扩搜</button>
          </div>
          {groups.map(([id, title, tabs]) => <div key={id} className="launcher-col">
            <span className="launcher-title">{title}</span>
            {tabs.map((tab) => <button key={tab} type="button"
              className={current === tab ? 'is-current' : undefined}
              onClick={() => void move(tab)}>{pageInfo[tab]?.[0]}</button>)}
          </div>)}
        </div>
        <div className="launcher-foot">
          {!isCinema && <button type="button" className="button-secondary" onClick={() => void openCinema()}>
            <Icon name="back" />回到点播
          </button>}
          <button type="button" className="button-ghost" onClick={toggleTheme}>
            <Icon name="theme" />{theme.value === 'dark' ? '浅色主题' : '深色主题'}
          </button>
          <button type="button" className="button-ghost" onClick={logout}>退出管理</button>
        </div>
      </div>
    </>}

    {!authenticated.value ? <ConnectScreen /> : <div
      id="workspace"
      className={'workspace' + (isCinema ? ' is-cinema-mode' : ' is-admin-mode')}
    >
      {drawer && <button
        id="navigationBackdrop"
        className="navigation-backdrop"
        type="button"
        aria-label="关闭工作台导航"
        onClick={() => setDrawer(false)}
      />}
      <aside
        id="workspaceRail"
        ref={rail}
        className={'workspace-rail side-nav' + (drawer ? ' is-open' : '')}
        aria-label="工作台导航"
        role={drawer ? 'dialog' : undefined}
        aria-modal={drawer ? true : undefined}
      >
        <div className="rail-heading">
          <span>功能导航</span>
          <button id="mobileNavClose" type="button" className="icon-button"
            aria-label="关闭导航" onClick={() => setDrawer(false)}>
            <Icon name="close" />
          </button>
        </div>
        <div className="rail-cinema-quick" aria-label="点播入口">
          {cinemaSections.map(([section, label]) => <button key={section} type="button"
            className="rail-page"
            aria-current={isCinema && cinemaSection.value === section ? 'page' : undefined}
            onClick={() => void selectCinemaSection(section)}>{label}</button>)}
        </div>
        {navigation}
        <div className="rail-footer rail-mobile-utilities" aria-label="服务与账号">
          {!isCinema && <button type="button" className="button-secondary rail-back-cinema" onClick={() => void openCinema()}>
            <Icon name="back" />回到点播
          </button>}
          <span id="health" className={'health ' + (health.value.version ? 'online' : '')}
            aria-label={health.value.status} title={health.value.status}>
            <i aria-hidden="true" />
            <span>{health.value.status}</span>
          </span>
          <div className="rail-footer-actions">
            <button type="button" className="button-ghost rail-theme-btn" onClick={toggleTheme}>
              <Icon name="theme" /><span>{theme.value === 'dark' ? '浅色主题' : '深色主题'}</span>
            </button>
            <button id="disconnect" type="button" className="button-ghost" onClick={logout}>退出管理</button>
          </div>
        </div>
      </aside>

      <main id="workspaceHeading" className={'workspace-content' + (isCinema ? ' is-cinema-surface' : ' is-admin-surface')}
        ref={content} tabIndex={-1} aria-label={info[0]}>
        <section id={'panel-' + current} className="panel" role="tabpanel" aria-label={info[0]}>{children}</section>
      </main>
    </div>}

    {authenticated.value && (dock || backgroundJob.value) && <aside id="dock" className="activity-dock dock-floating"
      role="status" aria-live="polite" aria-label="当前播放与任务">
      <div className="dock-thumb" aria-hidden="true">
        {dock?.poster ? <img src={dock.poster} alt="" referrerPolicy="no-referrer" /> : <Icon name="play" />}
      </div>
      <div className="dock-copy">
        <strong className="activity-title">{dock?.title || backgroundJob.value?.title}</strong>
        <small className="activity-state">
          {dock?.subtitle ? `${dock.subtitle} · ${dock.status}` : state(backgroundJob.value?.status ?? 'running')}
        </small>
      </div>
      {dock?.onPrimary ? <button type="button" className="button button-primary dock-primary" onClick={dock.onPrimary}>
        {dock.jellyfinUrl ? '在 Jellyfin 播放' : dock.playUrl ? '试播 / 查看' : '查看详情'}
      </button> : <button type="button" className="button-secondary dock-primary" onClick={() => void openCinema()}>
        查看任务
      </button>}
      {dock?.onDismiss && <button type="button" className="icon-button dock-close" aria-label="收起播放条" onClick={dock.onDismiss}>
        <Icon name="close" />
      </button>}
    </aside>}

    {authenticated.value && <nav className="mobile-bottom" aria-label="移动端底部导航">
      {mobileBottomItems.map((item) => {
        const active = item.section ? (isCinema && cinemaSection.value === item.section) : !isCinema;
        return <button
          key={item.key}
          type="button"
          aria-current={active ? 'page' : undefined}
          onClick={() => void (item.section ? selectCinemaSection(item.section) : move(item.tab || 'admin'))}
        >
          <Icon name={item.icon} />
          <span>{item.label}</span>
        </button>;
      })}
    </nav>}
  </>;
}
