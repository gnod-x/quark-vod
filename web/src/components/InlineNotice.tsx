import type { ComponentChildren } from 'preact';

export function InlineNotice({ message, tone = 'info', children }: {
  message?: string; tone?: string; children?: ComponentChildren;
}) {
  if (!message && !children) return null;
  return <div className={'inline-notice notice ' + tone} role={tone === 'error' ? 'alert' : 'status'}>
    {message}{children}
  </div>;
}
export default InlineNotice;
