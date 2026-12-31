import { useEffect, useLayoutEffect, useRef, useState } from "react";
import type { FormEvent, PropsWithChildren } from "react";
import { ApiError, dateLabel, statusLabel, withQuery } from "./api";
import type { InboxItem, InboxPage, Project } from "./api";
import { Finding } from "./Idea";
import { Link, locationFor, useNavigation } from "./navigation";
import { Notice, Page, RequestFailure, useLoad, useMutation } from "./state";
import { InboxBatchPreview } from "./TelegramBatch";
import { batchAnalysisLabel, batchListPath, messageCount } from "./telegramBatchApi";
import type { BatchSummary } from "./telegramBatchApi";
import { useBatchLoad } from "./telegramBatchState";

function itemLabel(item: InboxItem) {
  if (item.title) return item.title;
  if (item.origin) {
    try { return new URL(item.origin).hostname; } catch { return "Находка"; }
  }
  return "Находка";
}

export function Inbox({ query, children }: PropsWithChildren<{ query: URLSearchParams }>) {
  const project = query.get("project");
  const selected = query.get("id");
  const selectedSource = query.get("view") === "telegram-batch" ? query.get("source") : null;
  const reading = Boolean(children);
  const analysisReading = reading && query.get("step")?.startsWith("analysis");
  const { go } = useNavigation();
  const projects = useLoad<Project[]>("/projects");
  const page = useLoad<InboxPage>(withQuery("/inbox", { project_id: project }));
  const batches = useBatchLoad<BatchSummary[]>(withQuery(batchListPath, { project_id: project }));
  const load = useMutation();
  const [following, setFollowing] = useState<InboxPage | null>(null);
  const [pagesLoaded, setPagesLoaded] = useState(0);
  const restorePages = useRef(Number(history.state?.inboxPages) || 0);
  const [announcement, announce] = useState("");
  const nextFocus = useRef<string | null>(null);
  const [loadingMore, setLoadingMore] = useState(false);
  const [nextError, setNextError] = useState(false);
  const items = page.state === "ready" ? [...page.data.items, ...(following?.items ?? [])] : [];
  const batchItems = batches.state === "ready" ? batches.data : [];
  const rows = [
    ...items.map((item) => ({ kind: "finding" as const, item, time: Date.parse(item.observed_at) })),
    ...batchItems.map((item) => ({ kind: "batch" as const, item, time: Date.parse(item.occurred_at) })),
  ].sort((a, b) => b.time - a.time);
  const cursor = following ? following.next_cursor : page.state === "ready" ? page.data.next_cursor : null;
  const projectList = projects.state === "ready" ? projects.data : [];
  const first = rows[0];
  const placeholder = !children && first?.kind === "finding";
  const loadNext = async (explicit = false) => {
    if (!cursor || loadingMore) return;
    setLoadingMore(true);
    setNextError(false);
    try {
      const next = await load<InboxPage>(withQuery("/inbox", { project_id: project, cursor }), undefined, "GET");
      setFollowing((previous) => ({
        items: [...(previous?.items ?? []), ...next.items], next_cursor: next.next_cursor,
      }));
      setPagesLoaded(pagesLoaded + 1);
      if (explicit && next.items.length > 0) {
        nextFocus.current = next.items[0].id;
        announce(`Добавлено находок: ${next.items.length}`);
      }
      history.replaceState({ ...history.state, inboxPages: Math.max(pagesLoaded + 1, restorePages.current) }, "");
    } catch { setNextError(true); }
    finally { setLoadingMore(false); }
  };
  const restoringPages = !nextError && cursor != null && pagesLoaded < restorePages.current;
  useEffect(() => {
    if (restoringPages && !loadingMore) void loadNext();
  });
  useLayoutEffect(() => {
    if (!nextFocus.current) return;
    document.getElementById(`inbox-${nextFocus.current}`)?.focus();
    nextFocus.current = null;
  }, [pagesLoaded]);
  return <>
    <header className={`page${reading ? " page-reading" : ""}`}>
      <h1 id="page-title" tabIndex={-1}>Входящие</h1>
      <Link className="link-button primary" href={locationFor("capture", { project })}>Добавить находку</Link>
    </header>
    <div className={`split${!children && !first ? " empty-desk" : ""}${reading ? " reading" : ""}${analysisReading ? " analysis-reading" : ""}`}>
      <aside className="inbox-list" aria-label="Находки">
        <div className="list-controls">
          <label htmlFor="project-filter">Проект</label>
          <select id="project-filter" value={project ?? ""} onChange={(event) =>
            go(locationFor("inbox", { project: event.target.value }))}>
            <option value="">Все проекты</option>
            {projectList.map((item) => <option value={item.id} key={item.id}>{item.name}</option>)}
          </select>
        </div>
        {page.state === "loading" && <Notice>Загружаем находки…</Notice>}
        {page.state === "error" && <RequestFailure subject="Входящие не загрузились"
          error={page.error} retry={page.retry} />}
        {batches.state === "error" && <RequestFailure subject="Пачки Telegram не загрузились"
          error={batches.error} retry={batches.retry} />}
        {rows.length > 0 || (page.state !== "loading" && batches.state !== "loading") ?
          <div data-inbox-ready={!restoringPages && page.state !== "loading" && batches.state !== "loading" ? true : undefined}>
          {rows.length > 0 ? <ol className="items">
            {rows.map((entry) => {
              if (entry.kind === "batch") {
                const batch = entry.item;
                const key = `${batch.source_id}-${batch.batch_id}`;
                return <li key={key}><Link className="item" id={`inbox-batch-${key}`}
                  href={locationFor("telegram-batch", { source: batch.source_id, id: batch.batch_id, project })}
                  aria-current={selectedSource === batch.source_id && selected === batch.batch_id ? "page" : undefined}>
                  <span className="item-title">{batch.title}</span>
                  <span className="item-meta">{batch.source_name} · {messageCount(batch.message_count)} · {dateLabel(batch.occurred_at)}</span>
                  <span className="queue-state">{batchAnalysisLabel[batch.analysis_state]}</span>
                </Link></li>;
              }
              const { item } = entry;
              const label = projectList.find((entry) => entry.id === item.project_id)?.name;
              return <li key={item.id}><Link id={`inbox-${item.id}`} className="item"
                href={locationFor(item.kind === "idea" ? "idea" : "capture-detail", {
                  id: item.id, project, version: item.proposal_version,
                })} aria-current={(!selectedSource && selected === item.id) || (placeholder && first.item === item) ? "page" : undefined}>
                <span className="item-title">{itemLabel(item)}</span>
                <span className="item-meta">{label && `${label} · `}{dateLabel(item.observed_at)}</span>
                <span className={`queue-state${item.status === "failed" ? " warning" : ""}`}>{statusLabel[item.status]}</span>
              </Link></li>;
            })}
          </ol> : page.state === "ready" && batches.state === "ready" && <section className="state-box"><h2>Входящие пусты</h2>
            <p>{project ? "Для этого проекта пока нет находок." : "Сохраните первую ссылку или заметку. Здесь появятся материалы для разбора."}</p>
            {project && <Link href={locationFor("inbox")}>Все проекты</Link>}
          </section>}
          {nextError && <p className="meta pagination-action" role="status">Следующая страница не загрузилась.</p>}
          {cursor && <button className="button secondary pagination-action" onClick={() => void loadNext(true)}
            disabled={loadingMore}>{loadingMore ? "Загружаем…" : nextError ? "Повторить загрузку" : "Ещё находки"}</button>}
        </div> : page.state !== "loading" && batches.state === "loading" && <Notice>Загружаем пачки Telegram…</Notice>}
      </aside>
      {children ?? (placeholder ? <div className="inbox-preview">
        <Finding id={first.item.id} query={new URLSearchParams({
          view: first.item.kind === "idea" ? "idea" : "capture-detail",
          ...(project ? { project } : {}),
        })} />
      </div> : first?.kind === "batch" ? <div className="inbox-preview"><InboxBatchPreview batch={first.item} project={project} /></div> : null)}
    </div>
    <p className="sr-only" aria-live="polite">{announcement}</p>
  </>;
}

