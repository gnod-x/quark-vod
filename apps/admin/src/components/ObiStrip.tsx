import type { ComponentChildren } from 'preact';

export interface ObiStripProps {
  items: Array<{ label: string; value: ComponentChildren; tone?: string }>;
  tone?: string;
}
export function ObiStrip({ items, tone = 'normal' }: ObiStripProps) {
  return <dl className={'obi-strip tone-' + tone}>
    {items.map((item) => <div key={item.label} className={item.tone ? 'tone-' + item.tone : undefined}>
      <dt>{item.label}</dt><dd>{item.value}</dd>
    </div>)}
  </dl>;
}
export default ObiStrip;
