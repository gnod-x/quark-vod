import { useEffect, useState } from 'preact/hooks';
import { DrivePluginSection } from './DrivePluginSection';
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
}
function DriveRow({ drive, revision, saved, dirty }: RowProps) {
  const { request } = usePageScope();
  const [values, setValues] = useState<Record<string, string>>(drive.values);
  const [secrets, setSecrets] = useState<Record<string, string>>({});
  const [enabled, setEnabled] = useState(drive.enabled);
  const [clear, setClear] = useState<string[]>([]);
  const [baseline, setBaseline] = useState(JSON.stringify({ values: drive.values, enabled: drive.enabled }));
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<NoticeState>({ text: '' });
  const changed = JSON.stringify({ values, enabled }) !== baseline
    || Object.values(secrets).some(Boolean) || clear.length > 0;
  useEffect(() => { dirty(drive.id, changed); }, [changed]);
  function update(field: Field, value: string) {
    if (field.secret) setSecrets(current => ({ ...current, [field.key]: value }));
    else setValues(current => ({ ...current, [field.key]: value }));
  }
  function removeCredential(key: string, checked: boolean) {
    setClear(current => checked ? [...current, key] : current.filter(value => value !== key));
  }
  async function save(event: Event) {
    event.preventDefault();
    if (busy) return;
    const body = { revision, enabled, values: { ...values, ...secrets }, clear_secrets: clear };
    setSecrets({});
    setBusy(true);
    try {
      const doc = await request<DriveDocument>('/api/admin/drives/' + drive.id, {
        method: 'PUT', body: JSON.stringify(body), sequenceKey: 'drive-save',
      });
      const next = doc.drives.find(item => item.id === drive.id);
      if (!next) throw new Error('网盘设置响应不完整。');
      setValues(next.values);
      setEnabled(next.enabled);
      setBaseline(JSON.stringify({ values: next.values, enabled: next.enabled }));
      setClear([]);
      saved(doc);
      setNotice({ text: '配置已保存。可执行只读检测；本次保存没有转存或删除文件。', tone: 'success' });
    } catch (error) {
      if (!isAbort(error)) setNotice({
        text: errorMessage(error) + ' 非凭据输入已保留；新凭据已清空，重试时请重新填写。', tone: 'error',
      });
    } finally {
      setBusy(false);
    }
  }
  async function test() {
    setBusy(true);
    setNotice({ text: '正在只读核验账号与点播目录…' });
    try {
      const result = await request<{ ok: boolean; detail: string }>('/api/admin/drives/' + drive.id + '/test', {
        method: 'POST', sequenceKey: 'drive-test',
      });
      setNotice({ text: result.detail, tone: result.ok ? 'success' : 'warning' });
    } catch (error) {
      if (!isAbort(error)) setNotice({ text: errorMessage(error), tone: 'error' });
    } finally {
      setBusy(false);
    }
  }
  return <DialogDisclosure id={'drive-' + drive.id} title={drive.name + '接入'}
    className="section settings-section flat-section"
    label={<span class="setting-entry"><strong>{drive.name}</strong><small>{drive.enabled ? '已启用' : '未启用'}</small></span>}>
    <form id={'drive-' + drive.id + '-form'} class="stack" onSubmit={save} aria-busy={busy}>
      <p class="muted">先在 OpenList 挂载同一账号，填写已有点播目录的 ID 与对应路径。切换账号后，旧任务会保留原绑定。</p>
      <fieldset disabled={busy} class="stack">
        <label class="check-label"><input type="checkbox" checked={enabled}
          onChange={event => setEnabled(event.currentTarget.checked)} />启用此网盘</label>
        <div class="form-grid">{drive.fields.map(field => <div key={field.key} class="stack">
          <label class="field">{field.label}
            <input id={'drive-' + drive.id + '-' + field.key} type={field.secret ? 'password' : 'text'}
              autoComplete={field.secret ? 'new-password' : 'off'}
              value={field.secret ? secrets[field.key] || '' : values[field.key] || ''}
              placeholder={field.secret && drive.secrets[field.key] ? '已配置；留空保留原凭据' : ''}
              onInput={event => update(field, event.currentTarget.value)} />
            <small>{field.help}</small>
          </label>
          {field.secret && drive.secrets[field.key] && <label class="check-label">
            <input type="checkbox" checked={clear.includes(field.key)}
              onChange={event => removeCredential(field.key, event.currentTarget.checked)} />移除此凭据
          </label>}
        </div>)}</div>
      </fieldset>
      <LocalNotice id={'drive-' + drive.id + '-message'} value={notice} />
      <div class="toolbar">
        <button type="submit" class="button-primary" disabled={busy || !changed}>{'保存' + drive.name + '配置'}</button>
        <button type="button" disabled={busy || changed || !drive.enabled} onClick={() => void test()}>只读检测</button>
        {changed && <span role="status">有未保存的修改</span>}
      </div>
    </form>
  </DialogDisclosure>;
}

export function DriveSettingsSection() {
  const { request } = usePageScope();
  const [doc, setDoc] = useState<DriveDocument | null>(null);
  const [dirty, setDirty] = useState<Record<string, boolean>>({});
  const [generation, setGeneration] = useState(0);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<NoticeState>({ text: '' });
  const hasDirty = Object.values(dirty).some(Boolean);
  useDirty('drive-settings', hasDirty);
  async function load(force = false) {
    if (busy) return;
    if (force && hasDirty && !await confirmDialog({
      title: '重新读取网盘配置？', body: '本页未保存的网盘输入将被服务器配置替换。',
      confirmText: '放弃输入并重新读取', tone: 'normal',
    })) return;
    setBusy(true);
    try {
      const next = await request<DriveDocument>('/api/admin/drives', { sequenceKey: 'drive-settings' });
      if (!Array.isArray(next?.drives)) throw new Error('网盘配置响应不完整，请重试。');
      setDoc(next);
      setDirty({});
      setGeneration(current => current + 1);
      setNotice({ text: '' });
    } catch (error) {
      if (!isAbort(error)) setNotice({ text: errorMessage(error), tone: 'error' });
    } finally {
      setBusy(false);
    }
  }
  useEffect(() => { void load(); }, []);
  return <section class="stack" aria-label="多网盘接入">
    <DrivePluginSection onChanged={() => { void load(true); }} />
    <div class="section-head"><div><h2>其他网盘</h2><p>各网盘独立授权、挂载与启用，凭据不会回显。</p></div>
      <button type="button" disabled={busy} onClick={() => void load(true)}>重新读取网盘配置</button></div>
    <LocalNotice id="driveSettingsMessage" value={notice} />
    {doc?.drives.map(drive => <DriveRow key={generation + '-' + drive.id} drive={drive} revision={doc.revision}
      saved={setDoc} dirty={(id, value) => setDirty(current => ({ ...current, [id]: value }))} />)}
  </section>;
}
