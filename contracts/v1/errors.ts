/** Closed wire data. Never attach a server message, transport exception or request. */
const recovery = {
  device_unauthorized: 'reauthenticate',
  scope_changed: 'reauthenticate',
  invalid_cursor: 'refresh_selection',
  library_stale: 'refresh_selection',
  selection_stale: 'refresh_selection',
  save_intent_unconfirmed: 'inspect_operation',
  server_unavailable: 'retry_later',
  inventory_incomplete: 'retry_later',
  operation_conflict: 'stop_conflict',
  target_changed: 'stop_conflict',
  client_api_unavailable: 'fail_closed',
  exact_choice_unavailable: 'fail_closed',
  library_unavailable: 'fail_closed',
  invalid_offset: 'fail_closed',
  invalid_operation: 'fail_closed',
  invalid_response: 'fail_closed',
  journal_invalid: 'fail_closed',
  unknown_operation: 'fail_closed',
} as const;

export type ContractErrorCode = keyof typeof recovery;
export type RecoveryAction = typeof recovery[ContractErrorCode];
export type DeviceErrorResponse = Readonly<{
  detail: 'device_unauthorized' | 'invalid_cursor' | 'invalid_offset' | 'library_unavailable';
}>;

export type ContractError = {
  [C in ContractErrorCode]: Readonly<{
    code: C;
    recovery_action: typeof recovery[C];
    retryable: typeof recovery[C] extends 'retry_later' ? true : false;
  }>;
}[ContractErrorCode];

export function isErrorCode(value: unknown): value is ContractErrorCode {
  return typeof value === 'string' && Object.hasOwn(recovery, value);
}

/** Only safe reads can be retried. An unconfirmed write is always looked up by ID. */
export function contractError(code: ContractErrorCode): ContractError {
  if (!isErrorCode(code)) code = 'invalid_response';
  const recovery_action = recovery[code];
  return { code, recovery_action, retryable: recovery_action === 'retry_later' } as ContractError;
}
