export const BASE = typeof location === 'undefined' ? '' : location.pathname
  .replace(/\/admin(?:\.html)?\/?$/, '').replace(/\/$/, '');

export function sameOriginPath(path: string): string {
  const url = new URL(path, location.origin + BASE + '/');
  if (url.origin !== location.origin || !url.pathname.startsWith(BASE + '/')) {
    throw new Error('该入口不属于当前同源服务。');
  }
  return url.pathname + url.search + url.hash;
}
