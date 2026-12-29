import { contractError, type ContractErrorCode } from '../../../../contracts/v1/errors.ts';

export { contractError, isErrorCode } from '../../../../contracts/v1/errors.ts';

/** Preserve Error.message for existing callers and expose only the public fields as data. */
export function failure(code: ContractErrorCode) {
  const detail = contractError(code);
  return Object.assign(new Error(detail.code), detail);
}
