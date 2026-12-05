import { useLayoutEffect, useRef } from 'preact/hooks';
import { dialogState, resolveDialog } from '../state/dialog';
import { Icon } from './Icons';

export function ConfirmDialog() {
  const ref = useRef<HTMLDialogElement>(null);
  const current = dialogState.value;
  useLayoutEffect(() => {
    const element = ref.current;
    if (!current || !element) return;
    const origin = document.activeElement;
    if (typeof element.showModal === 'function') element.showModal();
    else element.setAttribute('open', '');
    const cancel = element.querySelector<HTMLButtonElement>('#confirmDialogCancel');
    cancel?.focus();
    return () => {
      if (element.open && typeof element.close === 'function') element.close();
      if (origin instanceof HTMLElement && origin.isConnected) origin.focus({ preventScroll: true });
    };
  }, [current]);
  return <dialog id="confirmDialog" ref={ref} className={current?.tone === 'danger' ? 'dialog-danger' : ''} aria-labelledby="confirmDialogTitle"
    aria-describedby="confirmDialogBody" onCancel={(event) => { event.preventDefault(); resolveDialog(false); }}>
    {current && <div className="dialog-content">
      <h2 id="confirmDialogTitle">{current.tone === 'danger' && <Icon name="warning" />}{current.title}</h2>
      <p id="confirmDialogBody">{current.body}</p>
      {current.details && <dl className="dialog-details">{current.details.map((item) =>
        <div key={item.label}><dt>{item.label}</dt><dd>{item.value}</dd></div>)}</dl>}
      <div className="dialog-actions">
        <button id="confirmDialogCancel" type="button" className="button-secondary" onClick={() => resolveDialog(false)}>
          {current.cancelText ?? '取消'}
        </button>
        <button id="confirmDialogAccept" type="button"
          className={current.tone === 'danger' ? 'button-danger' : 'button-primary'} onClick={() => resolveDialog(true)}>
          {current.tone === 'danger' && <Icon name="warning" />}{current.confirmText ?? '确认'}
        </button>
      </div>
    </div>}
  </dialog>;
}
