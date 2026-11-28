/** The only sanitizer for text rendered from diagnostics and upstream reports. */
export function redactText(value: unknown, fallback = '—') {
  return String(value == null ? fallback : value)
    .replace(/https?:\/\/[^\s"'<>]+/gi, '[地址已隐藏]')
    .replace(/(?:Bearer\s+|__puus=|__pus=)[^\s,;]+/gi, '[凭据已隐藏]');
}
export const cleanText = (value: unknown) => redactText(value, '');
export const safeText = redactText;
export function date(value: unknown) {
  if (!value) return '尚未安排';
  const parsed = new Date(typeof value === 'number' ? value * 1000 : String(value));
  return Number.isNaN(parsed.getTime())
    ? redactText(value)
    : parsed.toLocaleString('zh-CN', {
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
        hour12: false,
      });
}
export const formatTime = date;
export function number(value: unknown, digits = 1) {
  const numeric = Number(value);
  return Number.isFinite(numeric)
    ? numeric.toLocaleString('zh-CN', { maximumFractionDigits: digits })
    : '—';
}
export function bytes(value: unknown) {
  const numeric = Number(value);
  if (!Number.isFinite(numeric)) return '—';
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
  const exponent =
    numeric > 0
      ? Math.min(4, Math.floor(Math.log(numeric) / Math.log(1024)))
      : 0;
  return (
    number(numeric / 1024 ** exponent, exponent ? 1 : 0) + ' ' + units[exponent]
  );
}
export function remaining(value: unknown) {
  const seconds = Number(value) - Date.now() / 1000;
  if (!Number.isFinite(seconds)) return '待确认';
  if (seconds <= 0) return '已到期，等待安全检查';
  return seconds < 86400
    ? Math.ceil(seconds / 3600) + ' 小时'
    : Math.ceil(seconds / 86400) + ' 天';
}
const cronBounds = [
  [0, 59],
  [0, 23],
  [1, 31],
  [1, 12],
  [0, 7],
];
function validCronField(field: string, [minimum, maximum]: number[]) {
  return field.split(',').every((part) => {
    const match = part.match(/^(\*|\d{1,2}(?:-\d{1,2})?)(?:\/(\d{1,2}))?$/);
    if (
      !match ||
      (match[2] &&
        (!Number(match[2]) || Number(match[2]) > maximum - minimum + 1))
    )
      return false;
    if (match[1] === '*') return true;
    const range = match[1].split('-').map(Number);
    return (
      range.every((n) => n >= minimum && n <= maximum) &&
      (range.length === 1 || range[0] <= range[1])
    );
  });
}
export function validateCron(value: unknown) {
  if (String(value).length > 120) return false;
  const fields = String(value).trim().split(/\s+/);
  return (
    fields.length === 5 &&
    fields.every((field, index) => validCronField(field, cronBounds[index]))
  );
}
export function describeCron(value: string) {
  if (!validateCron(value))
    return '格式无效：使用五段 cron（分 时 日 月 星期）';
  const [minute, hour, day, month, weekday] = String(value).trim().split(/\s+/);
  if (value.trim() === '* * * * *') return '每分钟';
  if (
    /^\*\/\d+$/.test(minute) &&
    [hour, day, month, weekday].every((v) => v === '*')
  )
    return '每 ' + minute.slice(2) + ' 分钟';
  const time =
    /^\d+$/.test(minute) && /^\d+(?:,\d+)*$/.test(hour)
      ? hour
          .split(',')
          .map((h) => h.padStart(2, '0') + ':' + minute.padStart(2, '0'))
          .join('、')
      : '';
  if (time && day === '*' && month === '*' && weekday === '*')
    return '每天 ' + time;
  if (time && day === '*' && month === '*' && /^\d$/.test(weekday))
    return (
      '每周' +
      ['日', '一', '二', '三', '四', '五', '六', '日'][Number(weekday)] +
      ' ' +
      time
    );
  if (time && /^\d+$/.test(day) && month === '*' && weekday === '*')
    return '每月 ' + day + ' 日 ' + time;
  return (
    '按时间表 ' +
    value.trim() +
    (day !== '*' && weekday !== '*' ? '（日期或星期任一匹配即执行）' : '')
  );
}
