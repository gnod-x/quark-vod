import { useRef, useState } from 'preact/hooks';
import { api } from '../core/http';
import { connectSession, authenticated, connecting, disconnect, session } from '../state/session';
import { notify } from '../state/feedback';
import { Icon } from './Icons';

export function ConnectScreen() {
  const input = useRef<HTMLInputElement>(null);
  const [message, setMessage] = useState('');
  const connect = async (event: SubmitEvent) => {
    event.preventDefault();
    if (connecting.value) return;
    const token = input.current?.value ?? '';
    if (input.current) input.current.value = '';
    connectSession(token);
    connecting.value = true;
    setMessage('');
    const epoch = session.epoch;
    try {
      await api('/api/admin/overview');
      if (!session.isCurrent(epoch)) return;
      authenticated.value = true;
      notify('已连接管理台。', 'success');
    } catch (error) {
      if (!session.isCurrent(epoch)) return;
      disconnect();
      if (error instanceof Error && error.name !== 'AbortError') setMessage(error.message);
      input.current?.focus();
    } finally { if (session.isCurrent(epoch)) connecting.value = false; }
  };
  return <section id="connection" className="connect-panel" aria-labelledby="connectionTitle">
    <div className="connection-symbol"><Icon name="lock" /></div>
    <h1 id="connectionTitle">连接影视工作台</h1>
    <p>查找作品、核对维护范围，跟进每一次执行。</p>
    <form id="connect" onSubmit={(event) => void connect(event)}>
      <label htmlFor="token">管理员令牌</label>
      <input id="token" ref={input} type="password" autoComplete="off" spellcheck={false}
        required placeholder="输入管理员令牌" aria-describedby="connectionTokenHelp" />
      <button className="btn-primary" type="submit" disabled={connecting.value}>
        {connecting.value ? '正在连接…' : '连接工作台'}<Icon name="arrow" />
      </button>
    </form>
    <p id="connectionTokenHelp" className="help">令牌仅用于当前页面。刷新或退出后需重新连接。</p>
    {message && <p role="alert" className="notice error">{message}</p>}
  </section>;
}
