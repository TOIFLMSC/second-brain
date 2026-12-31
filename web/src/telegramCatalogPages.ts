import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, request } from "./api";
import { useClient } from "./state";

type Slice<Row> = { rows: Row[]; next: string | null };
type Result<Row> = Slice<Row> & { key: string; pending: boolean; loaded: boolean; error: ApiError | Error | null };

export function retryDeadline(error: unknown) {
  if (!(error instanceof ApiError) || error.status !== 429 || !error.detail || typeof error.detail !== "object"
    || !("retry_after" in error.detail) || typeof error.detail.retry_after !== "number"
    || !Number.isSafeInteger(error.detail.retry_after) || error.detail.retry_after <= 0) return 0;
  return Date.now() + error.detail.retry_after * 1000;
}

function delayUntil(deadline: number, done: () => void) {
  let timer: ReturnType<typeof setTimeout>;
  const check = () => {
    const remaining = deadline - Date.now();
    if (remaining <= 0) done();
    else timer = setTimeout(check, Math.min(remaining, 2_147_483_647));
  };
  check();
  return () => clearTimeout(timer);
}

export function retryTime(deadline: number) {
  return new Intl.DateTimeFormat("ru", { hour: "2-digit", minute: "2-digit", second: "2-digit" }).format(deadline);
}

export function useRetryGate() {
  const [deadline, setDeadline] = useState(0);
  useEffect(() => deadline ? delayUntil(deadline, () => setDeadline(0)) : undefined, [deadline]);
  return [deadline, setDeadline] as const;
}

export function useCatalogPages<Response, Row>(
  path: string, key: string, body: Record<string, string>, unpack: (result: Response) => Slice<Row>,
  identify: (row: Row) => string, [deadline, setDeadline]: ReturnType<typeof useRetryGate>, debounce = 0,
  enabled = true,
) {
  const { csrf, expire } = useClient();
  const [result, setResult] = useState<Result<Row>>({ key, pending: true, loaded: false, error: null, rows: [], next: null });
  const controller = useRef<AbortController | null>(null);
  const load = useCallback(async (parameters: Record<string, string>, cursor?: string) => {
    controller.current?.abort();
    const active = new AbortController();
    controller.current = active;
    setResult((previous) => previous.key === key ? { ...previous, pending: true, error: null }
      : { key, pending: true, loaded: false, error: null, rows: [], next: null });
    try {
      const { rows, next } = unpack(await request<Response>(path, {
        method: "POST", csrf, body: cursor ? { ...parameters, cursor } : parameters, signal: active.signal,
      }));
      if (active.signal.aborted) return;
      setResult((previous) => ({
        key, pending: false, loaded: true, error: null, next,
        rows: [...new Map([...(cursor ? previous.rows : []), ...rows].map((row) => [identify(row), row])).values()],
      }));
    } catch (failure) {
      if (active.signal.aborted) return;
      if (failure instanceof ApiError && failure.status === 401) { expire(); return; }
      const next = retryDeadline(failure);
      if (next) setDeadline((previous) => Math.max(previous, next));
      const error = failure instanceof Error ? failure : new Error();
      setResult((previous) => ({ ...previous, pending: false, error }));
    }
  }, [csrf, expire, identify, key, path, setDeadline, unpack]);

  const latestBody = useRef(body);
  latestBody.current = body;
  const requestedKey = useRef<string | null>(null);
  useEffect(() => {
    if (!enabled || deadline || requestedKey.current === key) return;
    const timer = setTimeout(() => { requestedKey.current = key; void load(latestBody.current); }, debounce);
    return () => clearTimeout(timer);
  }, [deadline, debounce, enabled, key, load]);
  useEffect(() => () => { controller.current?.abort(); requestedKey.current = null; }, [key]);

  const current = result.key === key ? result : { ...result, rows: [], next: null, loaded: false, pending: !deadline };
  const stale = current.error instanceof ApiError && current.error.code === "stale_catalog_cursor";
  return {
    ...current, deadline, stale,
    first: () => { if (!deadline) { requestedKey.current = key; void load(body); } },
    more: () => { if (!current.pending && !deadline && current.next && !stale) void load(body, current.next); },
  };
}
