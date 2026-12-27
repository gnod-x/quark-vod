import { useEffect, useLayoutEffect, useRef, useState } from 'preact/hooks';
import { DialogDisclosure } from '../../components/DialogDisclosure';
import { ReportViewer } from '../../components/ReportViewer';
import { useDirty, usePageScope } from '../../core/hooks';
import { confirmDialog } from '../../state/dialog';
import { LocalNotice, errorMessage, isAbort, type NoticeState } from './pageSupport';

type PluginState = 'active' | 'draining' | 'unloaded';
type PluginAction = 'load' | 'drain' | 'unload' | 'resume';

export interface DrivePlugin {
  id: string;
  name: string;
  version: string;
  origin: 'builtin' | 'plugin';
  state: PluginState;
  busy: boolean;
  capabilities: string[];
}
interface DriveCandidate {
  bundle: string;
  digest: string;
  manifest: { id: string; name: string; version: string };
}
export interface PluginDocument {
  revision: number;
  plugins: DrivePlugin[];
  candidates: DriveCandidate[];
  errors: Array<{ bundle: string; error: string }>;
}
interface ReviewedAction {
  target: string;
  id: string;
  name: string;
  revision: number;
  action: PluginAction;
  bundle?: string;
  digest?: string;
}
interface Props {
  onChanged?: () => void;
  onDocumentChange?: (document: PluginDocument) => void;
  openTarget?: string;
  onOpenTargetChange?: (target: string) => void;
  configurableIds?: string[];
  onConfigure?: (id: string) => void;
}

const stateLabels: Record<PluginState, string> = {
  active: '驱动可接收新操作', draining: '已停止接单', unloaded: '已卸载',
};
const capabilityLabels: Record<string, string> = {
  inspect: '分享检查', save: '保存', resume: '任务恢复', playback: '播放入口', remove: '文件移除',
};
const actionLabels: Record<PluginAction, string> = {
  load: '加载驱动', drain: '停止接单', unload: '卸载驱动', resume: '恢复接单',
};
function checkedDocument(value: PluginDocument) {
  if (!value || !Number.isSafeInteger(value.revision) || value.revision < 0
    || !Array.isArray(value.plugins) || !Array.isArray(value.candidates) || !Array.isArray(value.errors)) {
    throw new Error('驱动列表响应不完整，请重新发现。');
  }
  return value;
}
function actionResult(action: PluginAction, current: DrivePlugin | undefined) {
  if (action === 'load') return '驱动已加载。请核对网盘配置后再使用。';
  if (action === 'unload') return '驱动已卸载，原有数据和凭据已保留。';
  if (action === 'resume') return '驱动已恢复接单。';
  return current?.busy
    ? '已停止接单，等待正在执行的网盘操作完成。请手动刷新状态。'
    : '已停止接单，当前没有网盘操作，可卸载驱动。';
}

