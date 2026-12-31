import { useLayoutEffect, useRef, useState } from "react";
import { ApiError, request } from "./api";
import { acquireClipboardTurn } from "./CodexDraft";
import { Link, locationFor, useNavigation } from "./navigation";
import { Notice, RequestFailure, useClient } from "./state";
import { BatchBack, BatchPanel } from "./TelegramBatchPanel";
import type { BatchRoute } from "./TelegramBatchPanel";
import type { BatchAnalysisResult, BatchView } from "./telegramBatchApi";
import { useBatchLoad } from "./telegramBatchState";

type Handoff = { markdown: string; sections: { title: string; body: string }[]; hash: string };

export function TelegramBatchHandoff({ path, batch, analysis, route, home }: {
  path: string; batch: BatchView; analysis: BatchAnalysisResult; route: BatchRoute; home: string;
}) {
  const { csrf, expire } = useClient();
  const { restoring } = useNavigation();
  const endpoint = `${path}/handoff`;
  const body = { version: analysis.version, result_id: analysis.id, mode: "draft",
    snapshot_id: `${analysis.project_id}:${analysis.project_revision}` };
  const result = useBatchLoad<Handoff>(endpoint, JSON.stringify(body));
  const draft = result.state === "ready" ? result.data : null;
  const [copyError, setCopyError] = useState<{ value: unknown } | null>(null);
  const [copying, setCopying] = useState(false);
  const [status, setStatus] = useState("");
  const copyingRequest = useRef<AbortController | null>(null);
  const back = <BatchBack href={route({ step: "analysis", version: analysis.version, focus: "handoff" })}
    from="telegram-batch">К разбору</BatchBack>;
  const meta = `Редакция ${analysis.version} · Проект «${batch.project_name}»`;

  useLayoutEffect(() => {
    if (!restoring) document.getElementById("detail-title")?.focus({ preventScroll: true });
  }, []);

  useLayoutEffect(() => () => copyingRequest.current?.abort(), [draft?.hash]);

  async function copyDraft() {
    if (!draft || copyingRequest.current) return;
    const controller = new AbortController();
    const { signal } = controller;
    copyingRequest.current = controller;
    setCopying(true);
    setStatus("Проверяем редакцию и доступ…");
    const release = await acquireClipboardTurn();
    let deadline = Number.NaN;
    const timeout = window.setTimeout(() => {
      controller.abort();
      setCopyError({ value: new Error("Handoff request timed out") });
    }, 5000);
    try {
      if (signal.aborted) return;
      const current = await request<Handoff>(endpoint, {
        method: "POST", csrf, signal, body: { ...body, expected_hash: draft.hash },
        onHeaders: (headers) => { deadline = Date.parse(headers.get("X-Second-Brain-Access-Until") ?? ""); },
      });
      if (signal.aborted) return;
      if (!Number.isFinite(deadline) || Date.now() >= deadline) throw new ApiError(403, null);
      if (current.hash !== draft.hash || current.markdown !== draft.markdown) throw new ApiError(409, { code: "stale_draft" });
      window.clearTimeout(timeout);
      try {
        await navigator.clipboard.writeText(current.markdown);
        if (!signal.aborted) setStatus("Задание скопировано.");
      } catch {
        if (!signal.aborted) setStatus("Не удалось скопировать. Повторите копирование.");
      }
    } catch (error) {
      if (signal.aborted) return;
      if (error instanceof ApiError && error.status === 401) expire();
      else setCopyError({ value: error });
    } finally {
      window.clearTimeout(timeout);
      release();
      if (copyingRequest.current === controller) copyingRequest.current = null;
      setCopying(false);
    }
  }

  const failure = copyError ?? (result.state === "error" ? { value: result.error } : null);
  if (failure) {
    const error = failure.value;
    if (error instanceof ApiError && [401, 403, 404].includes(error.status)) {
      return <BatchPanel heading="Задание недоступно" home={home}>
        <p>Проверьте доступ к материалам пачки.</p><BatchBack href={home} from="inbox">К списку находок</BatchBack>
      </BatchPanel>;
    }
    if (error instanceof ApiError && ["passport_unconfirmed", "stale_passport", "project_archived"].includes(error.code ?? "")) {
      return <BatchPanel heading={error.code === "project_archived" ? "Проект в архиве" : "Паспорт проекта изменился"} home={home}>
        <p>Для задания нужен актуальный подтверждённый паспорт проекта.</p>
        <div className="actions batch-actions"><Link className="source-link" href={locationFor("projects", { id: batch.project_id })}>
          К проекту</Link>{back}</div>
      </BatchPanel>;
    }
    if (error instanceof ApiError && error.status === 409) {
      return <BatchPanel heading="Состав или разбор изменился" home={home}>
        <div className="actions batch-actions"><Link className="source-link" href={route()}>Открыть актуальный состав</Link>{back}</div>
      </BatchPanel>;
    }
    return <BatchPanel heading="Задание не загрузилось" home={home}>
      <RequestFailure subject="Предпросмотр недоступен" error={error} retry={() => {
        setCopyError(null); setStatus(""); result.retry();
      }} />
      {back}
    </BatchPanel>;
  }
  return <BatchPanel heading="Задание для Codex" home={home} ready={Boolean(draft)}>
    <p className="meta">{meta}</p>
    {!draft ? <><Notice>Готовим предпросмотр…</Notice>{back}</> : <>
      <p className="lede">Скопируйте текст и вставьте его в выбранный проект Codex.</p>
      <article className="codex-draft-text" aria-label="Предпросмотр задания">
        {draft.sections.map((section) => <section key={section.title}>
          <h3>{section.title}</h3><p className="preserve-lines">{section.body}</p>
        </section>)}
      </article>
      <div className="actions batch-actions">
        <button className="button primary" aria-disabled={copying} onClick={() => void copyDraft()}>Скопировать задание</button>{back}
      </div>
      <p className="batch-copy-status" role="status">{status}</p>
    </>}
  </BatchPanel>;
}
