import { useRef, useState } from 'preact/hooks';
import { BASE } from '../core/base';
import { friendly } from '../core/errors';
import { api } from '../core/http';
import { navigate } from '../state/router';
import {
  authenticated,
  connectCookieSession,
  connecting,
  disconnect,
  health,
  loggingOut,
  session,
} from '../state/session';
import { notify } from '../state/feedback';
import { BrandMark, Icon } from './Icons';

function randomTokenHex(byteLength = 16): string {
  const bytes = new Uint8Array(byteLength);
  globalThis.crypto.getRandomValues(bytes);
  return [...bytes].map((b) => b.toString(16).padStart(2, '0')).join('');
}

function validHeaderToken(token: string): boolean {
  return token.length > 0 && /^[\x21-\x7e]+$/.test(token);
}

function validAdminToken(token: string): boolean {
  return token.length >= 16 && token.length <= 256 && validHeaderToken(token);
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
      if (!navigator.clipboard?.writeText) {
        setCopyStatus('当前浏览器无法自动复制，请手动全选上方令牌并保存。');
        return;
      }
      await navigator.clipboard.writeText(generated);
      setCopyStatus('已复制到剪贴板，请妥善保存。');
    } catch {
      setCopyStatus('请手动全选上方令牌复制保存。');
    }
  };

  const submit = async (event: SubmitEvent) => {
    event.preventDefault();
    if (connecting.value || loggingOut.value) return;
    const token = (input.current?.value ?? '').trim();
    const confirmToken = (confirmInput.current?.value ?? '').trim();
    if (input.current) input.current.value = '';
    if (confirmInput.current) confirmInput.current.value = '';
    setGenerated('');
    setCopyStatus('');

    if (setupMode) {
      if (!validAdminToken(token)) {
        setMessage('管理员令牌需为 16 至 256 个可见 ASCII 字符，且不能包含空格。');
        input.current?.focus();
        return;
      }
      if (token !== confirmToken) {
        setMessage('两次输入的管理员令牌不一致，请重新填写或一键生成。');
        input.current?.focus();
        return;
      }
    }

    connecting.value = true;
    setMessage('');
    let epoch = session.epoch;
    try {
      if (setupMode) {
        const response = await fetch(BASE + '/api/setup/admin-token', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ token }),
          cache: 'no-store',
          credentials: 'same-origin',
        });
        const data = await response.json().catch(() => null);
        if (!response.ok) {
          const errorData = data as { code?: string; error?: string } | null;
          if (errorData?.code === 'admin_already_configured' || errorData?.error === 'admin_already_configured') {
            health.value = { ...health.value, needsSetup: false };
          }
          setMessage(friendly(data, response.status));
          input.current?.focus();
          return;
        }
        health.value = { ...health.value, needsSetup: false };
      } else {
        if (!validHeaderToken(token)) {
          setMessage('管理员令牌需为可放入 HTTP Header 的可见 ASCII 字符。');
          input.current?.focus();
          return;
        }
        const response = await fetch(BASE + '/api/session/login', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ token }),
          cache: 'no-store',
          credentials: 'same-origin',
        });
        const data = await response.json().catch(() => null);
        if (!response.ok) {
          setMessage(friendly(data, response.status));
          input.current?.focus();
          return;
        }
      }

      if (!session.isCurrent(epoch)) return;
      connectCookieSession();
      epoch = session.epoch;
      await api('/api/admin/overview');
      if (!session.isCurrent(epoch)) return;
      authenticated.value = true;
      if (setupMode) {
        void navigate('#configuration');
        notify('管理员令牌已初始化，请在下方完成基础连接配置。', 'success');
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
      <BrandMark />
      <span>夸克点播 <small>影视工作台</small></span>
    </div>
    <header className="connect-intro">
      <div className="connection-symbol"><Icon name="lock" /></div>
      <h1 id="connectionTitle">{setupMode ? '开启你的影视工作台' : '连接影视工作台'}</h1>
      <p>{setupMode ? '先创建并保存管理员令牌。进入工作台后，连接 OpenList 和网盘，再配置影院搜片。' : '从一部想看的作品开始。输入管理员令牌，继续管理你的影院。'}</p>
    </header>
    {setupMode && <ol className="connect-steps" aria-label="首次部署步骤">
      <li aria-current="step">创建令牌</li><li>连接服务</li><li>配置影院</li>
    </ol>}
    <form id="connect" onSubmit={(event) => void submit(event)}>
      <label htmlFor="token">{setupMode ? '设置管理员令牌（至少 16 位）' : '管理员令牌'}</label>
      <input id="token" name="password" ref={input} type="password"
        autoComplete={setupMode ? 'new-password' : 'current' + '-password'} spellcheck={false}
        required minLength={setupMode ? 16 : undefined} maxLength={setupMode ? 256 : undefined}
        pattern={setupMode ? '[!-~]{16,256}' : undefined}
        placeholder={setupMode ? '输入或点击下方生成强令牌' : '输入管理员令牌'}
        aria-describedby="connectionTokenHelp" />
      {setupMode && <>
        <label htmlFor="tokenConfirm">确认管理员令牌</label>
        <input id="tokenConfirm" ref={confirmInput} type="password" autoComplete="off" spellcheck={false}
          required minLength={16} maxLength={256} pattern="[!-~]{16,256}" placeholder="再次输入确认" />
      </>}
      <button className="button-primary" type="submit"
        disabled={connecting.value || loggingOut.value} aria-busy={connecting.value || loggingOut.value}>
        {loggingOut.value ? '正在退出…' : connecting.value
          ? (setupMode ? '正在初始化…' : '正在连接…')
          : (setupMode ? '保存令牌并进入配置' : '连接工作台')}
        <Icon name="arrow" />
      </button>
    </form>
    {setupMode && <div className="stack connect-setup">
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
    <p id="connectionTokenHelp" className="help connect-privacy">
      <Icon name="lock" />登录状态由此浏览器的安全 Cookie 记住，连续 30 天没有管理操作后需重新输入令牌。
    </p>
    {message && <p role="alert" className="notice error">{message}</p>}
  </section>;
}
