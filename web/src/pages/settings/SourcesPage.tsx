import { useEffect, useRef, useState } from 'preact/hooks';
import { useDirty, usePageScope } from '../../core/hooks';
import { confirmDialog } from '../../state/dialog';
import { notify } from '../../state/feedback';
import { CalibratedGauge } from '../../components/CalibratedGauge';
import { ResponsiveTable } from '../../components/ResponsiveTable';
import { DialogDisclosure } from '../../components/DialogDisclosure';
import { LocalNotice, PageHeading, date, errorMessage, isAbort, number, splitList, state, type NoticeState } from './pageSupport';
interface SearchNode {
  id: string;
  name: string;
  provider: string;
  base: string;
  timeout: number;
  enabled: boolean;
  path?: string;
  query_param?: string;
  spider?: string;
  spider_rule?: string;
  spider_rule_version?: number;
  channels?: string[];
  categories?: string[]
}
interface NodeDraft {
  key: string;
  id: string;
  name: string;
  provider: string;
  base: string;
  timeout: string;
  enabled: boolean;
  path: string;
  query_param: string;
  spider: string;
  spider_rule: string;
  spider_rule_version: string;
  channels: string;
  categories: string
}
interface SourceConfig {
  version: 1;
  revision: string;
  nodes: SearchNode[]
}
interface Health {
  node?: string;
  id?: string;
  state: string;
  attempts?: number;
  success_rate_24h?: number;
  ewma_seconds?: number;
  p95_seconds?: number | null;
  latency_samples?: number;
  partial_count?: number;
  rate_limited_count?: number;
  http_429_count?: number;
  redirect_count?: number;
  last_http_status?: number;
  last_partial?: boolean;
  last_rate_limited?: boolean;
  last_redirect?: boolean;
  candidates?: number
}
interface SpiderRuleRef {
  name: string;
  version: number;
  adapter: string;
}
interface SpiderAdapterCapabilities {
  adapter: string;
  search: boolean;
  detail: boolean;
  home: boolean;
  home_video: boolean;
  category: boolean;
  category_filters: boolean;
  play_candidate: boolean;
  play_resolution: boolean;
  action: boolean;
  local_search: boolean;
}
interface SidecarHealth {
  node: string;
  name?: string;
  provider: string;
  reachable: boolean;
  status: string;
  plugin_total: number;
  active_plugins: number;
  failing_plugins: number;
  zero_yield_plugins: number;
  degraded_plugins?: number;
  plugins?: string[];
  failing_names?: string[];
  channel_total: number;
  ok_channels: number;
  zero_yield_channels: number;
  tg_reachable: boolean;
}
interface FreshnessSite {
  id: string;
  name: string;
  status: string;
  latency_ms: number;
  redirected: boolean;
  detail_count: number;
  quark_links: number;
  reason: string;
}
interface FreshnessStatus {
  version: number;
  updated_at?: string;
  updated_ts?: number;
  source_file?: string;
  status: string;
  config_updated?: boolean;
  config_error?: string;
  summary?: {
    probed_sites: number;
    alive_html_nodes: number;
    failed_sites: number;
    preserved_on_failure: boolean;
  };
  sites?: FreshnessSite[];
}
interface PluginStatus {
  enabled_count?: number;
  generation?: number;
  error?: string;
  spiders?: string[];
  spider_rules?: SpiderRuleRef[];
  spider_capabilities?: SpiderAdapterCapabilities[];
  health?: Health[];
  sidecars?: SidecarHealth[];
  freshness?: FreshnessStatus | null;
}
function freshnessLabel(status?: string): string {
  if (status === 'probed') return '已巡检，未改配置';
  if (status === 'ok') return '已同步更新';
  if (status === 'unchanged') return '无变化';
  if (status === 'degraded') return '巡检异常，保留原配置';
  return state(status);
}
function reasonText(reason: string): string {
  const labels: Record<string, string> = {
    ok: '可用',
    http_403_cf: 'CF 拦截 (403)',
    http_403: '拒绝访问 (403)',
    http_404: '页面失效 (404)',
    http_5xx: '服务异常 (5xx)',
    tls_error: 'TLS 握手失败',
    timeout: '请求超时',
    no_details: '无搜索结果',
    no_quark_links: '无夸克链接',
    unsafe_redirect: '跳转目标受限',
    unreachable: '连接不可达',
  };
  return labels[reason] || reason;
}
interface NodeReport {
  http_status?: number;
  rate_limited?: boolean
}
interface TestResult {
  elapsed_ms: number;
  count: number;
  nodes?: NodeReport[];
  partial?: boolean
}
const providers = ['html',
  'json',
  'tg_web',
  'pansou',
  'fongmi',
  'spider'];
