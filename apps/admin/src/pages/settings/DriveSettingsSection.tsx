import { useEffect, useRef, useState } from 'preact/hooks';
import { DrivePluginSection, type DrivePlugin, type PluginDocument } from './DrivePluginSection';
import { DialogDisclosure } from '../../components/DialogDisclosure';
import { useDirty, usePageScope } from '../../core/hooks';
import { confirmDialog } from '../../state/dialog';
import { LocalNotice, errorMessage, isAbort, type NoticeState } from './pageSupport';

interface Field {
  key: string;
  label: string;
  secret: boolean;
  help: string;
}
interface DriveView {
  id: string;
  name: string;
  enabled: boolean;
  values: Record<string, string>;
  secrets: Record<string, boolean>;
  fields: Field[];
}
interface DriveDocument {
  revision: number;
  drives: DriveView[];
}
interface RowProps {
  drive: DriveView;
  revision: number;
  saved: (document: DriveDocument) => void;
  dirty: (id: string, value: boolean) => void;
  locked: boolean;
  begin: () => boolean;
  end: () => void;
  plugin?: DrivePlugin;
  pluginsLoaded: boolean;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onOpenPlugin: () => void;
}
function checkedDocument(doc: DriveDocument) {
  if (!Number.isSafeInteger(doc?.revision) || doc.revision < 0 || !Array.isArray(doc.drives)) {
    throw new Error('网盘配置响应不完整，请重试。');
  }
  return doc;
}
function fieldGroups(fields: Field[]) {
  const groups = [
    { id: 'account', title: '账号与凭据', fields: [] as Field[] },
    { id: 'native', title: '原生点播目录', fields: [] as Field[] },
    { id: 'write', title: 'OpenList 写入映射', fields: [] as Field[] },
    { id: 'play', title: 'OpenList 播放映射', fields: [] as Field[] },
    { id: 'other', title: '其他接入参数', fields: [] as Field[] },
  ];
  for (const field of fields) {
    const group = field.secret || ['account_id', 'device_id', 'app_id'].includes(field.key) ? 'account'
      : ['root_id', 'drive_id'].includes(field.key) ? 'native'
        : ['write_mount', 'write_root'].includes(field.key) ? 'write'
          : ['play_mount', 'play_root'].includes(field.key) ? 'play' : 'other';
    groups.find(item => item.id === group)!.fields.push(field);
  }
  return groups.filter(group => group.fields.length > 0);
}
function DriveRow({
  drive, revision, saved, dirty, locked, begin, end, plugin, pluginsLoaded, open, onOpenChange, onOpenPlugin,
}: RowProps) {
  const { request } = usePageScope();
  const action = useRef(false);
  const touched = useRef(false);
  const received = useRef({ drive, revision });
  const [values, setValues] = useState<Record<string, string>>(drive.values);
  const [secrets, setSecrets] = useState<Record<string, string>>({});
  const [enabled, setEnabled] = useState(drive.enabled);
  const [clear, setClear] = useState<string[]>([]);
  const [baseline, setBaseline] = useState(JSON.stringify({ values: drive.values, enabled: drive.enabled }));
  const [busy, setBusy] = useState(false);
  const [phase, setPhase] = useState<'save' | 'test' | 'latest' | ''>('');
  const [draftRevision, setDraftRevision] = useState(revision);
  const [conflict, setConflict] = useState(false);
  const [latest, setLatest] = useState<DriveView | null>(null);
  const [notice, setNotice] = useState<NoticeState>({ text: '' });
  const [lastTest, setLastTest] = useState<{ ok: boolean; detail: string } | null>(null);
  const changed = JSON.stringify({ values, enabled }) !== baseline
    || Object.values(secrets).some(Boolean) || clear.length > 0;
  useEffect(() => { dirty(drive.id, changed); }, [changed]);
  useEffect(() => {
    // A draft owns the revision it was reviewed against. Updating another row
    // must not rebase unsaved values onto newer server data.
    if (received.current.drive === drive && received.current.revision === revision) return;
    received.current = { drive, revision };
    if (!touched.current && !action.current && !conflict) {
      setValues(drive.values);
      setEnabled(drive.enabled);
      setBaseline(JSON.stringify({ values: drive.values, enabled: drive.enabled }));
      setDraftRevision(revision);
      setLatest(null);
      setLastTest(null);
      setNotice({ text: '' });
    }
  }, [drive, revision]);
  function acquire() {
    if (action.current || !begin()) return false;
    action.current = true;
    setBusy(true);
    return true;
  }
  function release() {
    action.current = false;
    setBusy(false);
    setPhase('');
    end();
  }
  function update(field: Field, value: string) {
    touched.current = true;
    setLastTest(null);
    setNotice({ text: '' });
    if (field.secret) setSecrets(current => ({ ...current, [field.key]: value }));
    else setValues(current => ({ ...current, [field.key]: value }));
  }
  function removeCredential(key: string, checked: boolean) {
    touched.current = true;
    setLastTest(null);
    setNotice({ text: '' });
    setClear(current => checked ? [...current, key] : current.filter(value => value !== key));
  }
  async function save(event: Event) {
    event.preventDefault();
    if (conflict || !acquire()) return;
    setPhase('save');
    const body = { revision: draftRevision, enabled, values: { ...values, ...secrets }, clear_secrets: clear };
    setSecrets({});
    try {
      const doc = checkedDocument(await request<DriveDocument>('/api/admin/drives/' + drive.id, {
        method: 'PUT', body: JSON.stringify(body), sequenceKey: 'drive-save',
      }));
      const next = doc.drives.find(item => item.id === drive.id);
      if (!next) throw new Error('网盘设置响应不完整。');
      received.current = { drive: next, revision: doc.revision };
      touched.current = false;
      setDraftRevision(doc.revision);
      setValues(next.values);
      setEnabled(next.enabled);
      setBaseline(JSON.stringify({ values: next.values, enabled: next.enabled }));
      setClear([]);
      setLatest(null);
      setLastTest(null);
      saved(doc);
      setNotice({ text: '配置已保存。可执行只读检测；本次保存没有转存或删除文件。', tone: 'success' });
    } catch (error) {
      if (!isAbort(error)) {
        setConflict(typeof error === 'object' && error !== null && 'status' in error && error.status === 409);
        setNotice({
          text: errorMessage(error) + ' 非凭据输入已保留；新凭据已清空，重试时请重新填写。',
          tone: 'error',
        });
      }
    } finally {
      release();
    }
  }
  async function readLatest() {
    if (!acquire()) return;
    setPhase('latest');
    try {
      const doc = checkedDocument(await request<DriveDocument>('/api/admin/drives', { sequenceKey: 'drive-latest' }));
      const next = doc.drives.find(item => item.id === drive.id);
      if (!next) throw new Error('网盘设置响应不完整。');
      setLatest(next);
      setLastTest(null);
      setDraftRevision(doc.revision);
      setBaseline(JSON.stringify({ values: next.values, enabled: next.enabled }));
      setConflict(false);
      saved(doc);
      setNotice({
        text: '已读取最新版本 ' + doc.revision + '，本地草稿仍保留。请核对服务器当前值，人工合并后再保存；尚未提交任何修改。',
        tone: 'warning',
      });
    } catch (error) {
      if (!isAbort(error)) setNotice({ text: errorMessage(error) + ' 本地草稿仍保留。', tone: 'error' });
    } finally {
      release();
    }
  }
  async function test() {
    if (changed || conflict || !drive.enabled || plugin?.state !== 'active') return;
    if (!acquire()) return;
    setPhase('test');
    setNotice({ text: '正在只读核验账号与点播目录…' });
    try {
      const result = await request<{ ok: boolean; detail: string }>('/api/admin/drives/' + drive.id + '/test', {
        method: 'POST', sequenceKey: 'drive-test',
      });
      setLastTest(result);
      setNotice({ text: result.detail, tone: result.ok ? 'success' : 'warning' });
    } catch (error) {
      if (!isAbort(error)) {
        setLastTest(null);
        setNotice({ text: errorMessage(error), tone: 'error' });
      }
    } finally {
      release();
    }
  }
  const accountState = drive.enabled ? '账号已启用' : '账号未启用';
  const pluginState = plugin ? plugin.state === 'active' ? '驱动可接单'
    : plugin.state === 'draining' ? '驱动已停止接单' : '驱动已卸载'
    : pluginsLoaded ? '驱动未登记' : '驱动状态待读取';
  const feedback = busy ? phase === 'test' ? '正在只读检测…' : phase === 'latest' ? '正在读取最新配置…' : '正在保存…'
    : conflict ? '版本冲突，草稿已保留'
      : notice.tone === 'error' ? '操作未完成，打开查看原因'
        : changed ? '草稿待保存'
          : lastTest ? lastTest.ok ? '最近只读检测通过' : '最近只读检测未通过'
            : drive.enabled ? '已启用，尚未检测' : '';
  const testHelp = busy || locked ? '网盘配置操作正在进行，请等待完成。'
    : conflict ? '请先读取最新配置并核对保留的草稿，再保存和检测。'
      : changed ? '请先保存修改，再进行只读检测。'
        : !drive.enabled ? '请先启用并保存此网盘，再进行只读检测。'
          : !plugin ? '请先在高级驱动维护中读取并核对驱动状态。'
            : plugin.state !== 'active' ? '驱动尚未接收新操作，请在高级驱动维护中核对后再检测。'
              : '只读检测核验已保存的账号与原生目录，不转存或删除媒体；不代表 OpenList 映射或设备播放已验证。';
  return <DialogDisclosure id={'drive-' + drive.id} title={drive.name + '接入'} open={open} onOpenChange={onOpenChange}
    className="section settings-section flat-section"
    label={<span class="setting-entry drive-entry-summary"><strong>{drive.name}</strong>
      <small class="drive-entry-state">{accountState} · {pluginState}</small>
      {feedback && <small class="drive-entry-feedback" role="status">{feedback}</small>}</span>}>
    <form id={'drive-' + drive.id + '-form'} class="stack" onSubmit={save} aria-busy={busy}>
      <p class="muted">先在 OpenList 挂载同一账号，再填写网盘原生点播目录与对应的读写路径。切换账号后，旧任务会保留原绑定。</p>
      <LocalNotice id={'drive-' + drive.id + '-message'} value={notice} />
      <div class="drive-admission-status">
        <p class="muted">{accountState} · {pluginState}。账号启用与驱动接单须同时满足，才可执行网盘操作。</p>
        <button type="button" class="button-ghost" onClick={onOpenPlugin}>查看{drive.name}驱动状态</button>
      </div>
      <fieldset disabled={busy || locked} class="stack">
        <label class="check-label"><input type="checkbox" checked={enabled}
          onChange={event => { touched.current = true; setLastTest(null); setNotice({ text: '' }); setEnabled(event.currentTarget.checked); }} />启用此网盘</label>
        {latest && latest.enabled !== enabled && <small>服务器当前状态：{latest.enabled ? '已启用' : '未启用'}</small>}
        {fieldGroups(drive.fields).map(group => <fieldset key={group.id} class="drive-field-group stack">
          <legend class="drive-field-group-heading">{group.title}</legend>
          {group.id === 'native' && drive.id === 'baidu' && <p class="muted">百度填写网盘内已存在的绝对路径，例如 /点播；不要填写数字 fs_id 或 OpenList 挂载路径。</p>}
          <div class="form-grid">{group.fields.map(field => {
            const fieldId = 'drive-' + drive.id + '-' + field.key;
            const currentValueChanged = !field.secret && latest && (latest.values[field.key] || '') !== (values[field.key] || '');
            return <div key={field.key} class="drive-field stack">
              <div class="field">
                <label htmlFor={fieldId}>{field.label}</label>
                <input id={fieldId} type={field.secret ? 'password' : 'text'}
                  aria-describedby={fieldId + '-help' + (currentValueChanged ? ' ' + fieldId + '-current' : '')}
                  autoComplete={field.secret ? 'new-password' : 'off'}
                  value={field.secret ? secrets[field.key] || '' : values[field.key] || ''}
                  placeholder={field.secret && drive.secrets[field.key] ? '已配置；留空保留原凭据' : ''}
                  onInput={event => update(field, event.currentTarget.value)} />
                <small id={fieldId + '-help'} class="muted drive-field-help">{field.help}</small>
                {currentValueChanged && <small id={fieldId + '-current'} class="muted drive-field-help">服务器当前值：{latest.values[field.key] || '（空）'}</small>}
              </div>
              {field.secret && drive.secrets[field.key] && <label class="check-label">
                <input type="checkbox" checked={clear.includes(field.key)}
                  onChange={event => removeCredential(field.key, event.currentTarget.checked)} />移除此凭据
              </label>}
            </div>;
          })}</div>
        </fieldset>)}
      </fieldset>
      <div class="toolbar">
        <button type="submit" class="button-primary" disabled={busy || locked || conflict || !changed}>{'保存' + drive.name + '配置'}</button>
        <button type="button" disabled={busy || locked || conflict || changed || !drive.enabled || plugin?.state !== 'active'}
          aria-describedby={'drive-' + drive.id + '-test-help'} onClick={() => void test()}>只读检测</button>
        {conflict && <button type="button" disabled={busy || locked} onClick={() => void readLatest()}>读取最新配置并保留草稿</button>}
        {changed && <span role="status">有未保存的修改</span>}
      </div>
      <p id={'drive-' + drive.id + '-test-help'} class="muted drive-test-help">{testHelp}</p>
    </form>
  </DialogDisclosure>;
}

