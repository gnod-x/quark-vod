import type { JSX } from 'preact';

const paths: Record<string, string> = {
  check: 'm5 12 4 4L19 6',
  info: 'M12 8h.01M12 11v6M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0Z',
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
  search: 'M11 4a7 7 0 1 0 0 14 7 7 0 0 0 0-14Zm10 17-4.35-4.35',
  chevron: 'm9 6 6 6-6 6',
  back: 'M15 6 9 12l6 6',
  refresh: 'M3 12a9 9 0 0 1 15.36-6.36L21 8M21 3v5h-5M21 12a9 9 0 0 1-15.36 6.36L3 16M3 21v-5h5',
  external: 'M14 4h6v6M10 14 20 4M19 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2h6',
  copy: 'M9 9h11v11H9zM5 15H4a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1h10a1 1 0 0 1 1 1v1',
  play: 'm7 5 12 7-12 7V5Z',
  film: 'M4 5h16v14H4zM8 5v14M16 5v14M4 9h4M4 15h4M16 9h4M16 15h4',
  tv: 'M3 7h18v12H3zM8 21h8M9 3l3 4 3-4',
};
export function Icon({ name, ...props }: { name: string } & JSX.SVGAttributes<SVGSVGElement>) {
  return <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75"
    strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" {...props}>
    <path d={paths[name] ?? paths.tasks} />
  </svg>;
}
