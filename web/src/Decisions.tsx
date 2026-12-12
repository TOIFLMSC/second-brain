import type { FormEvent } from "react";
import { dateLabel, withQuery } from "./api";
import type { Decision, Idea } from "./api";
import { Link, locationFor, useNavigation } from "./navigation";
import { Notice, Page, RequestFailure, useLoad } from "./state";

export function DecisionJournal({ query }: { query: URLSearchParams }) {
  const { go } = useNavigation();
  const filters = { q: query.get("q"), date: query.get("date") };
  const result = useLoad<Decision[]>(withQuery("/decisions", filters));
  const search = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const input = new FormData(event.currentTarget);
    go(locationFor("journal", { q: String(input.get("q")).trim(), date: String(input.get("date")) }));
  };
  return <><Page title="Решения" /><section className="stack journal">
    <form className="form inline-form" onSubmit={search}>
      <label>Причина решения<input name="q" type="search" defaultValue={filters.q ?? ""} maxLength={200} /></label>
      <label>Дата решения<input name="date" type="date" defaultValue={filters.date ?? ""} /></label>
      <button className="button secondary">Найти</button>
    </form>
    {result.state === "loading" && <Notice>Загружаем решения…</Notice>}
    {result.state === "error" && <RequestFailure subject="Решения не загрузились"
      error={result.error} retry={result.retry} />}
    {result.state === "ready" && <div data-page-ready>
      {result.data.length > 0 ? <ul className="ledger">
        {result.data.map((decision) => <li key={decision.id}>
          <span className="meta">{dateLabel(decision.decided_at)} · Отклонено</span>
          {decision.title ? <p><Link className="record-link" id={`decision-${decision.id}`}
            href={locationFor("entry", { id: decision.id, ...filters })}>{decision.title}</Link></p>
            : <p>Основание недоступно</p>}
          {decision.reason && <p className="preserve-lines">{decision.reason}</p>}
        </li>)}
      </ul> : <section className="state-box"><h2>Решений не найдено</h2>
        {filters.q || filters.date ? <>
          <p>Фильтр { [filters.q, filters.date].filter(Boolean).join(" · ") }</p>
          <Link className="link-button secondary" href={locationFor("journal")}>Сбросить фильтры</Link>
        </> : <p>Здесь появятся принятые решения.</p>}
      </section>}
    </div>}
  </section></>;
}

export function DecisionEntry({ id, query }: { id: string; query: URLSearchParams }) {
  const { back } = useNavigation();
  const result = useLoad<Decision>(`/decisions/${encodeURIComponent(id)}`);
  const filters = { q: query.get("q"), date: query.get("date") };
  const journal = locationFor("journal", filters);
  return <>
    <Page title={result.state === "ready" ? `Решение от ${dateLabel(result.data.decided_at)}` : "Решение"} />
    <section className="stack">
      {result.state === "loading" && <Notice>Загружаем решение…</Notice>}
      {result.state === "error" && <RequestFailure subject="Решение не загрузилось"
        error={result.error} retry={result.retry} />}
      {result.state === "ready" && <div data-page-ready>
        <p className="meta">{result.data.version && `Редакция ${result.data.version} · `}Отклонено</p>
        <h2>{result.data.title ?? "Основание недоступно"}</h2>
        {result.data.reason && <div className="case-block"><h3>Причина</h3>
          <p className="preserve-lines">{result.data.reason}</p></div>}
        {result.data.return_condition && <div className="case-block"><h3>Когда вернуться</h3>
          <p className="preserve-lines">{result.data.return_condition}</p></div>}
      </div>}
      <div className="case-actions actions">
        <Link className="link-button secondary" href={journal} onClick={(event) => {
          event.preventDefault(); back(journal, "journal");
        }}>К решениям</Link>
        {result.state === "ready" && result.data.idea_id && result.data.version && <Link
          className="link-button primary" href={locationFor("idea", {
            id: result.data.idea_id, version: result.data.version, from: "entry", decision: id, ...filters,
          })}>Открыть редакцию {result.data.version}</Link>}
        {result.state === "ready" && result.data.idea_id && result.data.version &&
          <CompareLink id={result.data.idea_id} version={result.data.version} />}
      </div>
    </section>
  </>;
}

function CompareLink({ id, version }: { id: string; version: number }) {
  const idea = useLoad<Idea>(withQuery(`/ideas/${encodeURIComponent(id)}`, { version }));
  if (idea.state !== "ready" || idea.data.current_version < 2) return null;
  const last = idea.data.current_version;
  return <Link className="link-button secondary" href={locationFor("compare", {
    id, first: version < last ? version : last - 1, second: last,
  })}>Сравнить редакции</Link>;
}
