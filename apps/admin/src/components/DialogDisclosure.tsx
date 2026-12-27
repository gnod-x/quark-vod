import type { ComponentChildren } from 'preact';
import { useRef, useState } from 'preact/hooks';
import { BusinessDialog } from './BusinessDialog';
import { Icon } from './Icons';

interface Props {
  id: string;
  title: string;
  label?: ComponentChildren;
  children: ComponentChildren;
  className?: string;
  triggerClass?: string;
  disabled?: boolean;
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
  onOpen?: () => void;
  fallbackFocus?: () => HTMLElement | null;
}

export function revealInvalidField(form: HTMLFormElement | null, reveal?: (field: HTMLElement) => void): HTMLElement | null {
  const field = firstInvalidField(form);
  if (!field) return null;
  if (reveal) reveal(field);
  else {
    const disclosure = field.closest('.dialog-disclosure');
    const dialog = disclosure?.querySelector<HTMLDialogElement>(':scope > dialog');
    if (dialog && !dialog.open) disclosure?.querySelector<HTMLButtonElement>(':scope > .disclosure-trigger')?.click();
  }
  requestAnimationFrame(() => { if (field.isConnected) { field.focus(); field.reportValidity(); } });
  return field;
}

function firstInvalidField(form: HTMLFormElement | null | undefined) {
  return Array.from(form?.querySelectorAll<HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement>('input, select, textarea') || [])
    .find(field => field.willValidate && !field.validity.valid);
}

// Keep fields mounted so dismissing a detail never discards its draft or
// removes it from its owning form's validation and revision checks.
export function DialogDisclosure({
  id, title, label, children, className = '', triggerClass = '', disabled,
  open: controlledOpen, onOpenChange, onOpen, fallbackFocus,
}: Props) {
  const [localOpen, setLocalOpen] = useState(false);
  const trigger = useRef<HTMLButtonElement>(null);
  const open = controlledOpen ?? localOpen;
  function change(next: boolean) {
    setLocalOpen(next);
    onOpenChange?.(next);
    if (next) onOpen?.();
  }
  return <div id={id} class={`dialog-disclosure ${className}`} onInvalidCapture={event => {
    const field = event.target;
    if (!(field instanceof HTMLInputElement || field instanceof HTMLSelectElement || field instanceof HTMLTextAreaElement)) return;
    if (open) return;
    event.preventDefault();
    const first = firstInvalidField(field.form);
    if (first !== field) return;
    change(true);
    requestAnimationFrame(() => { if (field.isConnected) { field.focus(); field.reportValidity(); } });
  }}>
    <button id={`${id}Trigger`} ref={trigger} type="button"
      class={`button-secondary disclosure-trigger ${triggerClass}`} disabled={disabled}
      aria-haspopup="dialog" aria-expanded={open} aria-controls={`${id}Dialog`}
      onClick={event => { event.currentTarget.focus(); change(true); }}>
      {label || title}<Icon name="chevron" />
    </button>
    <BusinessDialog id={`${id}Dialog`} titleId={`${id}Title`} title={title}
      closeId={`${id}Close`} open={open} returnFocus={() => trigger.current} fallbackFocus={fallbackFocus} onClose={() => change(false)}>
      <fieldset class="plain-fieldset stack" disabled={disabled}>{children}</fieldset>
      <div class="dialog-return">
        <button type="button" class="button-secondary" onClick={() => change(false)}>返回页面</button>
      </div>
    </BusinessDialog>
  </div>;
}