export function CaptureForm({ projectId }: { projectId: string | null }) {
  const { go } = useNavigation();
  const mutate = useMutation();
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const pending = useRef<{ key: string; input: string } | null>(null);
  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (sending) return;
    const form = Object.fromEntries(new FormData(event.currentTarget));
    const values = { ...form, project_id: projectId };
    const input = JSON.stringify(values);
    const key = pending.current?.input === input ? pending.current.key : crypto.randomUUID();
    pending.current = { input, key };
    setSending(true);
    setError(null);
    try {
      const saved = await mutate<{ capture_id: string }>("/inbox/captures", { ...values, request_id: key });
      go(locationFor("capture-detail", { id: saved.capture_id, project: projectId }));
    } catch (failure) {
      const code = failure instanceof ApiError ? failure.code : null;
      setError(code === "manual_source_unavailable" ? "Настройте один активный допуск для ручных находок."
        : code === "project_archived" ? "Проект в архиве. Выберите действующий проект."
        : failure instanceof ApiError && failure.status === 422 ? "Проверьте название, заметку и HTTPS-ссылку."
        : "Находку не удалось добавить. Данные остались в форме.");
    } finally { setSending(false); }
  };
  return <><Page title="Добавить находку" /><section className="stack">
    <form className="form" onSubmit={(event) => void submit(event)}>
      <label>Название<input name="title" maxLength={160} required /></label>
      <label>Ссылка на источник<input type="url" name="origin" autoComplete="url" required /></label>
      <div className="field"><label htmlFor="note">Заметка</label>
        <textarea id="note" name="note" maxLength={50_000} aria-describedby="note-hint" required />
        <span className="field-hint" id="note-hint">Укажите, что связано с вопросом проекта.</span>
      </div>
      {error && <Notice>{error}</Notice>}
      <div className="actions">
        <button className="button primary" disabled={sending}>{sending ? "Добавляем…" : "Добавить во входящие"}</button>
        <Link className="link-button secondary" href={locationFor("inbox", { project: projectId })}>Отмена</Link>
      </div>
    </form>
  </section></>;
}
