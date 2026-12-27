import { number } from '../core/format';

export function CalibratedGauge({ value, max = 100, marks = [], label = '当前水位' }: {
  value: number; max?: number; marks?: Array<{ value: number; label: string }>; label?: string;
}) {
  const limit = max > 0 ? max : 100;
  const amount = Math.max(0, Math.min(limit, Number.isFinite(value) ? value : 0));
  const x = (point: number) => (1 + Math.max(0, Math.min(1, point / limit)) * 98) + '%';
  return <div className="calibrated-gauge" role="meter" aria-label={label}
    aria-valuemin={0} aria-valuemax={limit} aria-valuenow={amount}>
    <div className="gauge-heading"><span>{label}</span><strong>{number(amount)} / {number(limit)}</strong></div>
    <svg width="100%" height="56" aria-hidden="true">
      <line className="gauge-track" x1="1%" x2="99%" y1="12" y2="12" />
      <line className="gauge-fill" x1="1%" x2={x(amount)} y1="12" y2="12" />
      {Array.from({ length: 21 }, (_, i) => <line key={i} className="gauge-minor-mark"
        x1={x(i * limit / 20)} x2={x(i * limit / 20)} y1="7" y2={i % 5 ? '17' : '21'} />)}
      {marks.map((mark, index) => <g key={mark.value} className="gauge-mark">
        <line x1={x(mark.value)} x2={x(mark.value)} y1="4" y2="25" />
        <text x={x(mark.value)} y="48"
          textAnchor={index === 0 ? 'end' : index === marks.length - 1 ? 'start' : 'middle'}>{mark.label}</text>
      </g>)}
    </svg>
  </div>;
}
export default CalibratedGauge;
