import { signal } from '@preact/signals';
import { navigate } from './router';

export const maintenanceQuery = signal('');
export async function maintainWork(title: string): Promise<boolean> {
  if (!await navigate('#enhance')) return false;
  maintenanceQuery.value = title;
  return true;
}