const spiders = ['panwebshare', 'panwebshare_hj', 'cms_json', 'cms_xml'];
const spiderMethodLabels: Record<string, string> = {
  search: '搜索',
  detail: '详情',
  home: '首页分类',
  home_video: '首页视频',
  category: '分类分页',
  local_search: '本地搜索（搜索后）'
};
function spiderCapabilitiesLabel(row: SpiderAdapterCapabilities): string {
  return Object.entries(spiderMethodLabels)
    .filter(([key]) => row[key as keyof SpiderAdapterCapabilities])
    .map(([, label]) => label)
    .join('、');
}
function spiderLimitsLabel(row: SpiderAdapterCapabilities): string {
  const limits = [];
  if (row.category && !row.category_filters) limits.push('不支持分类筛选');
  if (row.play_candidate) limits.push('播放接口只校验候选');
  if (!row.play_resolution) limits.push('不解析分享页或媒体直链');
  if (!row.action) limits.push('action 未实现');
  return limits.join('；');
}
function defaultPath(provider: string, spider: string): string {
  if (provider === 'pansou') return '/api/search';
  if (spider === 'dsl_html') return '/search';
  if (provider === 'fongmi' || (provider === 'spider' && ['cms_json', 'cms_xml'].includes(spider))) return '/api.php/provide/vod';
  if (provider === 'spider') return '/index.php/vod/search.html';
  return '/search';
}
function spiderOptions(status: PluginStatus, current = ''): string[] {
  const advertised = status.spiders?.length ? status.spiders : spiders;
  const hasHtmlRules = status.spider_rules?.some(rule => rule.adapter === 'dsl_html') || false;
  const options = advertised.filter(spider => spider !== 'dsl_html' || hasHtmlRules);
  const preserveCurrent = Boolean(current && (current !== 'dsl_html' || hasHtmlRules));
  return preserveCurrent && current && !options.includes(current) ? [...options, current] : options;
}
function spiderRuleValue(rule: SpiderRuleRef): string {
  return `${rule.name}@${rule.version}`;
}
function serialize(node: NodeDraft): SearchNode {
  const result: SearchNode = {
    id: node.id.trim(),
    name: node.name.trim() || node.id.trim(),
    provider: node.provider,
    base: node.base.trim(),
    timeout: Number(node.timeout),
    enabled: node.enabled,
    path: node.path.trim() || defaultPath(node.provider, node.spider),
    query_param: node.query_param.trim() || (node.provider === 'fongmi' || node.provider === 'spider' ? 'wd' : 'q'),
    channels: splitList(node.channels),
    categories: splitList(node.categories)
  };
  if (node.provider === 'spider') result.spider = node.spider || 'panwebshare';
  if (node.provider === 'spider' && node.spider === 'dsl_html') {
    result.spider_rule = node.spider_rule.trim();
    result.spider_rule_version = Number(node.spider_rule_version);
  }
  return result;
}
function toDraft(node: SearchNode,
  index: number): NodeDraft {
  return {
    key: `${index}-${node.id}`,
    id: node.id,
    name: node.name || node.id,
    provider: node.provider || 'html',
    base: node.base,
    timeout: String(node.timeout || 4),
    enabled: node.enabled !== false,
    path: node.path || defaultPath(node.provider, node.spider || 'panwebshare'),
    query_param: node.query_param || (node.provider === 'fongmi' || node.provider === 'spider' ? 'wd' : 'q'),
    spider: node.spider || 'panwebshare',
    spider_rule: node.spider_rule || '',
    spider_rule_version: node.spider_rule_version ? String(node.spider_rule_version) : '',
    channels: (node.channels || []).join('\n'),
    categories: (node.categories || []).join('、')
  };
}
export default function SourcesPage() {
  const { request } = usePageScope();
  const [config, setConfig] = useState<SourceConfig | null>(null);
  const [nodes, setNodes] = useState<NodeDraft[]>([]);
  const [baseline, setBaseline] = useState('');
  const [status, setStatus] = useState<PluginStatus>({
    });
  const [busy, setBusy] = useState('');
  const [editing, setEditing] = useState('');
  const editingRef = useRef('');
  function changeEditing(key: string) {
    editingRef.current = key;
    setEditing(key);
  }
  const [keywords, setKeywords] = useState<Record<string,
  string>>({
    });
  const [results, setResults] = useState<Record<string,
  NoticeState>>({
    });
  const [notice, setNotice] = useState<NoticeState>({
      text: '正在读取搜索配置…'
    });
  const newSequence = useRef(0);
  const dirty = Boolean(config) && JSON.stringify(nodes.map(serialize)) !== baseline;
  useDirty('sources',
    dirty);
  function update<K extends keyof NodeDraft>(key: string,
    field: K,
    value: NodeDraft[K]) {
    setNodes(current => current.map(node => node.key === key ? {
          ...node,
          [field]: value
        }
        : node));
  }
  function setProvider(node: NodeDraft,
    provider: string) {
    const spider = provider === 'spider' ? node.spider || 'panwebshare' : '';
    setNodes(current => current.map(item => item.key === node.key ? {
          ...item,
          provider,
          spider,
          path: ['/search',
            '/api/search',
            '/api.php/provide/vod',
            '/index.php/vod/search.html'].includes(item.path) ? defaultPath(provider, spider) : item.path,
          query_param: (provider === 'fongmi' || provider === 'spider') && item.query_param === 'q' ? 'wd' : item.query_param,
          base: provider === 'tg_web' && item.base === 'https://example.invalid' ? 'https://t.me' : item.base
        }
        : item));
  }
  function setSpider(node: NodeDraft, spider: string) {
    const rule = spider === 'dsl_html'
      ? status.spider_rules?.find(item => item.adapter === 'dsl_html')
      : undefined;
    setNodes(current => current.map(item => item.key === node.key ? {
      ...item,
      spider,
      path: ['/api.php/provide/vod', '/index.php/vod/search.html', '/search'].includes(item.path)
        ? defaultPath('spider', spider) : item.path,
      spider_rule: rule?.name || '',
      spider_rule_version: rule ? String(rule.version) : ''
    } : item));
  }
  function setSpiderRule(node: NodeDraft, value: string) {
    const separator = value.lastIndexOf('@');
    const name = separator >= 0 ? value.slice(0, separator) : '';
    const version = separator >= 0 ? value.slice(separator + 1) : '';
    setNodes(current => current.map(item => item.key === node.key ? {
      ...item,
      spider_rule: name,
      spider_rule_version: version
    } : item));
  }
  async function health() {
    try {
      setStatus(await request<PluginStatus>('/api/admin/plugins',
          {
            sequenceKey: 'source-health'
          }));
    }
    catch (error) {
      if (!isAbort(error)) setNotice({
          text: errorMessage(error),
          tone: 'error'
        });
    }
  }
  async function load() {
    const [data, nextStatus] = await Promise.all([request<SourceConfig>('/api/admin/plugins/config',
          {
            sequenceKey: 'source-config'
          }),
        request<PluginStatus>('/api/admin/plugins',
          {
            sequenceKey: 'source-health'
          })]);
    const next = (data.nodes || []).map(toDraft);
    setConfig(data);
    setNodes(next);
    setBaseline(JSON.stringify(next.map(serialize)));
    setStatus(nextStatus);
    setResults({
      });
    return next;
  }
  async function run(key: string,
    action: () => Promise<void>) {
    if (busy) return;
    setBusy(key);
    try {
      await action();
    }
    catch (error) {
      if (!isAbort(error)) setNotice({
          text: `${errorMessage(error)} 当前输入已保留；版本冲突请先复制需保留内容，重新读取后人工合并。`,
          tone: 'error'
        });
    }
    finally {
      setBusy('');
    }
  }
  async function save(event: Event) {
    event.preventDefault();
    if (!config) return;
    const editorKey = editingRef.current;
    const editorIndex = nodes.findIndex(node => node.key === editorKey);
    const editorId = nodes[editorIndex]?.id;
    let returnIndex = -1;
    if (!nodes.length && !await confirmDialog({
          title: '关闭全部搜索源？',
          body: '保存空配置后，新搜源请求将没有可用节点；已存媒体和正在执行的请求快照不受影响。',
          details: [{
              label: '对象',
              value: '全部搜索节点'
            },
            {
              label: '保存后节点数',
              value: '0 个'
            }
          ],
          confirmText: '保存空配置并关闭全部搜索源',
          tone: 'danger'
        })) return;
    await run('save',
      async () => {
        await request<PluginStatus>('/api/admin/plugins/config',
          {
            method: 'PUT',
            body: JSON.stringify({
                version: 1,
                nodes: nodes.map(serialize),
                revision: config.revision
              }),
            sequenceKey: 'source-save'
          });
        const next = await load();
        if (editorKey && editingRef.current === editorKey) {
          const byId = next.findIndex(node => node.id === editorId);
          returnIndex = byId >= 0 ? byId : Math.min(editorIndex, next.length - 1);
          changeEditing('');
        }
        setNotice({
            text: '搜索配置已保存，新请求使用新快照。',
            tone: 'success'
          });
        notify('搜索配置已保存。',
          'success');
      });
    if (returnIndex >= 0) requestAnimationFrame(() => {
      document.getElementById(`sourceEditor-${returnIndex}Trigger`)?.focus({ preventScroll: true });
    });
  }
  async function reload() {
    if (dirty && !await confirmDialog({
          title: '重载搜索节点配置？',
          body: '重载会放弃本页未保存的节点地址、解析规则与启用状态，并读取服务端当前配置。',
          details: [{
              label: '当前节点',
              value: `${nodes.length} 个`
            },
            {
              label: '未保存修改',
              value: '将被服务端配置替换'
            }
          ],
          confirmText: '放弃输入并重载搜索配置',
          tone: 'normal'
        })) return;
    await run('reload',
      async () => {
        await request<PluginStatus>('/api/admin/plugins/reload',
          {
            method: 'POST',
            sequenceKey: 'source-reload'
          });
        await load();
        setNotice({
            text: '搜索配置已重载。',
            tone: 'success'
          });
      });
  }
  async function test(node: NodeDraft) {
    if (dirty) {
      setNotice({
          text: '请先保存全部配置，再对当前节点测速。',
          tone: 'warning'
        });
      return;
    }
    await run(`test:${node.key}`,
      async () => {
        setResults(current => ({
              ...current,
              [node.key]: {
                text: '正在搜索，请稍候。'
              }
            }));
        try {
          const data = await request<TestResult>('/api/admin/plugins/test-node',
            {
              method: 'POST',
              body: JSON.stringify({
                  id: node.id,
                  keyword: (keywords[node.key] || '流浪地球').trim()
                }),
              sequenceKey: `source-test:${node.key}`
            });
          const report = data.nodes?.[0];
          setResults(current => ({
                ...current,
                [node.key]: {
                  text: `${number(data.elapsed_ms, 0)} ms · ${number(data.count, 0)} 个候选 · HTTP ${report?.http_status || '未返回'}${report?.rate_limited ? ' · 检测到限流或验证页' : ''}${data.partial ? ' · 部分请求未完成' : ' · 搜索完成'}`,
                  tone: report?.rate_limited || data.partial ? 'warning' : 'success'
                }
              }));
          await health();
        }
        catch (error) {
          if (!isAbort(error)) setResults(current => ({
                ...current,
                [node.key]: {
                  text: errorMessage(error),
                  tone: 'error'
                }
              }));
        }
      });
  }
  function add() {
    const key = `new-${++newSequence.current}`;
    changeEditing(key);
    setNodes(current => [...current,
        {
          key,
          id: `node-${Date.now().toString(36)}-${newSequence.current}`,
          name: '新搜索源',
          provider: 'html',
          base: 'https://example.invalid',
          timeout: '4',
          enabled: false,
          path: '/search',
          query_param: 'q',
          spider: 'panwebshare',
          spider_rule: '',
          spider_rule_version: '',
          channels: '',
          categories: ''
        }
      ]);
  }
  useEffect(() => {
      void run('load',
        async () => {
          await load();
          setNotice({
              text: '搜索配置已读取。保存后新请求使用新快照。'
            });
        });
    },
    []);
  return <div class="stack sources-page">
  <PageHeading title="搜索源" actions={
    <>
    <button id="reloadPlugins" disabled={
      Boolean(busy)
    }
    onClick={
      () => void reload()
    }
    >重新读取并重载</button>
    <button id="refreshHealth" disabled={
      Boolean(busy)
    }
    onClick={
      () => void health()
    }
    >刷新健康度</button>
    </>
  }
  >配置可信节点并单独测速。节点健康度只基于实际搜索采样。</PageHeading>
  <dl class="metrics-strip automation-kpis source-kpis" aria-label="搜索源健康总览">
    <div><dt>启用节点</dt><dd>{config ? config.nodes.filter(node => node.enabled).length : '—'}</dd><small>服务端已保存配置</small></div>
    <div><dt>Spider 节点</dt><dd>{config ? config.nodes.filter(node => node.provider === 'spider').length : '—'}</dd><small>含审核过的 DSL 规则</small></div>
    <div><dt>PanSou 侧车</dt><dd class="kpi-text">{status.sidecars?.length
      ? `${status.sidecars.filter(sidecar => sidecar.reachable).length}/${status.sidecars.length} 可达` : '未上报'}</dd><small>实时活性窗口</small></div>
    <div><dt>当前 revision</dt><dd class="kpi-text revision-value">{config?.revision?.slice(0, 10) || '—'}</dd><small>{dirty ? '本地有未保存修改' : '配置并发保护版本'}</small></div>
  </dl>
  <p id="pluginState" class="muted">已启用 {
    number(status.enabled_count ?? config?.nodes.filter(node => node.enabled).length ?? 0,
      0)
  }
  个节点 · 配置版本 {
    number(status.generation || 0,
      0)
  }
  {
    status.sidecars?.[0]
      ? ` · 聚合插件 ${number(status.sidecars[0].active_plugins, 0)}/${number(status.sidecars[0].plugin_total, 0)} 可用`
      : ''
  }
  {
    status.freshness?.summary
      ? ` · 自动保鲜${freshnessLabel(status.freshness.status)}（${number(status.freshness.summary.alive_html_nodes, 0)}/${number(status.freshness.summary.probed_sites, 0)} 站存活）`
      : ''
  }
  {
    status.error ? ' · 新配置异常，保留上一有效版本' : ''
  }
  </p>
  <LocalNotice id="sourceMessage" value={
    notice
  }
  />
  <form id="sourceForm" onSubmit={
    save
  }
  class="stack">
  <fieldset class="plain-fieldset stack">
  <div id="sourceList" class="stack" tabIndex={-1}>{
    !nodes.length && <p class="empty-state">没有配置搜索节点。新增可信搜索源后保存；空配置会关闭搜索。</p>
  }
  {
    nodes.map((node, index) => {
      const sample = status.health?.find(row => (row.node || row.id) === node.id);
      const capability = status.spider_capabilities?.find(row => row.adapter === node.spider);
      const provider = node.provider === 'spider' && node.spider === 'dsl_html' ? 'DSL'
        : ({ pansou: 'PanSou', spider: 'Spider', html: 'HTML', tg_web: 'TG', json: 'JSON', fongmi: 'FongMi' } as Record<string, string>)[node.provider] || node.provider;
      return <DialogDisclosure id={`sourceEditor-${index}`} className="source" key={node.key}
        title={`${node.name || node.id || '新节点'} · 编辑与测速`} disabled={Boolean(busy) || !config}
        open={editing === node.key} onOpenChange={value => changeEditing(value ? node.key : '')}
        fallbackFocus={() => document.getElementById('sourceList')} label={<>
          <span class="source-summary-main"><strong>{node.name || node.id || '新节点'}</strong>
            <span class="source-summary-tags"><span class="chip provider-badge" data-provider={provider}>{provider}</span>
              <span title={node.enabled ? '已启用' : '已关闭'} class={'chip source-enabled ' + (node.enabled ? 'complete' : 'disabled')}>{node.enabled ? '已启用' : '已关闭'}</span>
            </span><small class="muted">{node.id || '待设置标识'}{capability ? ` · ${spiderCapabilitiesLabel(capability)}` : ''}</small>
          </span>
          <span class="source-summary-health">
            <span>{sample?.attempts ? `${number((sample.success_rate_24h || 0) * 100)}% 成功` : '尚无采样'}</span>
            <small class="muted">{sample?.p95_seconds == null ? 'P95 待采样' : `P95 ${number(sample.p95_seconds, 2)} 秒`}</small>
          </span>
          <span class="source-edit-label">编辑</span>
        </>}>
      <div class="source-body stack">
      <div class="form-grid">
      <label class="field">唯一标识<input required pattern={'[A-Za-z][A-Za-z0-9_.\\-]{0,63}'} value={
        node.id
      }
      onInput={
        event => update(node.key,
          'id',
          event.currentTarget.value)
      }
      />
      </label>
      <label class="field">显示名称<input maxLength={
        100
      }
      value={
        node.name
      }
      onInput={
        event => update(node.key,
          'name',
          event.currentTarget.value)
      }
      />
      </label>
      <label class="field">解析器<select value={
        node.provider
      }
      onChange={
        event => setProvider(node,
          event.currentTarget.value)
      }
      >{
        [...new Set([...providers,
              node.provider])].map(provider => <option key={
            provider
          }
          value={
            provider
          }
          >{
            provider
          }
          </option>)
      }
      </select>
      </label>
      <label class="field">请求超时（秒）<input type="number" min=".1" max="7" step=".1" required value={
        node.timeout
      }
      onInput={
        event => update(node.key,
          'timeout',
          event.currentTarget.value)
      }
      />
      </label>
      <label class="field field-wide">可信服务地址<input required type="url" value={
        node.base
      }
      onInput={
        event => update(node.key,
          'base',
          event.currentTarget.value)
      }
      />
      </label>
      {
        node.provider === 'spider' && <label class="field">Spider 适配器<select value={
          node.spider
        }
        onChange={
          event => setSpider(node, event.currentTarget.value)
        }
        >{spiderOptions(status, node.spider).map(spider => <option key={spider} value={spider}>{spider}</option>)}</select>
        </label>
      }
      {
        node.provider === 'spider' && node.spider === 'dsl_html' && <label class="field">已审核的 HTML 规则<select required value={
          node.spider_rule && node.spider_rule_version
            ? `${node.spider_rule}@${node.spider_rule_version}`
            : ''
        }
        onChange={
          event => setSpiderRule(node, event.currentTarget.value)
        }
        >{(status.spider_rules || []).filter(rule => rule.adapter === 'dsl_html').map(rule => <option key={spiderRuleValue(rule)} value={spiderRuleValue(rule)}>{rule.name} · v{rule.version}</option>)}</select>
        </label>
      }
      {
        ['json',
          'pansou',
          'fongmi',
          'spider'].includes(node.provider) && !(node.provider === 'spider' && node.spider === 'dsl_html') && <label class="field">搜索路径（JSON / PanSou / FongMi / Spider）<input value={
          node.path
        }
        onInput={
          event => update(node.key,
            'path',
            event.currentTarget.value)
        }
        />
        </label>
      }
      {
        ['json',
          'fongmi',
          'spider'].includes(node.provider) && !(node.provider === 'spider' && node.spider === 'dsl_html') && <label class="field">查询参数（JSON / FongMi / Spider）<input value={
          node.query_param
        }
        onInput={
          event => update(node.key,
            'query_param',
            event.currentTarget.value)
        }
        />
        </label>
      }
      {
        node.provider === 'tg_web' && <label class="field">TG 频道（逗号或换行，不含 @）<textarea value={
          node.channels
        }
        onInput={
          event => update(node.key,
            'channels',
            event.currentTarget.value)
        }
        />
        </label>
      }
      <label class="field">分类亲和（留空为通用）<input value={
        node.categories
      }
      onInput={
        event => update(node.key,
          'categories',
          event.currentTarget.value)
      }
      />
      </label>
      <label class="check">
      <input type="checkbox" checked={
        node.enabled
      }
      onChange={
        event => update(node.key,
          'enabled',
          event.currentTarget.checked)
      }
      />启用此节点</label>
      </div>
      <div class="source-actions toolbar">
      <input aria-label={
        `节点 ${node.name || node.id} 的测速片名`
      }
      placeholder="测速片名" value={
        keywords[node.key] ?? '流浪地球'
      }
      onInput={
        event => setKeywords(current => ({
              ...current,
              [node.key]: event.currentTarget.value
            }))
      }
      />
      <button type="button" onClick={
        () => void test(node)
      }
      >单节点测速</button>
      <button type="button" class="button button-danger" onClick={
        () => {
          changeEditing('');
          setNodes(current => current.filter(item => item.key !== node.key));
          const nextIndex = Math.min(index, nodes.length - 2);
          requestAnimationFrame(() => {
            const id = nextIndex >= 0 ? `sourceEditor-${nextIndex}Trigger` : 'addNode';
            document.getElementById(id)?.focus({ preventScroll: true });
          });
        }
      }
      >移除此节点</button>
      </div>{
        results[node.key] && <LocalNotice id={
          `node-result-${index}`
        }
        value={
          results[node.key]
        }
        />
      }
      <LocalNotice id={`node-save-${index}`} value={notice} />
      <div class="toolbar save-bar">
        <button type="submit" class="button-primary" disabled={!dirty || Boolean(busy)}>保存搜索配置</button>
        <span class="muted">保存全部节点修改。关闭保留本页输入。</span>
      </div>
      </div>
      </DialogDisclosure>; })
  }
  </div>
  <div class="toolbar save-bar">
  <button id="addNode" type="button" disabled={Boolean(busy) || !config} onClick={
    add
  }
  >新增搜索节点</button>
  <button id="saveSources" class="button button-primary" type="submit" disabled={
    !dirty || Boolean(busy) || !config
  }
  >保存搜索配置</button>
  <span id="sourceDirty" class={dirty ? 'dirty-indicator' : 'muted'} role="status">{
    dirty ? '有未保存的修改。' : ''
  }
  </span>
  </div>
  </fieldset>
  </form>
  <section class="section">
  <h2>搜索节点健康度</h2>
  <ResponsiveTable<Health> id="healthRows" rows={
    status.health || []
  }
  rowKey={
    row => row.node || row.id || row.state
  }
  empty="尚无搜索采样。执行单节点测速后刷新健康度。" columns={
    [
      {
        key: 'node',
        label: '节点',
        render: row => <strong>{
          row.node || row.id
        }
        </strong>
      },
      {
        key: 'state',
        label: '断路器',
        render: row => state(row.state)
      },
      {
        key: 'rate',
        label: '24h 成功率',
        render: row => row.attempts ? <CalibratedGauge value={Math.max(0, Math.min(100, (row.success_rate_24h || 0) * 100))}
          max={100} label={`${number((row.success_rate_24h || 0) * 100)}% · ${row.attempts} 次采样`} /> : '尚无采样'
      },
      {
        key: 'response',
        label: '响应分位',
        render: row => <><span>平均 {number(row.ewma_seconds, 2)} 秒</span><small>
          P95 {row.p95_seconds == null ? '未采样' : `${number(row.p95_seconds, 2)} 秒`} · {number(row.latency_samples, 0)} 次
        </small></>
      },
      {
        key: 'diagnostics',
        label: '异常诊断',
        render: row => row.attempts ? <><span>
          {`partial ${number(row.partial_count, 0)} · 429 ${number(row.http_429_count, 0)} · 跳转 ${number(row.redirect_count, 0)}`}
        </span><small>
          {`限流/验证 ${number(row.rate_limited_count, 0)} · 最近 HTTP ${row.last_http_status || '未返回'} · ${[
            row.last_partial && '部分结果',
            row.last_rate_limited && '限流/验证',
            row.last_redirect && '跳转'
          ].filter(Boolean).join('、') || '最近请求正常'}`}
        </small></> : '尚无采样'
      },
      {
        key: 'count',
        label: '有效候选',
        render: row => number(row.candidates || 0,
          0)
      },
    ]
  }
  />
  </section>
  {
    Boolean(status.spider_capabilities?.length) && <details id="spiderCapabilitiesStatus" class="section">
    <summary>Spider 适配器能力</summary>
    <p class="muted">显示当前内置生命周期实现；播放候选校验不代表打开夸克分享或解析媒体直链。</p>
    <ResponsiveTable<SpiderAdapterCapabilities> id="spiderCapabilitiesRows" rows={
      status.spider_capabilities || []
    }
    rowKey={
      row => row.adapter
    }
    columns={
      [
        {
          key: 'adapter',
          label: '适配器',
          render: row => <strong>{row.adapter}</strong>
        },
        {
          key: 'methods',
          label: '已实现',
          render: row => spiderCapabilitiesLabel(row)
        },
        {
          key: 'limits',
          label: '边界',
          render: row => spiderLimitsLabel(row)
        }
      ]
    }
    />
    </details>
  }
  {
    Boolean(status.sidecars?.length) && <section id="sidecarStatus" class="section">
    <h2>聚合引擎与插件活性</h2>
    <p class="muted">来自 PanSou 侧车实时健康窗口，反映各搜索插件及 TG 频道近期可用状态。</p>
    <ResponsiveTable<SidecarHealth> id="sidecarRows" rows={
      status.sidecars || []
    }
    rowKey={
      row => row.node
    }
    empty="暂无聚合引擎状态。" columns={
      [
        {
          key: 'node',
          label: '聚合节点',
          render: row => <><strong>{
            row.name || row.node
          }
          </strong><small class={
            row.reachable ? 'good' : 'error'
          }>{
            row.reachable ? '在线' : '离线'
          }
          </small></>
        },
        {
          key: 'plugins',
          label: '插件活性',
          render: row => {
            const total = Math.max(1, row.plugin_total || 0);
            return <CalibratedGauge value={
              row.active_plugins || 0
            }
            max={
              total
            }
            marks={
              [
                {
                  value: Math.max(1, Math.round(total * 0.5)),
                  label: '50%'
                },
                {
                  value: Math.max(1, Math.round(total * 0.9)),
                  label: '90%'
                }
              ]
            }
            label={
              `${number(row.active_plugins, 0)}/${number(row.plugin_total, 0)} 可用 · 报错 ${number(row.failing_plugins, 0)} · 零产出 ${number(row.zero_yield_plugins, 0)}`
            }
            />;
          }
        },
        {
          key: 'channels',
          label: 'TG 频道',
          render: row => <><span>{
            `${number(row.ok_channels, 0)}/${number(row.channel_total, 0)} 活跃`
          }
          </span><small>{
            row.tg_reachable ? 't.me 可达' : 't.me 不可达'
          }
          </small></>
        },
        {
          key: 'detail',
          label: '插件明细',
          render: row => row.failing_names?.length
            ? <><span class="error">异常：{
              row.failing_names.join(', ')
            }
            </span>{
              row.plugins?.length ? <small>{
                `已加载 ${row.plugins.length} 项`
              }
              </small> : null
            }</>
            : <><span>{
              row.reachable ? '无持续报错' : '未连接'
            }
            </span>{
              row.plugins?.length ? <small>{
                row.plugins.join(', ')
              }
              </small> : null
            }</>
        },
      ]
    }
    />
    </section>
  }
  {
    status.freshness && <section id="freshnessStatus" class="section">
    <h2>自动保鲜巡检</h2>
    <p class="muted">
      上次巡检：{
        date(status.freshness.updated_at || status.freshness.updated_ts)
      }
      {
        ` · 结果：${freshnessLabel(status.freshness.status)}`
      }
      {
        status.freshness.summary
          ? ` · 存活 ${number(status.freshness.summary.alive_html_nodes, 0)}/${number(status.freshness.summary.probed_sites, 0)} 站`
          : ''
      }
      {
        status.freshness.config_error === 'source_unreadable' ? ' · 无法读取 TVBox 站点清单'
          : status.freshness.config_error === 'lock_unavailable' ? ' · 无法锁定搜索配置'
          : status.freshness.summary?.preserved_on_failure ? ' · 本轮探测全部失败，已保留原配置' : ''
      }
    </p>
    <ResponsiveTable<FreshnessSite> id="freshnessRows" rows={
      status.freshness.sites || []
    }
    rowKey={
      row => row.id
    }
    empty="暂无自动保鲜明细。" columns={
      [
        {
          key: 'name',
          label: '托管站点',
          render: row => <><strong>{
            row.name
          }
          </strong><small>{
            row.id
          }
          </small></>
        },
        {
          key: 'status',
          label: '状态',
          render: row => <><span class={
            row.status === 'alive' ? 'good' : 'error'
          }>{
            row.status === 'alive' ? '存活' : '失效'
          }
          </span><small>{
            reasonText(row.reason)
          }
          </small></>
        },
        {
          key: 'latency',
          label: '响应',
          render: row => row.latency_ms > 0 ? `${number(row.latency_ms, 0)} ms` : '—'
        },
        {
          key: 'route',
          label: '落点解析',
          render: row => row.status === 'alive' ? (row.redirected ? '跟随跳转' : '直连') : '—'
        },
        {
          key: 'quark',
          label: '夸克验证',
          render: row => row.status === 'alive'
            ? `详情 ${number(row.detail_count, 0)} · 夸克 ${number(row.quark_links, 0)}`
            : '—'
        },
      ]
    }
    />
    </section>
  }
  </div>;
}
