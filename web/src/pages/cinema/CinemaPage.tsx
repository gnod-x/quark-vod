import { useEffect, useState } from 'preact/hooks';
import { navigate } from '../../state/router';
import { maintainWork } from '../../state/workspace';
import { Icon } from '../../components/Icons';
import { ResponsiveTable } from '../../components/ResponsiveTable';
import { LocalNotice, PageHeading, number, safePublicUrl } from '../settings/pageSupport';
import { useCinema, terminal } from './useCinema';
import { PlaybackStatus } from './PlaybackStatus';
import type { CinemaItem, RawPanItem, Source } from './types';
export { safeCinemaPlayUrl } from './useCinema';
function DetailPoster({
    item,
    titleFallback
  }
  : {
    item: CinemaItem | null;
    titleFallback?: string
  }) {
  const [failed, setFailed] = useState(false);
  useEffect(() => {
      setFailed(false);
    }, [item?.id, item?.poster]);
  const title = item?.title || titleFallback || '作品';
  const usable = !failed && item?.poster && /^https:\/\/image\.tmdb\.org\//.test(item.poster);
  return <figure id="cinemaPoster" class="cinema-poster-frame">
    {usable ? <img src={
      item.poster
    }
    alt={title} loading="lazy" decoding="async" referrerPolicy="no-referrer" onError={
      () => setFailed(true)
    }
    /> : <span class="cinema-poster-placeholder">
      <strong>{title.slice(0, 1)}</strong>
      <small>暂无海报</small>
    </span>}
  </figure>;
}
export default function CinemaPage() {
  const cinema = useCinema();
  const {
    discovery, libraryTab, setLibraryTab, searchResults, searchMeta, rawPan, keyword, setKeyword,
    work, catalogue, selectedItem, variant, setVariant, sources, files, sourceLookup, sourceInspection,
    replacement, setReplacement,
    reason, setReason, job, parked, loading, catalogueBusy, sourceBusy, actionBusy, activity,
    notice, sourceNotice, generation, browse, loadDiscovery, search, rawSearch, runCinemaSearch,
    loadCatalogue, choose, chooseEpisode, findSources, smartPlay, start, expand, subscribe, restoreTask, copyShare,
  } = cinema;
  const scopeWork = work || { id: 0, media_type: 'movie' as const, variant: '' };
  const taskBusy = Boolean(job && !terminal(job));
  const blocked = actionBusy || taskBusy;
  const unavailable = !work || catalogueBusy || work.media_type === 'tv' && !work.episode;
  const version = generation.current;
  function renderSourcesTable(rows: Source[],
    insideFile = false,
    tableId?: string) {
    return <ResponsiveTable<Source> id={tableId} rows={rows} rowKey={row => row.token}
      rowClass={() => 'cinema-source'}
      empty={insideFile ? '没有匹配当前作品和季集的文件。' : '当前搜索范围尚未确认有源。'}
      columns={[
        {
          key: 'name',
          label: '资源名称',
          render: row => <>
            <strong>{row.name}</strong>
            {row.ai_reason && <small class="muted">AI: {row.ai_reason}</small>}
          </>
        },
        {
          key: 'quality',
          label: '画质',
          render: row => row.quality?.level ? <span class="chip">{row.quality.level}</span> : '—'
        },
        {
          key: 'size',
          label: '大小',
          render: row => row.size ? `${number(row.size / 1073741824, 2)} GiB` : '—'
        },
        {
          key: 'inspection',
          label: '包内检查',
          render: row => {
            const inspection = !insideFile && sourceInspection?.source.token === row.token
              ? sourceInspection.state
              : null;
            const label = insideFile ? '找到当前集文件' : inspection === 'checking' ? '正在检查分享'
              : inspection === 'matched' ? `找到 ${sourceInspection?.matchCount || 0} 个文件`
                : inspection === 'missing' ? '没有匹配文件' : inspection === 'error' ? '检查失败' : '尚未检查';
            const tone = insideFile || inspection === 'matched' ? 'found'
              : inspection === 'missing' ? 'no_source' : inspection === 'error' ? 'error'
                : inspection === 'checking' ? 'searching' : 'unknown';
            return <span class={'chip ' + tone}>{label}</span>;
          }
        },
        {
          key: 'actions',
          label: '操作',
          render: row => {
            const inspectedWithoutMatch = !insideFile && sourceInspection?.source.token === row.token
              && sourceInspection.state === 'missing';
            return <div class="row-actions">
            <button type="button" class="button button-primary" disabled={blocked || sourceBusy || inspectedWithoutMatch}
              title={inspectedWithoutMatch ? '分享内没有找到符合当前作品和季集的文件' : undefined}
              onClick={() => void start(row, version)}>
              <Icon name="play" />{row.reuse_saved ? '播放已存文件' : '立即点播'}
            </button>
            {!row.reuse_saved && !insideFile && <button type="button" class="button-secondary"
              disabled={sourceBusy || blocked} onClick={() => void expand(row, version)}>检查包内文件</button>}
            {!row.reuse_saved && <button type="button" class="button-secondary"
              disabled={blocked || sourceBusy} onClick={() => setReplacement(row)}>换用此源</button>}
          </div>;
          }
        }
      ]} />;
  }
  function renderWorksTable(items: CinemaItem[],
    statusLabel: string,
    statusTone: string,
    emptyText: string,
    tableId: string) {
    return <ResponsiveTable<CinemaItem> id={tableId} rows={items}
      rowKey={item => `${item.media_type}-${item.id}`}
      rowClass={item => `cinema-work-record${item.next_air_date ? '' : ' cinema-no-update'}`}
      empty={emptyText}
      columns={[
        {
          key: 'title',
          label: '片名',
          render: item => <button type="button" class="cinema-item" data-id={String(item.id)}
            onClick={() => choose(item)}>
            <span class="cinema-item-title">{item.title}</span>
            {item.overview && <small class="cinema-item-overview muted">{item.overview}</small>}
          </button>
        },
        {
          key: 'type',
          label: '类型',
          render: item => <span class={'chip ' + (item.media_type === 'tv' ? 'watching' : 'done')}>
            <Icon name={item.media_type === 'tv' ? 'tv' : 'film'} />
            {item.media_type === 'tv' ? '剧集' : '电影'}
          </span>
        },
        {
          key: 'year',
          label: '年份',
          render: item => item.year || '—'
        },
        {
          key: 'updated',
          label: '更新日期',
          render: item => item.next_air_date || '—'
        },
        {
          key: 'status',
          label: '状态',
          render: () => <span class={'chip ' + statusTone}>{statusLabel}</span>
        },
        {
          key: 'actions',
          label: '操作',
          render: item => <button type="button" class="button-secondary cinema-row-action"
            aria-label="查看详情" onClick={() => choose(item)}>
            查看<Icon name="chevron" />
          </button>
        }
      ]} />;
  }
  const discoveryTabs = discovery ? [
    { key: 'saved' as const, label: '已保存', items: discovery.saved || [], tone: 'done', status: '已保存', empty: '暂无已存作品，先搜索一部想看的电影。' },
    { key: 'watching' as const, label: '正在追更', items: discovery.watching || [], tone: 'watching', status: '追更中', empty: '订阅剧集后，在这里查看追更作品。' },
    { key: 'trending' as const, label: '热门影视', items: discovery.trending || [], tone: 'available', status: '热门', empty: discovery.trending_error || '暂无热门片目。' },
  ] : [];
  const activeLibrary = discoveryTabs.find(tab => tab.key === libraryTab) || discoveryTabs[0];
  return <div class="stack cinema-page">
  <div hidden={Boolean(work)}><PageHeading title="查找作品"
  actions={
    <button id="cinemaRefresh" type="button" class="button-secondary" disabled={
      loading
    }
    onClick={
      () => void loadDiscovery()
    }
    ><Icon name="refresh" />刷新片库</button>
  }
  >找到想看的作品，选好季集，准备播放。</PageHeading></div>
  {
    !work && <form id="cinemaSearch" class="toolbar cinema-search" onSubmit={
      search
    }
    >
    <label class="field">电影或剧集名称<input id="cinemaKeyword" type="search" required maxLength={
      100
    }
    placeholder="输入完整片名或原名（按 / 快速聚焦）" autoComplete="off" value={
      keyword
    }
    onInput={
      event => setKeyword(event.currentTarget.value)
    }
    />
    </label>
    <button class="button button-primary" disabled={
      loading
    }
     aria-busy={loading}><Icon name={loading ? 'refresh' : 'search'} class={loading ? 'is-spinning' : undefined} />{loading ? '正在查找…' : '查找作品'}</button>
    <button id="cinemaSmartSearch" type="button" class="button-secondary" disabled={
      loading || !keyword.trim()
    }
    onClick={
      () => void runCinemaSearch(true)
    }
    >AI 扩搜</button>
    <button id="cinemaRawSearch" type="button" class="button-secondary" disabled={
      loading || !keyword.trim()
    }
    onClick={
      () => void rawSearch()
    }
    >直搜网盘</button>
    </form>
  }
  <LocalNotice id="cinemaMessage" value={
    work && notice.tone !== 'error' ? { text: '' } : notice
  }
  />
  {
    parked && !job && <aside id="cinemaBackgroundTask" class="section stack">
    <strong>正在处理：《{
      parked.job.title
    }
    》</strong>
    <p>{
      parked.job.message
    }
    </p>
    <div class="toolbar">
    <button type="button" class="button-secondary" onClick={
      restoreTask
    }
    >恢复作品与任务</button>
    <button type="button" class="button-secondary" onClick={
      () => void navigate('#transfers')
    }
    >查看转存任务</button>
    </div>
    </aside>
  }
  {
    !work && <>
    <div id="cinemaBrowseActions" class="toolbar" hidden={searchResults === null && rawPan === null}>{
      (searchResults !== null || rawPan !== null) && <button id="cinemaClearSearch" type="button"
        class="button-secondary" onClick={
        () => {
          browse(true);
          if (!discovery) void loadDiscovery();
        }
      }
      ><Icon name="back" />清除搜索，返回推荐片库</button>
    }
    </div>
    {
      searchMeta?.corrected_query && <div id="cinemaCorrectionNotice" class="notice">
        <strong>{searchMeta.correction_source === 'ai' ? 'AI 智能纠错' : '拼音相近匹配'}：</strong>
        <span>将「{searchMeta.original_query}」自动识别为「{searchMeta.corrected_query}」</span>
        {searchMeta.reason && <span> · {searchMeta.reason}</span>}
      </div>
    }
    <div id="cinemaGroups" aria-busy={
      loading
    }
    >{loading && <div class="cinema-loading" role="status"><span class="loading-line" /><span class="loading-line" />
      <span class="loading-line" /><span class="muted">正在读取片目…</span></div>}{
      rawPan !== null ? <section id="cinemaRawResults" class="section stack">
        <h2>网盘直搜结果（{rawPan.items.length} 条）</h2>
        <ResponsiveTable<RawPanItem> id="cinemaRawTable" rows={rawPan.items}
          rowKey={entry => entry.share_url + entry.name}
          empty="网盘直搜暂未找到相关分享，可更换关键词或检查搜索源活性。"
          columns={[
            {
              key: 'name',
              label: '资源名称',
              render: entry => <strong>{entry.name}</strong>
            },
            {
              key: 'quality',
              label: '画质',
              render: entry => entry.quality?.label || entry.quality?.level ? <span class="chip">{entry.quality?.label || entry.quality?.level}</span> : '—'
            },
            {
              key: 'sources',
              label: '来源',
              render: entry => entry.sources?.join(' / ') || '—'
            },
            {
              key: 'published',
              label: '发布时间',
              render: entry => entry.published_at || '—'
            },
            {
              key: 'actions',
              label: '操作',
              render: entry => {
                const href = safePublicUrl(entry.share_url);
                return href ? <div class="row-actions">
                  <a class="button button-secondary" href={href} target="_blank" rel="noopener noreferrer">
                    <Icon name="external" />打开夸克链接
                  </a>
                  <button type="button" class="button-secondary" onClick={() => void copyShare(href)}>
                    <Icon name="copy" />复制链接</button>
                </div> : '—';
              }
            }
          ]} />
      </section> : searchResults !== null ? <section class="section stack">
        <div class="section-head">
          <h2>搜索结果（{searchResults.length}）</h2>
        </div>
        {renderWorksTable(searchResults, '搜索结果', 'running',
          '没有匹配的作品，可尝试「AI 扩搜」或点击「直搜网盘」跳过片目匹配直接搜源。', 'cinemaSearchTable')}
      </section> : activeLibrary && <section class="section stack">
        <div id="cinemaLibraryTabs" class="cinema-library-tabs" role="tablist" aria-label="片库分类">
          {discoveryTabs.map(tab => <button key={tab.key} id={`cinemaTab-${tab.key}`} type="button" role="tab"
            aria-selected={libraryTab === tab.key} onClick={() => setLibraryTab(tab.key)}>
            {tab.label} {tab.items.length}
          </button>)}
        </div>
        {renderWorksTable(activeLibrary.items, activeLibrary.status, activeLibrary.tone, activeLibrary.empty, 'cinemaLibraryTable')}
        {discovery?.trending_error && libraryTab !== 'trending' && <p class="muted cinema-trending-hint">{discovery.trending_error}</p>}
      </section>
    }
    </div>
    </>
  }
  <section id="cinemaWork" class="stack" hidden={!work}>
    <div class="cinema-detail-toolbar">
      <button id="cinemaBackToLibrary" type="button" class="button-secondary" onClick={() => browse()}>
        <Icon name="back" />返回片库</button>
      <span class="cinema-breadcrumb muted">片库 / <strong id="cinemaCurrentTitle">{selectedItem?.title || '作品详情'}</strong></span>
    </div>
    <section class="section cinema-detail-hero">
      <div class="cinema-detail-header">
        <DetailPoster item={selectedItem} titleFallback={catalogue?.item.title} />
        <div class="cinema-detail-summary">
          <div class="cinema-work-kind muted">{scopeWork.media_type === 'tv' ? '剧集' : '电影'} · {selectedItem?.year || '年份待确认'}</div>
          <h2 id="cinemaTitle">{selectedItem?.title || '正在读取作品…'}</h2>
          <div id="cinemaMeta" class="cinema-meta">
            <span>{scopeWork.media_type === 'tv' ? `第 ${scopeWork.season || '—'} 季 · 第 ${scopeWork.episode || '—'} 集` : '全片'}</span>
            <span>{variant || '标准版本'}</span>
          </div>
          <p id="cinemaOverview" class="muted">{selectedItem?.overview || '暂无作品简介。'}</p>
        </div>
      </div>
    </section>
    <div class="cinema-workspace">
      <section class="section stack cinema-selection" aria-busy={catalogueBusy}>
        <div class="section-head"><h2>选择季集</h2><span class="muted">{catalogueBusy ? '正在读取季集…' : '仅处理当前选定的文件'}</span></div>
        <div class="toolbar cinema-scope">
          <label id="cinemaSeasonLabel" class="field" hidden={scopeWork.media_type !== 'tv'}>季
            <select id="cinemaSeason" disabled={catalogueBusy} value={String(scopeWork.season ?? '')}
              onChange={event => void loadCatalogue({ ...scopeWork, season: Number(event.currentTarget.value) })}>
              {(catalogue?.seasons || []).map(season => <option key={season.number} value={String(season.number)}>
                {season.name || `第 ${season.number} 季`}</option>)}
            </select>
          </label>
          <label class="field">版本<select id="cinemaVariant" disabled={catalogueBusy} value={variant}
            onChange={event => { const next = event.currentTarget.value; setVariant(next); void loadCatalogue({ ...scopeWork, variant: next }); }}>
            {[['', '标准版本'], ['sdr', 'SDR'], ['dubbed', '国语'], ['hdr', 'HDR'], ['remux', 'REMUX']].map(([value, label]) =>
              <option value={value} key={value}>{label}</option>)}
          </select></label>
        </div>
        <div id="cinemaEpisodes" class="episode-list" aria-label="选择播放集数">
          {(catalogueBusy ? [] : catalogue?.episodes || []).map(episode => <button key={episode.number} type="button"
            disabled={!episode.aired || catalogueBusy} aria-pressed={episode.number === scopeWork.episode}
            aria-label={`第 ${episode.number} 集 ${episode.name || ''}${episode.aired ? '' : ' 尚未播出'}`}
            title={episode.name || `第 ${episode.number} 集`} onClick={() => chooseEpisode(episode)}>{episode.number}</button>)}
        </div>
        <div class="cinema-primary-action">
          <button id="cinemaSmart" type="button" class="button button-primary"
            disabled={unavailable || blocked} aria-busy={activity?.kind === 'smart'} onClick={() => void smartPlay()}>
            <Icon name={activity?.kind === 'smart' ? 'refresh' : 'play'} class={activity?.kind === 'smart' ? 'is-spinning' : undefined} />
            {activity?.kind === 'smart' ? activity.phase === 'searching' ? '正在检索片源…' : '正在提交任务…'
              : taskBusy ? '正在准备播放…' : '智能择源并点播'}
          </button>
          <p class="muted">自动选择首个候选，核对目标文件并准备播放入口。完成后选择播放器。</p>
        </div>
        <div class="toolbar cinema-secondary-actions">
          <button id="cinemaSourcesButton" type="button" class="button-secondary" disabled={unavailable || blocked}
            aria-busy={activity?.kind === 'sources'} onClick={() => void findSources()}>
            <Icon name="search" />{activity?.kind === 'sources' ? '正在查找…' : '查找片源'}</button>
          <button id="cinemaSubscribe" type="button" class="button-secondary" hidden={scopeWork.media_type !== 'tv'}
            disabled={unavailable || blocked} aria-busy={activity?.kind === 'subscribe'} onClick={() => void subscribe()}>
            {activity?.kind === 'subscribe' ? '正在订阅…' : '订阅本季追更'}</button>
          <button id="cinemaMaintain" type="button" class="button-secondary"
            onClick={() => void maintainWork(selectedItem?.title || '')}>维护此作品</button>
        </div>
        <LocalNotice id="cinemaSourceMessage" value={sourceNotice} />
      </section>
      <PlaybackStatus cinema={cinema} />
      <div class="cinema-candidates stack">
        <section class="section stack">
          <div class="section-head"><div><h2>候选分享 <span class="muted">{sources.length || ''}</span></h2>
            <p class="muted cinema-source-explainer">搜索只确认分享存在；包内检查才会显示是否找到当前作品和季集的文件。</p></div>
            {sourceLookup === 'partial' && <span class="chip partial">部分搜索源未完成</span>}</div>
          <div id="cinemaSources">
          {sources.length > 0
            ? renderSourcesTable(sources, false, 'cinemaSourcesTable')
            : <div id="cinemaSourcesEmptyState" class="cinema-source-empty" role="status" aria-live="polite">
              <strong>{sourceLookup === 'searching' ? '正在查找候选分享…'
                : sourceLookup === 'empty' ? '暂未找到候选片源'
                  : sourceLookup === 'error' ? '搜索未完成'
                    : '还没有查找候选分享'}</strong>
              <p>{sourceLookup === 'searching' ? '搜索中，尚未开始点播。'
                : sourceLookup === 'empty' ? '当前搜索范围没有返回分享链接。可重试搜索，或检查搜索节点状态。找到分享也不代表其中包含当前集文件。'
                  : sourceLookup === 'error' ? '查看上方错误说明，修复搜索问题后重试。'
                    : '先选择作品、季集和版本，再查找片源。找到分享仍不代表其中包含可点播文件。'}</p>
            </div>}
          </div>
        </section>
        {sourceInspection && <section id="cinemaFiles" class="section stack">
          <div class="section-head"><div><h2>分享内文件检查</h2>
            <p class="muted cinema-source-explainer">{sourceInspection.source.name}</p></div>
            <span class={'chip ' + (sourceInspection.state === 'matched' ? 'found'
              : sourceInspection.state === 'missing' ? 'no_source'
                : sourceInspection.state === 'error' ? 'error' : 'searching')}>
              {sourceInspection.state === 'matched' ? `找到 ${sourceInspection.matchCount} 个文件`
                : sourceInspection.state === 'missing' ? '未找到当前集文件'
                  : sourceInspection.state === 'error' ? '检查失败' : '正在检查分享'}
            </span></div>
          {sourceInspection.state === 'checking' && <p class="loading-state" role="status">
            正在打开分享并核对当前作品、季集和版本…
          </p>}
          {sourceInspection.state === 'matched' && <p class="cinema-inspection-result" role="status">
            分享内找到符合当前作品范围的文件候选。点播提交时，服务端仍会再次核验。
          </p>}
          {sourceInspection.state === 'missing' && <p class="cinema-inspection-result warning" role="status">
            分享目录已读取，但没有找到符合当前作品和季集的文件。这条分享不能点播当前选择。
          </p>}
          {sourceInspection.state === 'error' && <div class="cinema-inspection-result" role="status">
            检查没有完成。可重试包内检查；状态不明时不会把分享标记为可点播。
          </div>}
          {sourceInspection.state === 'error' && <button type="button" class="button-secondary"
            disabled={blocked || sourceBusy} onClick={() => void expand(sourceInspection.source, version)}>
            重新检查包内文件
          </button>}
          {files !== null && <div id="cinemaFileList">{renderSourcesTable(files, true, 'cinemaFilesTable')}</div>}
        </section>}
        {replacement && <section id="cinemaReplacement" class="section stack">
          <h2>确认换源</h2><p id="cinemaReplacementTitle">{replacement.name}</p>
          <div class="toolbar"><label class="field">换源原因<select id="cinemaReason" value={reason}
            onChange={event => setReason(event.currentTarget.value)}>
            {[['corrupted', '原片源无法播放'], ['wrong_episode', '季集不符'], ['dv_color_issue', '杜比视界颜色异常'],
              ['wrong_audio', '音轨不符'], ['hardcoded_ad', '内嵌广告']].map(([value, label]) => <option key={value} value={value}>{label}</option>)}
          </select></label>
          <button id="cinemaReplace" type="button" class="button button-danger" disabled={blocked}
            onClick={() => void start(replacement, version, true)}>确认换用此源</button>
          <button id="cinemaCancelReplace" type="button" class="button-secondary" disabled={actionBusy}
            onClick={() => setReplacement(null)}>取消</button></div>
        </section>}
      </div>
    </div>
  </section>
  </div>;
}
