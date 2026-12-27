export const staleSession = (): DOMException =>
  new DOMException('会话或页面已更新', 'AbortError');

export function createSequence() {
  let value = 0;
  let controller = new AbortController();
  return {
    next() {
      controller.abort();
      controller = new AbortController();
      const id = ++value;
      const signal = controller.signal;
      return { id, signal, current: () => id === value && !signal.aborted };
    },
    invalidate() { value++; controller.abort(); },
    isCurrent(id: number) { return id === value && !controller.signal.aborted; },
  };
}

export function combineSignals(signals: Array<AbortSignal | null | undefined>) {
  const controller = new AbortController();
  for (const signal of signals) {
    if (!signal) continue;
    if (signal.aborted) controller.abort();
    else signal.addEventListener('abort', () => controller.abort(), {
      once: true, signal: controller.signal,
    });
  }
  return controller;
}
