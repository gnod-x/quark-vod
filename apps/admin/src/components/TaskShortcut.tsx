import { useLayoutEffect, useRef, useState } from 'preact/hooks';
import { state } from '../core/model';
import type { RetainedTask } from '../pages/cinema/types';
import { taskDestination } from '../state/cinemaHistory';
import { visitCinema } from '../state/router';
import { Icon } from './Icons';

export function TaskShortcut({ task }: { task: RetainedTask }) {
  const [open, setOpen] = useState(false);
  const root = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const { job, work } = task;
  const status = job.data?.state === 'ready' ? '播放就绪' : state(job.data?.state || 'queued');
  const episode = work.episode ? `第 ${work.episode} 集 · ` : '';

  useLayoutEffect(() => {
    if (!open) return;
    const dismissOutside = (event: Event) => {
      const target = event.target;
      if (target instanceof Element && !root.current?.contains(target) && !target.closest('dialog')) {
        setOpen(false);
      }
    };
    document.addEventListener('pointerdown', dismissOutside);
    document.addEventListener('focusin', dismissOutside);
    return () => {
      document.removeEventListener('pointerdown', dismissOutside);
      document.removeEventListener('focusin', dismissOutside);
    };
  }, [open]);

  const collapse = () => {
    setOpen(false);
    trigger.current?.focus({ preventScroll: true });
  };

  const resume = () => visitCinema(taskDestination(task));

  return <div id="dock" className="task-shortcut" ref={root}
    onKeyDown={event => {
      if (open && event.key === 'Escape') {
        event.preventDefault();
        collapse();
      }
    }}>
    <button ref={trigger} type="button" className="topbar-tool dock-expand"
      aria-label={`点播任务，${job.title}，离开时${status}`} title={`点播任务 · ${job.title}`}
      aria-expanded={open} aria-controls="dockDetails"
      onClick={() => setOpen(!open)}>
      <Icon name="play" /><span>点播任务</span>
    </button>
    <div id="dockDetails" className="dock-details" hidden={!open}>
      <div className="dock-copy">
        <strong className="activity-title">{job.title}</strong>
        <small className="activity-state">{episode}离开时 · {status}</small>
      </div>
      <button type="button" className="button-primary dock-primary" onClick={() => void resume()}>返回任务</button>
      <button type="button" className="icon-button dock-close" aria-label="收起点播任务" onClick={collapse}>
        <Icon name="close" />
      </button>
    </div>
  </div>;
}
