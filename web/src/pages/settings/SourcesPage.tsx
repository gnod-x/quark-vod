import { useEffect, useRef, useState } from 'preact/hooks';
import { useDirty, usePageScope } from '../../core/hooks';
import { confirmDialog } from '../../state/dialog';
import { notify } from '../../state/feedback';
import { CalibratedGauge } from '../../components/CalibratedGauge';
import { ResponsiveTable } from '../../components/ResponsiveTable';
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
  candidates?: number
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
  health?: Health[];
  sidecars?: SidecarHealth[];
  freshness?: FreshnessStatus | null;
}
function freshnessLabel(status?: string): string {
  if (status === 'ok') return '已同步更新';
  if (status === 'unchanged') return '无变化';
  if (status === 'degraded') return '异常保底保留';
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
  'pansou'];
function serialize(node: NodeDraft): SearchNode {
  return {
    id: node.id.trim(),
    name: node.name.trim() || node.id.trim(),
    provider: node.provider,
    base: node.base.trim(),
    timeout: Number(node.timeout),
    enabled: node.enabled,
    path: node.path.trim() || (node.provider === 'pansou' ? '/api/search' : '/search'),
    query_param: node.query_param.trim() || 'q',
    channels: splitList(node.channels),
    categories: splitList(node.categories)
  };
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
    path: node.path || (node.provider === 'pansou' ? '/api/search' : '/search'),
    query_param: node.query_param || 'q',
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
    setNodes(current => current.map(item => item.key === node.key ? {
          ...item,
          provider,
          path: ['/search',
            '/api/search'].includes(item.path) ? provider === 'pansou' ? '/api/search' : '/search' : item.path,
          base: provider === 'tg_web' && item.base === 'https://example.invalid' ? 'https://t.me' : item.base
        }
        : item));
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
        await load();
        setNotice({
            text: '搜索配置已保存，新请求使用新快照。',
            tone: 'success'
          });
        notify('搜索配置已保存。',
          'success');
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
  return <div class="stack">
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
  <p id="pluginState" class="muted">已启用 {
    number(status.enabled_count || 0,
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
  <fieldset disabled={
    Boolean(busy) || !config
  }
  class="stack">
  <div id="sourceList" class="stack">{
    !nodes.length && <p class="empty-state">没有配置搜索节点。新增可信搜索源后保存；空配置会关闭搜索。</p>
  }
  {
    nodes.map((node,
        index) => <details class="source" key={
        node.key
      }
      open={
        index === 0 || node.key.startsWith('new-')
      }
      >
      <summary>
      <strong>{
        node.name || node.id || '新节点'
      }
      </strong>{' '}
      <span class="muted">{
        node.id || '待设置标识'
      }
      · {
        node.provider
      }
      · {
        node.enabled ? '已启用' : '已关闭'
      }
      </span>
      </summary>
      <div class="source-body stack">
      <div class="form-grid">
      <label class="field">唯一标识<input required pattern="[A-Za-z][A-Za-z0-9_.-]{0,63}" value={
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
        ['json',
          'pansou'].includes(node.provider) && <label class="field">搜索路径（JSON / PanSou）<input value={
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
        node.provider === 'json' && <label class="field">查询参数（JSON）<input value={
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
        () => setNodes(current => current.filter(item => item.key !== node.key))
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
      </div>
      </details>)
  }
  </div>
  <div class="toolbar">
  <button id="addNode" type="button" onClick={
    add
  }
  >新增搜索节点</button>
  <button id="saveSources" class="button button-primary" type="submit" disabled={
    !dirty
  }
  >保存搜索配置</button>
  <span id="sourceDirty" class="muted">{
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
        render: row => row.attempts ? <CalibratedGauge value={
          Math.max(0,
            Math.min(100,
              (row.success_rate_24h || 0) * 100))
        }
        max={
          100
        }
        marks={
          [{
              value: 50,
              label: '50%'
            },
            {
              value: 90,
              label: '90%'
            }
          ]
        }
        label={
          `${number((row.success_rate_24h || 0) * 100)}% · ${row.attempts} 次采样`
        }
        /> : '尚无采样'
      },
      {
        key: 'response',
        label: '平均响应',
        render: row => `${number(row.ewma_seconds, 2)} 秒`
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
        status.freshness.summary?.preserved_on_failure ? ' · 本轮探测全部失败，已保留原配置' : ''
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
          render: row => row.status === 'alive' ? (row.redirected ? '跟跳固化' : '直连') : '—'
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
