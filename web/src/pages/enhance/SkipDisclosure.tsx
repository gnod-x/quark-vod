import { useState } from 'preact/hooks';
import { usePageScope } from '../../core/hooks';
import { confirmDialog } from '../../state/dialog';
import { notify } from '../../state/feedback';
import ReportViewer from '../../components/ReportViewer';
import InlineNotice from '../../components/InlineNotice';
import { DialogDisclosure } from '../../components/DialogDisclosure';
import { errorText, type Work } from './types';
interface Rules { revision: string | number; rules?: unknown[]; intents?: unknown[] }
export default function SkipDisclosure({ work }: { work: Work | null }) {
  const { request } = usePageScope();
  const [data, setData] = useState<Rules | null>(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('展开后只读检查规则与写入意图。');
  const [failed, setFailed] = useState(false);
  async function load(): Promise<Rules | null> {
    setBusy(true); setFailed(false);
    try {
      const result = await request<Rules>('/api/admin/workbench/skip-rules', { sequenceKey: 'skip-list' });
      setData(result); setMessage('已读取规则版本 ' + result.revision + '。核实只读取插件投影，不重新发送写入。');
      return result;
    } catch (error) { const text = errorText(error); if (text) { setMessage(text); setFailed(true); } return null; }
    finally { setBusy(false); }
  }
  async function reconcile() {
    if (!work) { setMessage('请先选择需要核实的已登记作品。'); setFailed(true); return; }
    const target = work;
    const rules = data || await load();
    if (!rules) return;
    if (!await confirmDialog({ title: '核实此作品的未确认规则写入？', body: '只读取插件当前投影，完整确认后才更新本地规则版本；不会再次发送写入或回滚修改。', details: [{ label: '作品', value: target.title }, { label: '规则版本', value: String(rules.revision) }], confirmText: '只读核实' })) return;
    setBusy(true); setFailed(false);
    try {
      await request<unknown>('/api/admin/workbench/skip-rules/reconcile', { method: 'POST', sequenceKey: 'skip-reconcile', body: JSON.stringify({ work_key: target.key, revision: rules.revision }) });
      await load(); setMessage('插件投影已完整确认，没有重新发送写入。'); notify('所选作品的规则投影已核实。', 'success');
    } catch (error) { const text = errorText(error); if (text) { setMessage(text + ' 未确认意图仍受保护，请在插件侧核实。'); setFailed(true); } }
    finally { setBusy(false); }
  }
return <DialogDisclosure id="skipDisclosure" title="片头片尾规则与未确认写入"
  className="maintenance-disclosure" onOpen={() => { if (!data && !busy) void load(); }}>
  <p class="muted">查询为只读。核实仅检查所选作品的插件当前投影，不会重新提交写入。</p><div id="skipMessage">
    <InlineNotice message={message} tone={failed ? 'error' : undefined} /></div><div class="toolbar disclosure-actions"><button id="skipRefresh" type="button" class="button-secondary" disabled={busy} onClick={() => void load()}>刷新规则</button>
    <button id="skipReconcile" type="button" class="button-secondary" disabled={busy || !work} title={!work ? '请先选择已登记作品' : undefined} onClick={() => void reconcile()}>核实所选作品未确认写入</button></div><div id="skipReport">{data && <ReportViewer value={data} />}</div>
  </DialogDisclosure>;
}
