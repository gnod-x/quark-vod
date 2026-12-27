import { useLayoutEffect, useRef } from 'preact/hooks';
import { dialogState, resolveDialog } from '../state/dialog';
import { Icon } from './Icons';
import { cancelFocusReturn, returnFocus } from '../core/focus';

export function ConfirmDialog() {
  const ref = useRef<HTMLDialogElement>(null);
  const mounted = useRef(false);
  const cancelReturn = useRef<(() => void) | null>(null);
  const current = dialogState.value;
  useLayoutEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; cancelReturn.current?.(); };
  }, []);
  useLayoutEffect(() => {
    const element = ref.current;
    if (!current || !element) return;
    cancelFocusReturn();
    if (typeof element.showModal === 'function') element.showModal();
    else element.setAttribute('open', '');
    const cancel = element.querySelector<HTMLButtonElement>('#confirmDialogCancel');
    cancel?.focus({ preventScroll: true });
    element.scrollTop = 0;
    return () => {
      if (element.open && typeof element.close === 'function') element.close();
      else element.removeAttribute('open');
      if (mounted.current && !dialogState.value) {
        cancelReturn.current = returnFocus(current.returnFocus, { source: element, isCurrent: () => !dialogState.value });
      }
    };
  }, [current]);
  return <dialog id="confirmDialog" ref={ref} className={current?.tone === 'danger' ? 'dialog-danger' : ''} aria-labelledby="confirmDialogTitle"
    aria-describedby="confirmDialogBody" onCancel={(event) => { event.preventDefault(); resolveDialog(false); }}>
    {current && <div className="dialog-content">
      <h2 id="confirmDialogTitle">{current.tone === 'danger' && <Icon name="warning" />}{current.title}</h2>
      <div className="confirm-dialog-body">
        <p id="confirmDialogBody">{current.body}</p>
        {current.details && <dl className="dialog-details">{current.details.map((item) =>
          <div key={item.label}><dt>{item.label}</dt><dd>{item.value}</dd></div>)}</dl>}
      </div>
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
