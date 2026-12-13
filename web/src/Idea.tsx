import { useEffect, useLayoutEffect, useRef, useState } from "react";
import type { FormEvent, PropsWithChildren } from "react";
import { ApiError, dateLabel, statusLabel, withQuery } from "./api";
import type { CaptureDetail, Decision, Idea } from "./api";
import { CodexDraft } from "./CodexDraft";
import { Link, locationFor, useNavigation } from "./navigation";
import { Notice, Page, RequestFailure, useClient, useLoad, useMutation } from "./state";

function casePath(id: string, version?: number | string | null) {
  return withQuery(`/api/ideas/${encodeURIComponent(id)}`, { version });
}

function Article({ children, query, ready, focusStart = false, label = "Карточка находки" }: PropsWithChildren<{
  query: URLSearchParams; ready: boolean; focusStart?: boolean; label?: string;
}>) {
  const { back, location } = useNavigation();
  const card = useRef<HTMLElement>(null);
  const origin = query.get("from");
  const from = origin === "entry" && query.get("decision") ? "entry"
    : origin === "journal" || origin === "telegram" || origin === "today" || origin === "search" ? origin : "inbox";
  const direct = !window.history.state?.from && window.location.pathname.startsWith("/ideas/");
  const destination = from === "entry"
    ? locationFor("entry", { id: query.get("decision"), q: query.get("q"), date: query.get("date") })
    : from === "search" ? locationFor("inbox")
    : from === "journal" ? locationFor("journal", { q: query.get("q") })
    : from === "telegram" ? locationFor("telegram")
    : from === "today" ? locationFor("today", {
      day: query.get("day"), project: query.get("project"), event: query.get("event"),
      idea: query.get("idea"), version: query.get("version"), as_of: query.get("as_of"),
    })
    : locationFor("inbox", { project: query.get("project") });
  const exit = () => back(destination, from);
  useLayoutEffect(() => {
    const view = new URLSearchParams(location).get("view");
    if (ready && (view === "idea" || view === "capture-detail")) {
      const target = focusStart ? card.current : card.current?.querySelector<HTMLElement>("#detail-title") ?? card.current;
      target?.focus({ preventScroll: true });
    }
  }, [ready, location, focusStart]);
  return <article ref={card} tabIndex={-1} className="case" aria-label={label}
    onKeyDown={(event) => {
    if (event.key === "Escape" && !(event.target instanceof HTMLTextAreaElement)) {
      event.preventDefault();
      exit();
    }
  }}>
    <div className="case-inner">
      <Link className={focusStart || direct || from === "journal" || from === "telegram" || from === "today" || from === "search" ? "source-link" : "mobile-back"} href={destination} onClick={(event) => {
        if (event.button || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
        event.preventDefault(); exit();
      }}>{{ entry: "К записи решения", search: "К результатам поиска", journal: "К результатам поиска", telegram: "К настройкам Telegram", today: "К обзору", inbox: "К входящим" }[from]}</Link>
      {children}
    </div>
  </article>;
}

export function Finding({ id, query }: { id: string; query: URLSearchParams }) {
  return query.get("view") === "capture-detail"
    ? <Captured id={id} query={query} />
    : <Proposal id={id} query={query} />;
}

function Captured({ id, query }: { id: string; query: URLSearchParams }) {
  const path = `/inbox/captures/${encodeURIComponent(id)}`;
  const result = useLoad<CaptureDetail>(path);
  const mutate = useMutation();
  const { refreshCoverage } = useClient();
  const [reset, setReset] = useState(false);
  const [failure, setFailure] = useState<unknown>(null);
  const photo = result.state === "ready" ? result.data.photo_ocr ?? null : null;
  const retry = async () => {
    if (reset) return;
    setReset(true);
    setFailure(null);
    try { await mutate(path + "/retry"); result.retry(); }
    catch (error) {
      if (error instanceof ApiError && [403, 404, 503].includes(error.status)) refreshCoverage();
      else setFailure(error);
    }
    finally { setReset(false); }
  };
  return <Article query={query} ready={result.state !== "loading"}
    focusStart={photo !== null || result.state === "error"}
    label={photo !== null && result.state === "ready" ? result.data.title ?? undefined : undefined}>
    {result.state === "loading" && <Notice>Загружаем находку…</Notice>}
    {result.state === "error" && <RequestFailure subject="Карточка не загрузилась" error={result.error} retry={result.retry} />}
    {result.state === "ready" && <div data-page-ready>
      <h2 className="case-title" id="detail-title" tabIndex={-1}>{result.data.title ?? "Находка"}</h2>
      {photo !== null && result.data.photo_project_name && <p className="meta">{result.data.photo_project_name}</p>}
      {(photo === null || result.data.status === "failed") && <Notice action={result.data.status === "failed" && <button className="button secondary"
        disabled={reset} onClick={() => void retry()}>Повторить обработку</button>}>
        {statusLabel[result.data.status]}
      </Notice>}
      {failure != null && <Notice>Подготовку не удалось повторить. Обновите карточку.</Notice>}
      {photo?.length === 0 && <p className="notice neutral">Снимок принят. Текст на снимке не найден.</p>}
      {photo === null ? <section className="case-block">
        <h3>{result.data.note ? "Ваша заметка" : "Источник"}</h3>
        {result.data.note && <p className="preserve-lines">{result.data.note}</p>}
        {result.data.origin && <a className="source-link origin" href={result.data.origin}
          target="_blank" rel="noreferrer">Открыть источник</a>}
      </section> : <>
        {result.data.note && <section className="case-block"><h3>Подпись к снимку</h3>
          <p className="preserve-lines">{result.data.note}</p>
        </section>}
        {photo.length > 0 && <section className="case-block"><h3>Распознанный текст</h3>
          <ol className="ocr-lines">
            {photo.map((line, index) => <li key={index}><span className="preserve-lines">{line.text}</span>
              {line.needs_review && <> <span className="ocr-review">Нужно проверить</span></>}
            </li>)}
          </ol>
        </section>}
      </>}
    </div>}
  </Article>;
}

function Source({ idea }: { idea: Idea }) {
  const [open, setOpen] = useState(false);
  return <details className="source" onToggle={(event) => setOpen(event.currentTarget.open)}>
    <summary>Фрагмент источника</summary>
    {open && <Evidence idea={idea} />}
  </details>;
}

function Evidence({ idea }: { idea: Idea }) {
  const path = `/evidence/${encodeURIComponent(idea.source_id)}/${encodeURIComponent(idea.revision_id)}`;
  const result = useLoad<{ body: string | null; origin: string }>(path);
  const { refreshCoverage } = useClient();
  const error = result.state === "error" ? result.error : null;
  useEffect(() => {
    if (error instanceof ApiError && [403, 404, 503].includes(error.status)) {
      refreshCoverage(error.status === 503 ? undefined : idea.idea_id);
    }
  }, [error, idea.idea_id, refreshCoverage]);
  if (result.state === "loading") return <p role="status">Загружаем основание…</p>;
  if (result.state === "error") return <RequestFailure
    subject="Основание не загрузилось" error={result.error} retry={result.retry} />;
  return <>
    {result.data.body && <blockquote className="preserve-lines">{result.data.body}</blockquote>}
    <a className="source-link" href={result.data.origin} rel="noreferrer" target="_blank">Открыть публикацию</a>
    <p className="meta origin">{result.data.origin}</p>
    <p className="meta">Впервые замечено {dateLabel(idea.evidence_observed_at)}</p>
  </>;
}

function Proposal({ id, query }: { id: string; query: URLSearchParams }) {
  const result = useLoad<Idea>(casePath(id, query.get("version")));
  return <Article query={query} ready={result.state !== "loading"}>
    {result.state === "loading" && <Notice>Загружаем предложение…</Notice>}
    {result.state === "error" && <RequestFailure subject="Карточка не загрузилась" error={result.error} retry={result.retry} />}
    {result.state === "ready" && <ProposalBody key={result.data.proposal_id} idea={result.data} query={query} />}
  </Article>;
}

function ProposalBody({ idea, query }: { idea: Idea; query: URLSearchParams }) {
  const { drafts, refreshCoverage } = useClient();
  const { go } = useNavigation();
  const mutate = useMutation();
  const reasonInput = useRef<HTMLTextAreaElement>(null);
  const opener = useRef<HTMLButtonElement>(null);
  const pending = useRef<{ input: string; key: string } | null>(null);
  const draft = drafts.get(idea.idea_id);
  const [open, setOpen] = useState(query.get("decisionForm") === "open" && Boolean(draft));
  const [error, setError] = useState<string | null>(null);
  const [sending, setSending] = useState(false);
  const [stale, setStale] = useState(idea.current_version > idea.version ? idea.current_version : null);
  const compare = (first: number, second: number) => locationFor("compare", {
    id: idea.idea_id, first, second, project: query.get("project"),
  });
  const close = () => {
    setOpen(false);
    requestAnimationFrame(() => opener.current?.focus());
  };
  useEffect(() => { if (open) reasonInput.current?.focus(); }, [open]);
  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (sending || stale) return;
    const form = new FormData(event.currentTarget);
    const entered = {
      reason: String(form.get("reason") ?? ""),
      return_condition: String(form.get("return_condition") ?? ""),
    };
    const input = JSON.stringify(entered);
    const key = pending.current?.input === input ? pending.current.key : crypto.randomUUID();
    pending.current = { input, key };
    setSending(true);
    setError(null);
    try {
      const saved = await mutate<Decision>("/decisions", {
        ...entered, proposal_id: idea.proposal_id, expected_version: idea.version, action_key: key,
      });
      drafts.delete(idea.idea_id);
      go(locationFor("entry", { id: saved.id }));
    } catch (failure) {
      if (failure instanceof ApiError && failure.code === "stale_proposal" && failure.currentVersion) {
        drafts.set(idea.idea_id, entered);
        setStale(failure.currentVersion);
        setOpen(false);
      } else if (failure instanceof ApiError && [403, 404, 503].includes(failure.status)) {
        if (failure.status === 503) drafts.set(idea.idea_id, entered);
        refreshCoverage(failure.status === 503 ? undefined : idea.idea_id);
      } else {
        setError(failure instanceof ApiError && failure.code === "project_archived" ? "Проект в архиве."
          : "Решение не сохранено. Проверьте журнал или повторите отправку.");
      }
    } finally { setSending(false); }
  };
  return <div data-page-ready>
    <div className="trail"><span>{idea.project_name}</span><span aria-hidden="true">/</span>
      <span>Редакция {idea.version} · {dateLabel(idea.published_at)}</span>
      {idea.synthetic && <span>Учебные данные</span>}
    </div>
    <h2 className="case-title" id="detail-title" tabIndex={-1}>{idea.title}</h2>
    <p className="lede">{idea.summary}</p>
    {stale && <Notice action={<Link className="link-button primary" href={compare(idea.version, stale)}>Сравнить редакции</Link>}>
      {drafts.has(idea.idea_id) ? "Появилась новая редакция. Причина сохранена в черновике."
        : "Появилась новая редакция. Откройте сравнение, чтобы продолжить."}
    </Notice>}
    <section className="case-block"><h3>Вопрос проекта</h3><p>{idea.project_question}</p></section>
    <section className="case-block"><h3>Основание</h3>
      <p className="meta">Опубликовано {dateLabel(idea.evidence_occurred_at)}</p>
      <Source idea={idea} />
    </section>
    {idea.missing_evidence && <Notice>
      Недостаточно данных. {idea.missing_evidence}
    </Notice>}
    {!stale && !idea.project_archived && <section className="case-block">
      <h3>Следующий шаг</h3><p>{idea.next_step}</p>
    </section>}
    {idea.project_archived && <Notice>Проект в архиве. Сохранённые решения доступны в журнале.</Notice>}
    <div className="case-actions actions">
      {!stale && !idea.project_archived && !idea.decision_id && !idea.missing_evidence && !open && <button className="button primary"
        ref={opener} onClick={() => setOpen(true)}>Отклонить предложение</button>}
      {idea.decision_id && <Link className="link-button primary" href={locationFor("entry", {
        id: idea.decision_id,
      })}>Открыть сохранённое решение</Link>}
      {!stale && idea.version > 1 && <Link className="link-button secondary"
        href={compare(idea.version - 1, idea.version)}>Сравнить редакции</Link>}
      <Link className="link-button secondary" href={locationFor("journal")}>Открыть решения</Link>
    </div>
    {!stale && !idea.project_archived && !idea.missing_evidence && idea.decision_id &&
      <CodexDraft idea={idea} decisionId={idea.decision_id} />}
    {open && !stale && !idea.project_archived && !idea.decision_id && !idea.missing_evidence && <section className="case-block">
      <h3>Отклонить предложение</h3>
      <form className="form" onSubmit={(event) => void submit(event)} onKeyDown={(event) => {
        if (event.key === "Escape") { event.stopPropagation(); close(); }
      }}>
        <div className="field"><label htmlFor="reason">Причина</label><textarea ref={reasonInput}
          id="reason" name="reason" defaultValue={draft?.reason} maxLength={2000} required /></div>
        <div className="field"><label htmlFor="condition">Когда вернуться к предложению</label><textarea
          id="condition" name="return_condition" defaultValue={draft?.return_condition} maxLength={2000} required /></div>
        {error && <Notice>{error}</Notice>}
        <div className="actions">
          <button className="button primary" disabled={sending}>{sending ? "Сохраняем…" : "Сохранить отказ"}</button>
          <button className="button secondary" type="button" onClick={close}>Отмена</button>
        </div>
      </form>
    </section>}
  </div>;
}