export function DriveSettingsSection() {
  const { request } = usePageScope();
  const action = useRef(false);
  const [doc, setDoc] = useState<DriveDocument | null>(null);
  const [dirty, setDirty] = useState<Record<string, boolean>>({});
  const [generation, setGeneration] = useState(0);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<NoticeState>({ text: '' });
  const [pluginDoc, setPluginDoc] = useState<PluginDocument | null>(null);
  const [activeDrive, setActiveDrive] = useState('');
  const [pluginTarget, setPluginTarget] = useState('');
  const hasDirty = Object.values(dirty).some(Boolean);
  useDirty('drive-settings', hasDirty || busy, 'configuration');
  function openPlugin(id: string) {
    setActiveDrive('');
    requestAnimationFrame(() => {
      const maintenance = document.getElementById('drivePluginMaintenance');
      if (maintenance instanceof HTMLDetailsElement) maintenance.open = true;
      setPluginTarget('drive-plugin-' + id);
    });
  }
  function openAccount(id: string) {
    setPluginTarget('');
    requestAnimationFrame(() => setActiveDrive(id));
  }
  function begin() {
    if (action.current) return false;
    action.current = true;
    setBusy(true);
    return true;
  }
  function end() {
    action.current = false;
    setBusy(false);
  }
  async function load(force = false) {
    if (!begin()) {
      setNotice({ text: '网盘配置操作仍在进行，请等待结果后重新读取。', tone: 'warning' });
      return;
    }
    try {
      if (force && hasDirty && !await confirmDialog({
        title: '重新读取网盘配置？', body: '本页未保存的网盘输入将被服务器配置替换。',
        confirmText: '放弃输入并重新读取', tone: 'normal',
      })) return;
      const next = checkedDocument(await request<DriveDocument>('/api/admin/drives', { sequenceKey: 'drive-settings' }));
      setDoc(next);
      setDirty({});
      setGeneration(current => current + 1);
      setNotice({ text: '' });
    } catch (error) {
      if (!isAbort(error)) setNotice({ text: errorMessage(error), tone: 'error' });
    } finally {
      end();
    }
  }
  useEffect(() => { void load(); }, []);
  return <section class="stack" aria-label="多网盘接入">
    <section id="driveAccounts" class="stack drive-accounts" aria-label="网盘账号" tabIndex={-1}>
    <div class="section-head"><div><h2>网盘账号</h2><p>各网盘独立配置账号、点播目录与 OpenList 映射。启用账号后可只读检测，凭据不会回显。</p></div>
      <button type="button" disabled={busy} onClick={() => void load(true)}>重新读取网盘配置</button></div>
    <LocalNotice id="driveSettingsMessage" value={notice} />
    {doc?.drives.map(drive => <DriveRow key={generation + '-' + drive.id} drive={drive} revision={doc.revision}
      saved={setDoc} dirty={(id, value) => setDirty(current => ({ ...current, [id]: value }))}
      locked={busy} begin={begin} end={end} plugin={pluginDoc?.plugins.find(plugin => plugin.id === drive.id)}
      pluginsLoaded={pluginDoc !== null} open={activeDrive === drive.id}
      onOpenChange={value => setActiveDrive(value ? drive.id : '')} onOpenPlugin={() => openPlugin(drive.id)} />)}
    </section>
    <DrivePluginSection onChanged={() => { void load(true); }} onDocumentChange={setPluginDoc}
      openTarget={pluginTarget} onOpenTargetChange={setPluginTarget}
      configurableIds={doc?.drives.map(drive => drive.id) || []} onConfigure={openAccount} />
  </section>;
}
