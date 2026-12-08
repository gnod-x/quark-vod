import type { ComponentChildren } from 'preact';
import { useLayoutEffect, useRef } from 'preact/hooks';
import { Icon } from './Icons';

export function BusinessDialog({ id, titleId, title, closeId, onClose, children, returnFocus, fallbackFocus, open = true }: {
  id: string; titleId: string; title: string; closeId: string;
  onClose: () => void; children: ComponentChildren;
  returnFocus?: HTMLElement | null | (() => HTMLElement | null);
  fallbackFocus?: () => HTMLElement | null; open?: boolean;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const backdropPress = useRef(false);
  const fallback = useRef(fallbackFocus);
  fallback.current = fallbackFocus;
  useLayoutEffect(() => {
    if (!open) return;
    const element = ref.current!;
    const origin = (typeof returnFocus === 'function' ? returnFocus() : returnFocus) || document.activeElement;
    backdropPress.current = false;
    if (typeof element.showModal === 'function') element.showModal();
    else element.setAttribute('open', '');
    const body = element.querySelector('.cinema-dialog-body');
    if (body) body.scrollTop = 0;
    element.querySelector<HTMLButtonElement>('button')?.focus();
    return () => {
      if (element.open && typeof element.close === 'function') element.close();
      else element.removeAttribute('open');
      const available = (target: Element | null): target is HTMLElement =>
        target instanceof HTMLElement && target.isConnected && !target.matches(':disabled');
      const target = available(origin) ? origin : fallback.current?.() || null;
      if (available(target)) target.focus({ preventScroll: true });
    };
  }, [open]);
  return <dialog id={id} ref={ref} class="cinema-dialog" aria-labelledby={titleId}
    onCancel={event => { event.preventDefault(); onClose(); }}
    onPointerDown={event => { backdropPress.current = event.target === event.currentTarget; }}
    onPointerCancel={() => { backdropPress.current = false; }}
    onClick={event => {
      const close = backdropPress.current && event.target === event.currentTarget;
      backdropPress.current = false;
      if (close) onClose();
    }}>
    <div class="dialog-content">
      <header class="cinema-dialog-header"><h2 id={titleId}>{title}</h2>
        <button id={closeId} type="button" class="button-secondary icon-button" aria-label="关闭弹窗" onClick={onClose}>
          <Icon name="close" />
        </button>
      </header>
      <div class="cinema-dialog-body stack">{children}</div>
    </div>
  </dialog>;
}
