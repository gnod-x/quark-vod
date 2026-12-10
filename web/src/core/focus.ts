let pendingReturn: (() => void) | null = null;

export function cancelFocusReturn(): void {
  pendingReturn?.();
}

function available(target: HTMLElement): boolean {
  if (!target.isConnected || target.matches(':disabled') || target.closest('[inert], [hidden]')) return false;
  for (let element: HTMLElement | null = target; element; element = element.parentElement) {
    if (element instanceof HTMLDialogElement && !element.open) return false;
    const style = getComputedStyle(element);
    if (style.display === 'none' || style.visibility === 'hidden') return false;
  }
  return true;
}

// A caller may release its busy state only after the dialog promise resolves.
// Wait briefly for that control, without taking focus back from a later action.
export function returnFocus(origin: HTMLElement | null, {
  source,
  fallback,
  isCurrent = () => true,
  defer = true,
}: {
  source: HTMLDialogElement;
  fallback?: () => HTMLElement | null;
  isCurrent?: () => boolean;
  defer?: boolean;
}): () => void {
  cancelFocusReturn();
  let frame = 0;
  let deadline: ReturnType<typeof setTimeout> | undefined;
  let observer: MutationObserver | null = null;
  let stopped = false;
  let focusing = false;
  const target = () => {
    if (origin && available(origin)) return origin;
    const alternative = fallback?.() || null;
    if (alternative && available(alternative)) return alternative;
    return defer && origin?.isConnected ? origin : alternative;
  };
  const stop = () => {
    if (stopped) return;
    stopped = true;
    cancelAnimationFrame(frame);
    if (deadline !== undefined) clearTimeout(deadline);
    observer?.disconnect();
    document.removeEventListener('pointerdown', stop, true);
    document.removeEventListener('keydown', stop, true);
    document.removeEventListener('focusin', focused, true);
    document.removeEventListener('visibilitychange', visibility);
    window.removeEventListener('blur', stop);
    if (pendingReturn === stop) pendingReturn = null;
  };
  const focused = (event: FocusEvent) => {
    if (focusing || event.target === document.body || event.target === document.documentElement) return;
    stop();
  };
  const visibility = () => { if (document.hidden) stop(); };
  const attempt = () => {
    const next = target();
    if (!isCurrent() || !next) { stop(); return; }
    // Returning into the remaining parent modal is valid; another modal must win.
    const blocked = [...document.querySelectorAll<HTMLDialogElement>('dialog[open]')]
      .some(dialog => dialog !== source && !dialog.contains(next));
    if (blocked) { stop(); return; }
    const active = document.activeElement;
    if (active === next) { stop(); return; }
    if (active instanceof HTMLElement && active !== document.body && active !== document.documentElement
      && !source.contains(active)) { stop(); return; }
    if (available(next)) {
      focusing = true;
      next.focus({ preventScroll: true });
      focusing = false;
      stop();
      return;
    }
    if (!defer) stop();
  };
  pendingReturn = stop;
  document.addEventListener('pointerdown', stop, true);
  document.addEventListener('keydown', stop, true);
  document.addEventListener('focusin', focused, true);
  document.addEventListener('visibilitychange', visibility);
  window.addEventListener('blur', stop);
  if (defer) {
    // Observe busy/visibility changes instead of polling at the display's refresh rate.
    // User input, a newer modal or the component lifecycle cancels this earlier.
    observer = new MutationObserver(attempt);
    observer.observe(document.documentElement, { subtree: true, childList: true, attributes: true,
      attributeFilter: ['disabled', 'hidden', 'inert', 'open', 'class', 'style'] });
    deadline = setTimeout(stop, 30000);
    frame = requestAnimationFrame(attempt);
  } else attempt();
  return stop;
}
