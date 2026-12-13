import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, dateLabel } from "./api";
import { Link } from "./navigation";
import { Notice, useMutation } from "./state";
import { BatchPanel } from "./TelegramBatchPanel";
import type { BatchRoute } from "./TelegramBatchPanel";
import { batchSourcePath } from "./telegramBatchApi";
import type { BatchReceipt } from "./telegramBatchApi";
import { batchOperationKey, discardBatchCommand, pendingBatchCommand, sendBatchCommand, settleBatchAttempt } from "./telegramBatchState";

type ReceiptState = { state: "loading" | "unknown" | "missing" | "stale" | "unavailable" }
  | { state: "ready"; receipt: BatchReceipt };

export function BatchReceiptPanel({ source, batch, id, route, home }: { source: string; batch: string; id: string; route: BatchRoute; home: string }) {
  const mutate = useMutation();
  const mutateRef = useRef(mutate);
  mutateRef.current = mutate;
  const active = useRef(true);
  const busy = useRef(false);
  const [result, setResult] = useState<ReceiptState>({ state: "loading" });
  const operations = `${batchSourcePath(source)}/operations`;
  const key = batchOperationKey(source, batch, id);
  const known = useCallback(() => pendingBatchCommand(key, batch, id), [batch, id, key]);

  const receive = useCallback((receipt: BatchReceipt) => {
    if (receipt.id !== id || receipt.first.batch_id !== batch) {
      if (active.current) setResult({ state: "unavailable" });
      return;
    }
    discardBatchCommand(key);
    if (active.current) setResult({ state: "ready", receipt });
  }, [batch, id, key]);

  const failure = useCallback((error: unknown, sent: boolean) => {
    if (!active.current) return;
    if (error instanceof ApiError && error.status === 409) setResult({ state: "stale" });
    else if (!sent && error instanceof ApiError && error.status === 404 && known()) setResult({ state: "missing" });
    else if (error instanceof ApiError && [401, 403, 404, 422].includes(error.status)) setResult({ state: "unavailable" });
    else setResult({ state: "unknown" });
  }, [known]);

  const check = useCallback(async () => {
    if (busy.current) return;
    busy.current = true;
    setResult({ state: "loading" });
    try { receive(await mutateRef.current<BatchReceipt>(`${operations}/${encodeURIComponent(id)}`, undefined, "GET")); }
    catch (error) { failure(error, false); }
    finally { busy.current = false; }
  }, [failure, id, operations, receive]);

  const observe = useCallback(async (attempt: NonNullable<ReturnType<typeof known>>["attempt"]) => {
    if (!attempt || busy.current) return;
    busy.current = true;
    setResult({ state: "loading" });
    const outcome = await attempt;
    settleBatchAttempt(key, outcome);
    busy.current = false;
    if (outcome.state === "ready") receive(outcome.receipt);
    else failure(outcome.error, true);
  }, [failure, key, receive]);

  useEffect(() => {
    active.current = true;
    const attempt = known()?.attempt;
    if (attempt) void observe(attempt);
    else void check();
    return () => { active.current = false; };
  }, [check, known, observe]);

  if (result.state === "ready") {
    const receipt = result.receipt;
    return <BatchPanel heading={receipt.action === "split" ? "Разделение сохранено" : "Объединение сохранено"} home={home}>
      <p className="meta">{dateLabel(receipt.created_at)}</p>
      <div className="actions batch-actions">
        <Link className="link-button primary" href={route({ id: receipt.first.batch_id })}>Открыть текущий состав</Link>
        {receipt.action === "split" && <Link className="source-link" href={route({ id: receipt.second.batch_id })}>Открыть новую пачку</Link>}
      </div>
    </BatchPanel>;
  }
  const status = {
    loading: "Проверяем квитанцию…", unknown: "Сохранение не подтверждено.", missing: "Квитанция пока не найдена.",
    stale: "Состав изменился. Откройте актуальную пачку и повторите выбор.", unavailable: "Квитанция недоступна.",
  }[result.state];
  const retry = () => {
    const saved = known();
    if (!saved || busy.current) return;
    void observe(sendBatchCommand(key, saved.command, () => mutateRef.current<BatchReceipt>(operations, saved.command)));
  };
  return <BatchPanel heading="Квитанция" home={home} ready={result.state !== "loading"}>
    <Notice>{status}</Notice>
    <div className="actions batch-actions">
      {result.state === "unknown" && <button className="button secondary" onClick={() => void check()}>Проверить квитанцию</button>}
      {result.state === "missing" && <button className="button secondary" onClick={retry}>Повторить отправку</button>}
      <Link className="source-link" href={route()}>К составу пачки</Link>
    </div>
  </BatchPanel>;
}
