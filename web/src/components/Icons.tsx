import type { JSX } from 'preact';

const paths: Record<string, string> = {
  cinema: 'M3 5h18v14H3zM8 5v14m8-14v14M3 9h5m8 0h5M3 15h5m8 0h5',
  enhance: 'm14 4 6 6M4 20l9-9m-3-5 2-2 8 8-2 2-8-8ZM4 20l1-5 4 4-5 1Z',
  tasks: 'M8 5h12M8 12h12M8 19h12M3 5h1M3 12h1M3 19h1',
  storage: 'M4 4h16v6H4zM4 14h16v6H4zM7 7h.01M7 17h.01',
  settings: 'M4 6h16M4 12h16M4 18h16M8 3v6m8 0v6m-6 0v6',
  menu: 'M4 6h16M4 12h16M4 18h16',
  close: 'm6 6 12 12M18 6 6 18',
  lock: 'M5 10h14v11H5zM8 10V7a4 4 0 0 1 8 0v3m-4 4v3',
  warning: 'm12 3 10 18H2L12 3Zm0 6v5m0 3h.01',
  arrow: 'M5 12h14m-6-6 6 6-6 6',
  theme: 'M12 3a9 9 0 1 0 9 9 7 7 0 0 1-9-9Z',
};
export function Icon({ name, ...props }: { name: string } & JSX.SVGAttributes<SVGSVGElement>) {
  return <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75"
    strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" {...props}>
    <path d={paths[name] ?? paths.tasks} />
  </svg>;
}
