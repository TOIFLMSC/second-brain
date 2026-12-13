import { useCallback, useEffect, useState } from "react";
import { ApiError, request } from "./api";
import { useClient } from "./state";
import type { BatchCommand, BatchReceipt } from "./telegramBatchApi";

type BatchLoad<T> = { state: "loading" } | { state: "ready"; data: T } | { state: "error"; error: unknown };
export const batchRecheckMs = 15_000;
const analysisChanged = "second-brain:batch-analysis-changed";
const requestTimeoutMs = 5_000;
const maxTimerMs = 2 ** 31 - 1;

export function refreshBatchAnalysis() {
  window.dispatchEvent(new Event(analysisChanged));
}

export function useBatchLoad<T>(path: string, preview?: string, recheckMs = batchRecheckMs) {
  const { csrf, expire } = useClient();
  const [result, setResult] = useState<BatchLoad<T>>({ state: "loading" });
  const [revision, advance] = useState(0);
  const [visible, setVisible] = useState(() => document.visibilityState !== "hidden");
  const retry = useCallback(() => {
    setResult({ state: "loading" });
    advance((value) => value + 1);
  }, []);

  useEffect(() => {
    const visibility = () => {
      const foreground = document.visibilityState !== "hidden";
      setVisible(foreground);
      if (foreground) retry();
      else setResult({ state: "loading" });
    };
    const persisted = (event: PageTransitionEvent) => { if (event.persisted) visibility(); };
    window.addEventListener("focus", visibility);
    window.addEventListener("pageshow", persisted);
    document.addEventListener("visibilitychange", visibility);
    return () => {
      window.removeEventListener("focus", visibility);
      window.removeEventListener("pageshow", persisted);
      document.removeEventListener("visibilitychange", visibility);
    };
  }, [retry]);

  useEffect(() => {
    if (!visible || !path) return;
    let active = true;
    let controller: AbortController | null = null;
    let deadlineTimer: number | undefined;
    let invalidated = false;
    const unavailable = () => setResult({ state: "error", error: new ApiError(403, null) });
    const reload = async () => {
      if (controller) return;
      const current = new AbortController();
      controller = current;
      let until = Number.NaN;
      const onHeaders = (headers: Headers) => { until = Date.parse(headers.get("X-Second-Brain-Access-Until") ?? ""); };
      const options = { signal: current.signal, onHeaders };
      const timeout = window.setTimeout(() => {
        current.abort();
        if (active) setResult({ state: "error", error: new Error("Batch request timed out") });
      }, requestTimeoutMs);
      try {
        const data = await request<T>(path, preview ? { ...options, method: "POST", csrf, body: JSON.parse(preview) } : options);
        if (!active || current.signal.aborted) return;
        window.clearTimeout(deadlineTimer);
        if (!Number.isFinite(until) && !(Array.isArray(data) && data.length === 0)) {
          unavailable(); return;
        }
        const remaining = until - Date.now();
        if (remaining <= 0) { unavailable(); return; }
        if (remaining <= maxTimerMs) deadlineTimer = window.setTimeout(unavailable, remaining);
        setResult({ state: "ready", data });
      } catch (error) {
        if (!active || current.signal.aborted) return;
        window.clearTimeout(deadlineTimer);
        if (error instanceof ApiError && error.status === 401) expire();
        else setResult({ state: "error", error });
      } finally {
        window.clearTimeout(timeout);
        controller = null;
        if (active && invalidated) { invalidated = false; void reload(); }
      }
    };
    const refresh = () => { if (controller) invalidated = true; else void reload(); };
    setResult({ state: "loading" });
    void reload();
    const pollTimer = window.setInterval(() => void reload(), recheckMs);
    if (!preview) window.addEventListener(analysisChanged, refresh);
    return () => {
      active = false;
      controller?.abort();
      window.clearTimeout(deadlineTimer);
      window.clearInterval(pollTimer);
      window.removeEventListener(analysisChanged, refresh);
    };
  }, [path, preview, revision, visible, csrf, expire, recheckMs]);

  return visible ? { ...result, retry } : { state: "loading" as const, retry };
}

type Outcome = { state: "ready"; receipt: BatchReceipt } | { state: "error"; error: unknown };
type Pending = { command: BatchCommand; attempt?: Promise<Outcome> };
const pending = new Map<string, Pending>();

export function batchOperationKey(source: string, batch: string, id: string) {
  return `second-brain:telegram-batch:${source}:${batch}:${id}`;
}

export function pendingBatchCommand(key: string, batch: string, id: string) {
  const open = pending.get(key);
  if (open) return open;
  try {
    const encoded = sessionStorage.getItem(key);
    const command: BatchCommand | null = encoded ? JSON.parse(encoded) : null;
    if (!command || command.id !== id || command.draft?.batch?.batch_id !== batch ||
      !["split", "merge"].includes(command.draft.action) || !/^[0-9a-f]{64}$/.test(command.fingerprint)) return undefined;
    return { command };
  } catch { return undefined; }
}

export function sendBatchCommand(key: string, command: BatchCommand, send: () => Promise<BatchReceipt>) {
  const existing = pending.get(key)?.attempt;
  if (existing) return existing;
  try { sessionStorage.setItem(key, JSON.stringify(command)); } catch { /* The in-memory receipt still works. */ }
  const attempt = send().then<Outcome, Outcome>(
    (receipt) => ({ state: "ready", receipt }),
    (error: unknown) => ({ state: "error", error }),
  );
  pending.set(key, { command, attempt });
  return attempt;
}

export function settleBatchAttempt(key: string, outcome: Outcome) {
  if (outcome.state === "ready" || outcome.error instanceof ApiError && [401, 403, 404, 409, 422].includes(outcome.error.status)) {
    discardBatchCommand(key);
  } else {
    const stored = pending.get(key);
    if (stored) pending.set(key, { command: stored.command });
  }
}

export function discardBatchCommand(key: string) {
  pending.delete(key);
  try { sessionStorage.removeItem(key); } catch { /* The server retains the acknowledged receipt. */ }
}
