import { signal } from '@preact/signals';

export interface ConfirmOptions {
  title: string;
  body: string;
  details?: Array<{ label: string; value: string }>;
  confirmText?: string;
  cancelText?: string;
  tone?: 'normal' | 'danger';
}
interface PendingDialog extends ConfirmOptions { resolve: (accepted: boolean) => void }
export const dialogState = signal<PendingDialog | null>(null);
const queue: PendingDialog[] = [];
export function confirmDialog(options: ConfirmOptions): Promise<boolean> {
  return new Promise((resolve) => {
    const item = { ...options, resolve };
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
  for (const item of queue.splice(0)) item.resolve(false);
  const current = dialogState.value;
  dialogState.value = null;
  current?.resolve(false);
}
