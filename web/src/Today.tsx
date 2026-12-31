import { useEffect, useRef, useState } from "react";
import { withQuery } from "./api";
import type { Project } from "./api";
import { BriefFeedback } from "./BriefFeedback";
import { Link, locationFor, useNavigation } from "./navigation";
import { Notice, Page, RequestFailure, useLoad } from "./state";

const timezone = "Europe/Moscow";
const localDay = new Intl.DateTimeFormat("sv-SE", { timeZone: timezone });
const localMoment = new Intl.DateTimeFormat("ru", {
  timeZone: timezone, dateStyle: "medium", timeStyle: "short",
});

const coverageLabel = {
  complete: "День проверен", partial: "Проверена часть дня", unknown: "Покрытие не подтверждено",
  paused: "На паузе", unavailable: "Недоступен",
};

const evidenceLabel = {
  primary: "Основная публикация", republish: "Перепубликация", supports: "Подтверждение исходной публикации",
  challenges: "Возражение к исходной публикации", selection: "Отмечено в подборке", comment: "Комментарий",
};

type Evidence = {
  source_id: string;
  revision_id: string;
  observed_at: string;
  origin: string;
  role: keyof typeof evidenceLabel;
  excerpt: string | null;
  returned_after_feedback: boolean;
};

type Card = {
  event_id: string;
  idea_id: string;
  project_name: string;
  version: number;
  title: string;
  summary: string;
  next_step: string;
  counterargument: string | null;
  uncertainty: string | null;
  priority_reasons: string[];
  evidence: Evidence[];
};

type Coverage = {
  source_id: string;
  name: string;
  status: keyof typeof coverageLabel;
  source_kind: "telegram" | "rss";
  reason: string | null;
  covered_from: string | null;
  covered_until: string | null;
  intervals: { covered_from: string; covered_until: string }[];
};

type Brief = {
  as_of: string;
  coverage_complete: boolean;
  coverage: Coverage[];
  cards: Card[];
  selected_card: Card | null;
};

function evidenceId(row: Evidence) {
  return "brief-source-" + row.source_id + "-" + row.revision_id;
}

function sourceName(row: Evidence, coverage: Coverage[]) {
  return coverage.find((source) => source.source_id === row.source_id)?.name ?? new URL(row.origin).hostname;
}

function CoverageStatus({ brief }: { brief: Brief }) {
  const checked = brief.coverage.filter((source) => source.status === "complete").length;
  const summary = brief.coverage_complete ? "Чтение за день подтверждено"
    : brief.coverage.some((source) => source.status === "partial" || source.status === "complete")
      ? "День проверен частично" : "Покрытие дня не подтверждено";
  return <details className="brief-coverage">
    <summary>{summary}{brief.coverage.length > 0 && <span className="meta">
      {checked} из {brief.coverage.length} источников за весь день
    </span>}</summary>
    {brief.coverage.length ? <ul>
      {brief.coverage.map((source) => <li key={source.source_id}>
        <strong>{source.name}</strong> · {source.source_kind === "rss" ? "RSS · " : ""}{coverageLabel[source.status]}
        {source.source_kind === "rss" ? <>
          {source.reason && <span className="meta">{rssCoverageReason[source.reason] ?? "Чтение за выбранный период не подтверждено."}</span>}
          {source.intervals.length > 0 && <ul aria-label="Подтверждённые интервалы чтения RSS">
            {source.intervals.map((window) => <li className="meta" key={window.covered_from}>
              {localMoment.format(new Date(window.covered_from))} — {localMoment.format(new Date(window.covered_until))}
            </li>)}
          </ul>}
        </> : source.covered_from && source.covered_until && <span className="meta">
          {localMoment.format(new Date(source.covered_from))} — {localMoment.format(new Date(source.covered_until))}
        </span>}
      </li>)}
    </ul> : <p>Пока нет подтверждённых интервалов чтения.</p>}
  </details>;
}

const rssCoverageReason: Record<string, string> = {
  rss_pending: "Ожидаем первую успешную проверку.", rss_first: "Первое чтение подтверждено.",
  rss_failed: "Последняя попытка завершилась сбоем.", rss_invalid: "Последний ответ ленты не удалось прочитать.",
  rss_redirect: "Адрес ленты перенаправляет на другой URL.", coverage_gap: "Есть период без подтверждённого чтения.",
  paused: "Проверки приостановлены.", no_grant: "Допуск не подтверждён.",
};

