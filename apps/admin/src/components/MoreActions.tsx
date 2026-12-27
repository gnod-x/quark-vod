import type { ComponentChildren } from 'preact';

export function MoreActions({ children, label = '更多操作' }: {
  children: ComponentChildren; label?: string;
}) {
  return <details class="record-more">
    <summary aria-label={label}>更多</summary>
    <div class="record-more-actions">{children}</div>
  </details>;
}
