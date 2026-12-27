/** The host owns the base URL, secure device credential and redirect policy. */
export type DeviceGet = (path: string) => Promise<{
  readonly status: number;
  json(): Promise<unknown>;
}>;