export function Today({ query }: { query: URLSearchParams }) {
  const { go, back, restoring } = useNavigation();
  const today = localDay.format(new Date());
  const day = query.get("day") || today;
  const project = query.get("project");
  const event = query.get("event");
  const idea = query.get("idea");
  const version = query.get("version");
  const asOf = query.get("as_of");
  const [heldCard, setHeldCard] = useState<Pick<Card, "idea_id" | "version"> | null>(null);
  const focused = Boolean(event || idea);
  const source = query.get("source");
  const revision = query.get("revision");
  const returning = query.get("evidence") === "1";
  const evidenceLink = useRef<HTMLAnchorElement>(null);
  const title = useRef<HTMLHeadingElement>(null);
  const restoreOnMount = useRef(restoring);
  const filters = { day, project };
  const home = locationFor("today", filters);
  const projects = useLoad<Project[]>("/projects");
  const result = useLoad<Brief>(withQuery("/brief", {
    day, timezone, project_id: project, event_id: event,
    idea_id: idea ?? heldCard?.idea_id, version: version ?? heldCard?.version, selected_as_of: asOf,
  }), true);
  const current = result.state === "ready"
    ? focused ? result.data.selected_card ?? undefined
      : heldCard ? result.data.selected_card ?? result.data.cards.find((card) => card.idea_id === heldCard.idea_id && card.version === heldCard.version)
      : result.data.cards[0]
    : undefined;
  const selected = current?.evidence.find((item) => item.source_id === source && item.revision_id === revision);
  const ready = result.state === "ready";

  useEffect(() => {
    if (!ready || !focused || restoreOnMount.current) return;
    if (returning && evidenceLink.current) evidenceLink.current.focus({ preventScroll: true });
    else title.current?.focus({ preventScroll: true });
  }, [ready, focused, source, revision, returning]);

  const cutoff = result.state === "ready" ? result.data.as_of : null;
  const cardRoute = (item: Card, anchor = asOf ?? cutoff) => ({
    ...filters, event: item.event_id, idea: item.idea_id, version: item.version,
    as_of: anchor,
  });
  if (source || revision) {
    const destination = current ? locationFor("today", {
      ...cardRoute(current), evidence: 1, returnSource: source, returnRevision: revision,
    }) : home;
    return <section className="stack brief-evidence" aria-labelledby="detail-title">
      {result.state === "loading" && <Page title="Основание карточки" />}
      {result.state === "loading" && <Notice>Загружаем редакцию…</Notice>}
      {result.state === "error" && <RequestFailure subject="Не удалось открыть источник"
        error={result.error} retry={result.retry} />}
      {ready && <div data-page-ready>
        <h2 id="detail-title" ref={title} tabIndex={-1}>{selected && result.state === "ready"
          ? sourceName(selected, result.data.coverage) : "Основание недоступно"}</h2>
        {selected ? <>
          <p className="meta">{evidenceLabel[selected.role]} · {localMoment.format(new Date(selected.observed_at))}</p>
          {selected.excerpt ? <blockquote className="preserve-lines">{selected.excerpt}</blockquote>
            : <p>Для этой редакции доступна ссылка на публикацию.</p>}
          <p><a className="source-link" href={selected.origin} target="_blank" rel="noreferrer">Первоисточник</a></p>
        </> : <p>Доступ к этой редакции больше не подтверждён в обзоре.</p>}
      </div>}
      <Link href={destination} className="link-button secondary"
        onClick={(event) => {
          if (event.button || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
          event.preventDefault();
          back(destination, "today");
        }}>К основанию карточки</Link>
    </section>;
  }

  return <section aria-labelledby="page-title">
    <Page title="Сегодня" action={<div className="actions overview-links">
      <Link className="source-link" id="brief-feedback-history-link" href={locationFor("feedback-history", filters)}>
        История обратной связи
      </Link>
      <Link className="source-link" id="brief-schedule-link" href={locationFor("schedule", filters)}>Расписание обзора</Link>
      <Link className="source-link" id="brief-comparison-link" href={locationFor("brief-comparison", {
        ...filters, returnDay: day,
        day: day === today ? new Date(Date.parse(`${day}T00:00:00Z`) - 86_400_000).toISOString().slice(0, 10) : day,
      })}>Сравнить обзоры</Link>
    </div>} />
    <div className="form brief-filters">
      <div className="field"><label htmlFor="brief-day">День обзора</label>
      <input id="brief-day" type="date" value={day} max={today}
        onChange={(event) => {
          if (event.currentTarget.value) go(locationFor("today", { ...filters, day: event.currentTarget.value }));
        }} /></div>
      <div className="field"><label htmlFor="brief-project">Проект</label>
      <select id="brief-project" value={project ?? ""}
        onChange={(event) => go(locationFor("today", { ...filters, project: event.currentTarget.value }))}>
        <option value="">Все проекты</option>
        {projects.state === "ready" && projects.data.filter((item) =>
          item.confirmed_revision !== null && item.archived_at === null,
        ).map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
      </select></div>
      <p className="meta">Москва · UTC+3</p>
    </div>
    {result.state === "loading" && <Notice>Загружаем обзор…</Notice>}
    {result.state === "error" && <RequestFailure subject="Не удалось открыть обзор"
      error={result.error} retry={result.retry} />}
    {result.state === "ready" && <div data-page-ready>
      <CoverageStatus brief={result.data} />
      {focused && !current && <section className="state-box">
        <h2 id="detail-title" ref={title} tabIndex={-1}>Карточка недоступна</h2>
        <Link href={home} className="link-button secondary">К обзору</Link>
      </section>}
      {!current && !focused && <section className="state-box">
        <h2>{result.data.coverage_complete ? "По проверенным источникам новых сигналов нет" : "Карточек пока нет"}</h2>
        {!result.data.coverage_complete && <p>Часть источников могла остаться непрочитанной.</p>}
      </section>}
      {current && <div className={"split brief-desk" + (focused ? " reading" : "")}>
        <section className="inbox-list" aria-label="Находки дня">
          <ul className="items">
            {result.data.cards.map((item) => <li key={item.event_id}>
              <Link id={"brief-event-" + item.event_id} className="item" href={locationFor("today", cardRoute(item, cutoff))}
                aria-current={current.idea_id === item.idea_id && current.version === item.version ? "true" : undefined}>
                <span className="item-title">{item.title}</span>
                <span className="item-meta">{item.project_name}</span>
              </Link>
            </li>)}
          </ul>
        </section>
        <article className="case brief-card" aria-labelledby="detail-title">
          <h2 className="case-title" id="detail-title" ref={title} tabIndex={-1}>{current.title}</h2>
          <Link className="mobile-back" href={home} onClick={(event) => {
            if (event.button || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
            event.preventDefault();
            back(home, "today");
          }}>К обзору</Link>
          <p className="meta">{current.project_name}</p>
          <p className="lede">{current.summary}</p>
          <section className="case-block">
            <h3>Почему сейчас</h3><p>{current.priority_reasons.join(" · ")}</p>
          </section>
          <section className="case-block">
            <h3>Что проверить</h3><p className="preserve-lines">{current.next_step}</p>
          </section>
          {(current.counterargument || current.uncertainty) && <section className="case-block">
            <h3>Что может помешать</h3>
            {current.counterargument && <p className="preserve-lines">{current.counterargument}</p>}
            {current.uncertainty && <p className="preserve-lines">{current.uncertainty}</p>}
          </section>}
          <details className="source brief-sources" open={returning || undefined} key={current.event_id}>
            <summary>На чём основано · {current.evidence.length}</summary>
            <ul>{current.evidence.map((row) => {
              const exact = query.get("returnSource") === row.source_id && query.get("returnRevision") === row.revision_id;
              return <li key={evidenceId(row)}>
                <span className="meta">{evidenceLabel[row.role]}{row.returned_after_feedback && " · Новое основание"}</span>
                <Link id={evidenceId(row)} ref={exact ? evidenceLink : undefined} className="source-link"
                  href={locationFor("today", {
                    ...cardRoute(current), source: row.source_id, revision: row.revision_id,
                  })}>{sourceName(row, result.data.coverage)}</Link>
              </li>;
            })}</ul>
            <Link id="check-event-grouping" className="source-link"
              href={locationFor("grouping", { day, project, event: current.event_id })}>Проверить группировку</Link>
          </details>
          <div className="case-actions">
            <Link className="link-button secondary" href={locationFor("idea", {
              ...cardRoute(current), id: current.idea_id, from: "today",
            })}>Открыть предложение</Link>
          </div>
          <BriefFeedback key={`${current.idea_id}/${current.version}`} idea={current.idea_id} version={current.version}
            timezone={timezone} onOpen={() => { if (!focused) setHeldCard({ idea_id: current.idea_id, version: current.version }); }}
            onClose={() => {
              setHeldCard(null);
              if (!focused && current.idea_id !== result.data.cards[0]?.idea_id) document.getElementById("page-title")?.focus();
            }}
            onChanged={result.retry} onUpdatedCard={(latestVersion) => {
              const target = locationFor("today", { day: today, project, idea: current.idea_id, version: latestVersion });
              if (target === window.location.search) result.retry();
              else go(target);
            }} />
        </article>
      </div>}
    </div>}
  </section>;
}
