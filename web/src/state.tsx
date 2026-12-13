import { createContext, useContext, useEffect, useState } from "react";
import type { PropsWithChildren, ReactNode } from "react";
import { ApiError, request } from "./api";

export type Draft = { reason: string; return_condition: string };
type Client = {
  expire: () => void;
  refreshCoverage: (discardDraftFor?: string) => void;
  csrf: string;
  drafts: Map<string, Draft>;
};

const ClientContext = createContext<Client | null>(null);

export function ClientProvider({ children, value }: PropsWithChildren<{ value: Client }>) {
  return <ClientContext.Provider value={value}>{children}</ClientContext.Provider>;
}

export function useClient() {
  const client = useContext(ClientContext);
  if (!client) throw new Error("Missing session provider");
  return client;
}

type Load<T> = { state: "loading" } | { state: "ready"; data: T } | { state: "error"; error: unknown };

export function useLoad<T>(path: string, keepPrevious = false) {
  const { expire } = useClient();
  const [revision, retry] = useState(0);
  const [result, setResult] = useState<Load<T>>({ state: "loading" });
  useEffect(() => {
    const controller = new AbortController();
    if (!keepPrevious) setResult({ state: "loading" });
    request<T>(path, { signal: controller.signal }).then(
      (data) => { if (!controller.signal.aborted) setResult({ state: "ready", data }); },
      (error: unknown) => {
        if (controller.signal.aborted) return;
        if (error instanceof ApiError && error.status === 401) expire();
        else setResult({ state: "error", error });
      },
    );
    return () => controller.abort();
  }, [path, revision, expire, keepPrevious]);
  return { ...result, retry: () => retry((value) => value + 1) };
}

export function useMutation() {
  const { csrf, expire } = useClient();
  return async <T,>(path: string, body?: unknown, method = "POST") => {
    try {
      return await request<T>(path, { method, csrf, body });
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) expire();
      throw error;
    }
  };
}

export function Page({ title, action }: { title: string; action?: ReactNode }) {
  return <header className="page"><h1 id="page-title" tabIndex={-1}>{title}</h1>{action}</header>;
}

export function Notice({ children, action }: PropsWithChildren<{ action?: ReactNode }>) {
  return <aside className="notice" role="status"><p>{children}</p>{action}</aside>;
}

export function RequestFailure({ error, retry, subject }: {
  error: unknown; retry: () => void; subject: string;
}) {
  const denied = error instanceof ApiError && [403, 404].includes(error.status);
  return <section className="state-box" data-page-ready>
    <h2>{denied ? "Доступ ограничен" : subject}</h2>
    <p>{denied ? "Материал недоступен или доступ был отозван." : "Попробуйте получить данные снова."}</p>
    {!denied && <button className="button secondary" onClick={retry}>Повторить</button>}
  </section>;
}
