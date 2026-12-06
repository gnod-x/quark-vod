import type { ComponentChildren } from 'preact';
import { useLayoutEffect, useRef } from 'preact/hooks';
import { Icon } from './Icons';

export function BusinessDialog({ id, titleId, title, closeId, onClose, children, returnFocus }: {
  id: string; titleId: string; title: string; closeId: string;
  onClose: () => void; children: ComponentChildren; returnFocus?: HTMLElement | null;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  useLayoutEffect(() => {
    const element = ref.current!;
    const origin = returnFocus || document.activeElement;
    if (typeof element.showModal === 'function') element.showModal();
    else element.setAttribute('open', '');
    element.querySelector<HTMLButtonElement>('button')?.focus();
    return () => {
      if (element.open && typeof element.close === 'function') element.close();
      else element.removeAttribute('open');
      if (origin instanceof HTMLElement && origin.isConnected) origin.focus({ preventScroll: true });
    };
  }, []);
  return <dialog id={id} ref={ref} class="cinema-dialog" aria-labelledby={titleId}
    onCancel={event => { event.preventDefault(); onClose(); }}
    onClick={event => { if (event.target === event.currentTarget) onClose(); }}>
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