export function DrivePluginSection({
  onChanged, onDocumentChange, openTarget, onOpenTargetChange, configurableIds = [], onConfigure,
}: Props) {
  const { request } = usePageScope();
  const mounted = useRef(false);
  const operation = useRef(false);
  const refreshButton = useRef<HTMLButtonElement>(null);
  const maintenance = useRef<HTMLDetailsElement>(null);
  const [doc, setDoc] = useState<PluginDocument | null>(null);
  const [busy, setBusy] = useState(false);
  const [review, setReview] = useState<ReviewedAction | null>(null);
  const [localOpen, setLocalOpen] = useState('');
  const open = openTarget ?? localOpen;
  const [notice, setNotice] = useState<NoticeState>({ text: '' });
  const [results, setResults] = useState<Record<string, NoticeState>>({});
  useDirty('drive-plugins', busy || review !== null, 'configuration');

  useLayoutEffect(() => {
    if (open && maintenance.current) maintenance.current.open = true;
  }, [open]);
  function changeOpen(target: string) {
    if (target && maintenance.current) maintenance.current.open = true;
    setLocalOpen(target);
    onOpenTargetChange?.(target);
  }

  async function discover(manual = true) {
    if (operation.current) return;
    operation.current = true;
    setBusy(true);
    try {
      if (manual && review && !await confirmDialog({
        title: '重新发现网盘驱动？',
        body: '上次操作的结果尚未核对。重新发现会替换当前清单并清除保留的操作对象，请核对最新状态后再操作。',
        details: [{ label: '驱动 ID', value: review.id }, { label: '上次操作', value: actionLabels[review.action] }],
        confirmText: '重新发现并核对', tone: 'normal',
      })) return;
      if (!mounted.current) return;
      setNotice({ text: '正在发现网盘驱动…' });
      const next = checkedDocument(await request<PluginDocument>('/api/admin/drive-plugins', {
        sequenceKey: 'drive-plugins',
      }));
      setDoc(next);
      onDocumentChange?.(next);
      setReview(null);
      setResults({});
      setNotice({ text: manual ? '驱动清单已更新。' : '', tone: 'success' });
    } catch (error) {
      if (!isAbort(error) && mounted.current) setNotice({ text: errorMessage(error), tone: 'error' });
    } finally {
      operation.current = false;
      if (mounted.current) setBusy(false);
    }
  }

  async function change(value: ReviewedAction) {
    if (operation.current || review) return;
    operation.current = true;
    setBusy(true);
    let changed = false;
    try {
      if (value.action === 'drain' && !await confirmDialog({
        title: '停止接收新任务？',
        body: value.name + '将停止接收新的网盘操作，正在执行的操作会继续完成。原有数据和凭据保留，空闲后可卸载驱动。',
        details: [{ label: '驱动 ID', value: value.id }],
        confirmText: '停止接单并等待', tone: 'normal',
      })) return;
      if (value.action === 'unload' && !await confirmDialog({
        title: '卸载网盘驱动？',
        body: value.name + '卸载后将无法通过此驱动检查分享、转存、恢复任务或生成新的播放入口。原有云端数据和凭据保留。',
        details: [{ label: '驱动 ID', value: value.id }],
        confirmText: '卸载此驱动', tone: 'danger',
      })) return;
      if (!mounted.current) return;
      setReview(value);
      setResults(current => ({ ...current, [value.target]: { text: '正在' + actionLabels[value.action] + '…' } }));
      const { revision, action, bundle, digest } = value;
      const next = checkedDocument(await request<PluginDocument>('/api/admin/drive-plugins/' + encodeURIComponent(value.id), {
        method: 'PUT', body: JSON.stringify({ revision, action, bundle, digest }), sequenceKey: 'drive-plugins',
      }));
      setDoc(next);
      onDocumentChange?.(next);
      setReview(null);
      setResults(current => ({
        ...current,
        [value.target]: { text: actionResult(action, next.plugins.find(plugin => plugin.id === value.id)), tone: 'success' },
      }));
      changed = true;
    } catch (error) {
      if (!isAbort(error) && mounted.current) {
        setReview(value);
        setResults(current => ({
          ...current,
          [value.target]: {
            text: errorMessage(error) + ' 当前清单与操作对象已保留；请重新发现并核对状态后再操作。',
            tone: 'error',
          },
        }));
      }
    } finally {
      operation.current = false;
      if (mounted.current) setBusy(false);
    }
    if (changed && mounted.current) onChanged?.();
  }

  useEffect(() => {
    mounted.current = true;
    void discover(false);
    return () => { mounted.current = false; };
  }, []);

  const blocked = busy || review !== null;
  const disclosure = (key: string) => ({
    open: open === key,
    onOpenChange: (value: boolean) => changeOpen(value ? key : ''),
    fallbackFocus: () => refreshButton.current,
  });
  function action(plugin: DrivePlugin, target: string, value: PluginAction) {
    if (!doc) return;
    void change({ target, id: plugin.id, name: plugin.name, revision: doc.revision, action: value });
  }

  const summary = doc
    ? `${doc.plugins.length} 个已登记 · ${doc.candidates.length} 个候选版本${review ? ' · 操作待核对' : busy ? ' · 正在处理' : ''}`
    : notice.tone === 'error' ? '驱动清单读取失败，展开后重试' : '正在读取驱动清单…';
  return <details id="drivePluginMaintenance" ref={maintenance} class="drive-plugin-maintenance">
    <summary><span class="setting-entry"><strong>高级：网盘驱动维护</strong><small role="status">{summary}</small></span></summary>
    <section id="drivePlugins" class="stack" aria-label="网盘驱动" aria-busy={busy}>
    <div class="section-head">
      <div><h2>网盘驱动</h2><p>驱动加载与账号启用分别控制。驱动可接单后，仍需配置并启用对应账号；停用前须等待在途网盘操作完成。</p></div>
      <button id="drivePluginsRefresh" ref={refreshButton} type="button" disabled={busy}
        onClick={() => void discover()}>重新发现驱动</button>
    </div>
    <LocalNotice id="drivePluginsMessage" value={notice} />
    {review && !busy && <p class="muted" role="status">上次操作尚待核对，当前清单已保留。重新发现后可继续操作。</p>}
    {doc && <div class="stack" aria-label="已登记驱动">
      {doc.plugins.length === 0 && <p class="empty-state">尚未登记网盘驱动。</p>}
      {doc.plugins.map(plugin => {
        const target = 'drive-plugin-' + plugin.id;
        return <DialogDisclosure key={plugin.id} id={target} title={plugin.name}
          className="section settings-section flat-section" {...disclosure(target)}
          label={<span class="setting-entry"><strong>{plugin.name}</strong>
            <small>{stateLabels[plugin.state]} · {plugin.busy ? '有在途操作' : '已空闲'} · {plugin.version}</small></span>}>
          <ReportViewer value={{
            '驱动 ID': plugin.id, '版本': plugin.version, '来源': plugin.origin === 'builtin' ? '内建驱动' : '扩展驱动',
            '状态': stateLabels[plugin.state], '网盘操作': plugin.busy ? '有在途操作' : '已空闲',
            '能力': plugin.capabilities.map(value => capabilityLabels[value] || value).join('、') || '未声明',
          }} />
          <p class="muted">此处仅控制驱动接收新操作，不会启用网盘账号，也不表示账号或播放已经验证。</p>
          {plugin.state === 'draining' && <p class="muted">{plugin.busy
            ? '正在等待网盘操作完成，请手动刷新状态后再操作。'
            : '当前已停止接单，可恢复接单或卸载驱动。'}</p>}
          {plugin.state === 'unloaded' && plugin.origin === 'plugin'
            && <p class="muted">从下方已发现驱动中选择要加载的版本。</p>}
          <LocalNotice id={target + '-message'} value={results[target] || { text: '' }} />
          <div class="toolbar">
            {onConfigure && configurableIds.includes(plugin.id) && <button type="button" class="button-secondary"
              onClick={() => onConfigure(plugin.id)}>配置{plugin.name}账号</button>}
            {review?.target === target && <button type="button" disabled={busy}
              onClick={() => void discover()}>重新发现并核对</button>}
            {plugin.state === 'active' && <button type="button" disabled={blocked}
              onClick={() => action(plugin, target, 'drain')}>停止接单</button>}
            {plugin.state === 'draining' && <>
              <button type="button" disabled={blocked || plugin.busy}
                onClick={() => action(plugin, target, 'resume')}>恢复接单</button>
              <button type="button" class="button-danger" disabled={blocked || plugin.busy}
                onClick={() => action(plugin, target, 'unload')}>卸载驱动</button>
              <button type="button" disabled={busy} onClick={() => void discover()}>刷新状态</button>
            </>}
            {plugin.state === 'unloaded' && plugin.origin === 'builtin'
              && <button type="button" class="button-primary" disabled={blocked}
                onClick={() => action(plugin, target, 'load')}>加载驱动</button>}
          </div>
        </DialogDisclosure>;
      })}
    </div>}
    {doc && <div class="stack" aria-label="已发现驱动">
      <div class="section-head"><div><h3>已发现驱动</h3>
        <p class="muted">发现仅更新清单；选择加载后才会启用驱动。更新版本前先停止接单并卸载当前版本。</p></div></div>
      {doc.candidates.length === 0 && <p class="empty-state">没有发现可加载的扩展驱动。</p>}
      {doc.candidates.map((candidate, index) => {
        const { manifest } = candidate;
        const current = doc.plugins.find(plugin => plugin.id === manifest.id);
        const available = !current || current.state === 'unloaded';
        const target = 'drive-plugin-candidate-' + index;
        return <DialogDisclosure key={candidate.bundle + ':' + candidate.digest} id={target}
          title={manifest.name + ' · ' + manifest.version} className="section settings-section flat-section" {...disclosure(target)}
          label={<span class="setting-entry"><strong>{manifest.name}</strong>
            <small>{manifest.version} · {available ? '可加载' : '先卸载当前版本'}</small></span>}>
          <ReportViewer value={{ '驱动 ID': manifest.id, '版本': manifest.version, '安装包': candidate.bundle }} />
          {!available && <p class="muted">请先停止此驱动接单，等待在途操作完成并卸载，再加载所选版本。</p>}
          <LocalNotice id={target + '-message'} value={results[target] || { text: '' }} />
          <div class="toolbar">
            <button type="button" class="button-primary" disabled={blocked || !available}
              onClick={() => void change({
                target, id: manifest.id, name: manifest.name, revision: doc.revision, action: 'load',
                bundle: candidate.bundle, digest: candidate.digest,
              })}>加载此版本</button>
            {review?.target === target && <button type="button" disabled={busy}
              onClick={() => void discover()}>重新发现并核对</button>}
          </div>
        </DialogDisclosure>;
      })}
    </div>}
    {doc && doc.errors.length > 0 && <DialogDisclosure id="drivePluginDiscoveryErrors"
      title="未通过发现检查" className="section settings-section flat-section" {...disclosure('drivePluginDiscoveryErrors')}
      label={<span class="setting-entry"><strong>未通过发现检查</strong><small>{doc.errors.length} 个安装包</small></span>}>
      {doc.errors.map((item, index) => <div key={item.bundle + ':' + index} class="stack">
        <strong>{item.bundle}</strong><p class="muted">此安装包未通过发现检查，未加载。请核对安装内容后重新发现。</p>
      </div>)}
    </DialogDisclosure>}
    </section>
  </details>;
}
