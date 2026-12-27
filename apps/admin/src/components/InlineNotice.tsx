import type { ComponentChildren } from 'preact';
import { Icon } from './Icons';

export function InlineNotice({ message, tone = 'info', children }: {
  message?: string; tone?: string; children?: ComponentChildren;
}) {
  if (!message && !children) return null;
  return <div className={'inline-notice notice ' + tone} role={tone === 'error' ? 'alert' : 'status'} aria-atomic="true">
    <Icon name={tone === 'error' || tone === 'warning' ? 'warning' : tone === 'success' ? 'check' : 'info'} />
    <div className="notice-content">{message}{children}</div>
  </div>;
}
export default InlineNotice;
