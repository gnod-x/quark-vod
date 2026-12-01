import { useRef, useState } from 'preact/hooks';
import { BASE } from '../core/base';
import { friendly } from '../core/errors';
import { api } from '../core/http';
import { navigate } from '../state/router';
import { connectSession, authenticated, connecting, disconnect, health, session } from '../state/session';
import { notify } from '../state/feedback';
import { Icon } from './Icons';

function randomTokenHex(byteLength = 16): string {
  const bytes = new Uint8Array(byteLength);
  globalThis.crypto.getRandomValues(bytes);
  return [...bytes].map((b) => b.toString(16).padStart(2, '0')).join('');
}

export function ConnectScreen() {
  const input = useRef<HTMLInputElement>(null);
  const confirmInput = useRef<HTMLInputElement>(null);
  const [message, setMessage] = useState('');
  const [generated, setGenerated] = useState('');
  const [copyStatus, setCopyStatus] = useState('');
  const setupMode = health.value.needsSetup;

  const generate = () => {
    const token = randomTokenHex(16);
    setGenerated(token);
    setCopyStatus('');
    setMessage('');
    if (input.current) input.current.value = token;
    if (confirmInput.current) confirmInput.current.value = token;
  };

  const copyGenerated = async () => {
    if (!generated) return;
    try {
      await navigator.clipboard?.writeText(generated);
      setCopyStatus('已复制到剪贴板，请妥善保存。');
    } catch {
      setCopyStatus('请手动全选上方令牌复制保存。');
    }
  };

  const submit = async (event: SubmitEvent) => {
    event.preventDefault();
    if (connecting.value) return;
    const token = (input.current?.value ?? '').trim();
    const confirmToken = (confirmInput.current?.value ?? '').trim();
    if (input.current) input.current.value = '';
    if (confirmInput.current) confirmInput.current.value = '';
    setGenerated('');
    setCopyStatus('');

    if (setupMode) {
      if (token.length < 16 || token.length > 256 || /\s/.test(token)) {
        setMessage('管理员令牌需为 16 至 256 位字符，且不能包含空格或换行。');
        input.current?.focus();
        return;
      }
      if (token !== confirmToken) {
        setMessage('两次输入的管理员令牌不一致，请重新填写或一键生成。');
        input.current?.focus();
        return;
      }
      connecting.value = true;
      setMessage('');
      const setupEpoch = session.epoch;
      try {
        const resp = await fetch(BASE + '/api/setup/admin-token', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ token }),
          cache: 'no-store',
          credentials: 'same-origin',
        });
        const data = await resp.json().catch(() => null);
        if (!resp.ok) {
          const errObj = data as { code?: string; error?: string } | null;
          if (errObj?.code === 'admin_already_configured' || errObj?.error === 'admin_already_configured') {
            health.value = { ...health.value, needsSetup: false };
          }
          setMessage(friendly(data, resp.status));
          return;
        }
        health.value = { ...health.value, needsSetup: false };
      } catch {
        if (!session.isCurrent(setupEpoch)) return;
        setMessage('无法连接点播服务完成初始化，请检查服务是否启动。');
        return;
      } finally {
        if (session.isCurrent(setupEpoch)) connecting.value = false;
      }
    }

    connectSession(token);
    connecting.value = true;
    setMessage('');
    const epoch = session.epoch;
    try {
      await api('/api/admin/overview');
      if (!session.isCurrent(epoch)) return;
      authenticated.value = true;
      if (setupMode) {
        void navigate('#configuration');
        notify('管理员令牌已初始化，请在下方完成基础连接配置。', 'success');
      } else {
        notify('已连接管理台。', 'success');
      }
    } catch (error) {
      if (!session.isCurrent(epoch)) return;
      disconnect();
      if (error instanceof Error && error.name !== 'AbortError') setMessage(error.message);
      input.current?.focus();
    } finally { if (session.isCurrent(epoch)) connecting.value = false; }
  };

  return <section id="connection" className="connect-panel" aria-labelledby="connectionTitle">
    <div className="connect-brand">
      <span className="brand-mark" aria-hidden="true"><i /><i /><i /></span>
      <span>Quark VOD 影视工作台</span>
    </div>
    <div className="connection-symbol"><Icon name="lock" /></div>
    <h1 id="connectionTitle">{setupMode ? '首次部署初始化' : '连接管理工作台'}</h1>
    <p>{setupMode ? '尚未设置管理员令牌。创建后将写入服务端私密文件并立即锁定此入口，随后可在管理台配置全部必需项。' : '查找作品、核对维护范围，跟进每一次执行。'}</p>
    <form id="connect" onSubmit={(event) => void submit(event)}>
      <label htmlFor="token">{setupMode ? '设置管理员令牌（至少 16 位）' : '管理员令牌'}</label>
      <input id="token" ref={input} type="password" autoComplete="off" spellcheck={false}
        required minLength={setupMode ? 16 : undefined}
        placeholder={setupMode ? '输入或点击下方生成强令牌' : '输入管理员令牌'}
        aria-describedby="connectionTokenHelp" />
      {setupMode && <>
        <label htmlFor="tokenConfirm">确认管理员令牌</label>
        <input id="tokenConfirm" ref={confirmInput} type="password" autoComplete="off" spellcheck={false}
          required minLength={16} placeholder="再次输入确认" />
      </>}
      <button className="btn-primary" type="submit" disabled={connecting.value}>
        {connecting.value
          ? (setupMode ? '正在初始化…' : '正在连接…')
          : (setupMode ? '保存令牌并进入配置' : '连接工作台')}
        <Icon name="arrow" />
      </button>
    </form>
    {setupMode && <div className="stack">
      <div className="toolbar">
        <button id="setupGenerateToken" type="button" className="button-secondary"
          disabled={connecting.value} onClick={generate}>生成 32 位随机强令牌</button>
        {generated && <button id="setupCopyToken" type="button" className="button-secondary"
          onClick={() => void copyGenerated()}>复制令牌</button>}
      </div>
      {generated && <p id="setupGeneratedToken" className="notice">
        本次生成的令牌（仅展示这一次，请保存备用）：<code>{generated}</code>
      </p>}
      {copyStatus && <p className="help">{copyStatus}</p>}
    </div>}
    <p id="connectionTokenHelp" className="help">令牌仅用于当前页面，刷新或退出后需重新输入。</p>
    {message && <p role="alert" className="notice error">{message}</p>}
  </section>;
}
