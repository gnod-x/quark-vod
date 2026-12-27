import { signal } from '@preact/signals';
import { cancelFocusReturn } from '../core/focus';

export interface ConfirmOptions {
  title: string;
  body: string;
  details?: Array<{ label: string; value: string }>;
  confirmText?: string;
  cancelText?: string;
  tone?: 'normal' | 'danger';
}
interface PendingDialog extends ConfirmOptions {
  resolve: (accepted: boolean) => void;
  returnFocus: HTMLElement | null;
}
export const dialogState = signal<PendingDialog | null>(null);
const queue: PendingDialog[] = [];
export function confirmDialog(options: ConfirmOptions): Promise<boolean> {
  cancelFocusReturn();
  // Capture synchronously, before the caller's busy render can disable it.
  // Queued confirmations share the external invoker, never an old Cancel button.
  const active = typeof document === 'undefined' ? null : document.activeElement;
  const returnFocus = dialogState.value
    ? dialogState.value.returnFocus : active && active instanceof HTMLElement ? active : null;
  return new Promise((resolve) => {
    const item = { ...options, resolve, returnFocus };
    if (dialogState.value) queue.push(item);
    else dialogState.value = item;
  });
}
export function resolveDialog(accepted: boolean) {
  const current = dialogState.value;
  dialogState.value = queue.shift() ?? null;
  current?.resolve(accepted);
}
export function cancelDialogs() {
  cancelFocusReturn();
  for (const item of queue.splice(0)) item.resolve(false);
  const current = dialogState.value;
  if (current) current.returnFocus = null;
  dialogState.value = null;
  current?.resolve(false);
}