export function Compare({ id, query }: { id: string; query: URLSearchParams }) {
  const first = useLoad<Idea>(casePath(id, query.get("first")));
  const second = useLoad<Idea>(casePath(id, query.get("second")));
  const { drafts } = useClient();
  const error = first.state === "error" ? first.error : second.state === "error" ? second.error : null;
  return <><Page title="Сравнение редакций" /><section className="stack journal">
    {error != null ? <RequestFailure subject="Сравнение не загрузилось"
      error={error} retry={() => { first.retry(); second.retry(); }} />
      : first.state === "ready" && second.state === "ready" ? <div data-page-ready>
        <h2>{second.data.title}</h2>
        <div className="versions">
          <section><h3>Редакция {first.data.version} · {dateLabel(first.data.published_at)}</h3>
            <p>{first.data.summary}</p><p>{first.data.next_step}</p></section>
          <section><h3>Редакция {second.data.version} · {dateLabel(second.data.published_at)}</h3>
            <p className={first.data.summary !== second.data.summary ? "change" : undefined}>{second.data.summary}</p>
            <p className={first.data.next_step !== second.data.next_step ? "change" : undefined}>{second.data.next_step}</p></section>
        </div>
        {drafts.has(id) && <Notice>Причина сохранена как черновик. Откройте новую редакцию, чтобы принять решение.</Notice>}
        <div className="case-actions actions">
          <Link className="link-button secondary" href={locationFor("journal")}>К решениям</Link>
          <Link className="link-button primary" href={locationFor("idea", {
            id, version: second.data.version, project: query.get("project"),
            decisionForm: drafts.has(id) ? "open" : null,
          })}>Открыть редакцию {second.data.version}</Link>
        </div>
      </div> : <Notice>Загружаем редакции…</Notice>}
  </section></>;
}
