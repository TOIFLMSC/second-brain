import { useEffect, useRef, useState } from "react";
import type { MouseEvent } from "react";
import { ApiError, request, withQuery } from "./api";
import { Link, locationFor, useNavigation } from "./navigation";
import { Notice, Page, RequestFailure, useClient, useLoad, useMutation } from "./state";

const api = "/brief/grouping";
const roleNames = {
  primary: "Первичная публикация", republish: "Перепубликация", selection: "Отмечено в подборке", comment: "Комментарий",
  supports: "Независимое подтверждение", challenges: "Независимое возражение",
};
const reasons = {
  original: "", explicit: "Связано вручную", forward: "Связано автоматически по первоисточнику",
  reply: "Ответ на сообщение", same_publication: "Совпадает с подтверждённой публикацией", detached: "Связь разъединена",
};
const moment = new Intl.DateTimeFormat("ru", { timeZone: "Europe/Moscow", dateStyle: "medium", timeStyle: "short" });
type Edition = { source_id: string; revision_id: string };
type Material = Edition & {
  source_name: string; title: string | null; origin: string; observed_at: string; role: keyof typeof roleNames;
  cause: keyof typeof reasons; target: Edition | null; can_detach: boolean;
};
type EventView = { event_id: string; materials: Material[]; has_proposal: boolean };
type Draft = { event_id: string; project_id: string | null; member: Edition };
type Preview = { before: EventView; remaining: EventView; separated: EventView; fingerprint: string };
type Plan = { draft: Draft; fingerprint: string };
type Receipt = {
  id: string; sequence: number; action: "detach" | "undo"; event_id: string; separated_event_id: string;
  member: Edition; recorded_at: string; undo_id: string | null; undone: boolean;
};
type Evidence = { origin: string; body: string | null; observed_at: string };
type RouteValues = Record<string, string | number | null | undefined>;
type Route = (step?: string, values?: RouteValues) => string;
type Command = { id: string; draft?: Draft; fingerprint?: string; receipt_id?: string };

function editionId(edition: Edition) { return `${edition.source_id}-${edition.revision_id}`; }
function materialName(item: Material) { return item.title ?? item.source_name; }

function MaterialList({ event, route, selected, select }: {
  event: EventView; route: Route; selected?: string; select?: (edition: Material) => void;
}) {
  return <ul className="items grouping-materials">{event.materials.map((item) => {
    const id = editionId(item);
    const targetId = item.target ? editionId(item.target) : null;
    const target = event.materials.find((candidate) => editionId(candidate) === targetId);
    const caption = <span><strong>{materialName(item)}</strong>
      <span className="meta">{roleNames[item.role]}{item.title ? ` · ${item.source_name}` : ""} · {moment.format(new Date(item.observed_at))}</span></span>;
    return <li key={id}>
      {select && item.can_detach ? <label className="grouping-choice"><input id={`group-choice-${id}`} type="radio" name="event-edition"
        checked={selected === id} onChange={() => select(item)} />{caption}</label> : caption}
      {reasons[item.cause] && <span className="meta">{reasons[item.cause]}{target && ` · ${materialName(target)}`}</span>}
      <Link id={`group-edition-${id}`} className="source-link" aria-label={`Открыть редакцию · ${materialName(item)}`}
        href={route("evidence", { source: item.source_id, revision: item.revision_id })}>Открыть редакцию</Link>
    </li>;
  })}</ul>;
}

function BackLink({ href, from, children }: { href: string; from: string; children: string }) {
  const { back } = useNavigation();
  return <Link href={href} className="link-button secondary" onClick={(event: MouseEvent<HTMLAnchorElement>) => {
    if (event.button || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    event.preventDefault(); back(href, from);
  }}>{children}</Link>;
}

function CommandPanel({ path, command, label, onReceipt, onStale }: {
  path: string; command: Omit<Command, "id">; label: string; onReceipt: (receipt: Receipt) => void; onStale?: () => void;
}) {
  const mutate = useMutation();
  const [phase, setPhase] = useState<"ready" | "working" | "unknown" | "missing" | "stale">("ready");
  const saved = useRef<Command | null>(null);
  const working = useRef(false);
  const active = useRef(true);
  useEffect(() => { active.current = true; return () => { active.current = false; }; }, []);
  const action = async (reconcile: boolean) => {
    if (working.current) return;
    working.current = true;
    saved.current ??= { ...command, id: crypto.randomUUID() };
    setPhase("working");
    try {
      const receipt = reconcile ? await mutate<Receipt>(`${api}/receipts/${saved.current.id}`, undefined, "GET")
        : await mutate<Receipt>(path, saved.current);
      if (active.current) { setPhase("ready"); onReceipt(receipt); }
    } catch (error) {
      if (!active.current) return;
      if (reconcile && error instanceof ApiError && error.status === 404) setPhase("missing");
      else if (!reconcile && error instanceof ApiError && [403, 404, 409].includes(error.status)) {
        setPhase("stale"); onStale?.();
      }
      else setPhase("unknown");
    } finally { working.current = false; }
  };
  if (phase === "working") return <Notice>Проверяем квитанцию…</Notice>;
  if (phase === "stale") return <Notice>Редакция или связь изменилась. Откройте актуальный состав.</Notice>;
  if (phase === "unknown" || phase === "missing") return <Notice action={<button className="button secondary" onClick={() => void action(phase === "unknown")}>
    {phase === "unknown" ? "Проверить состояние" : "Повторить отправку"}
  </button>}>{phase === "unknown" ? "Сохранение не подтверждено." : "Квитанция пока не найдена."}</Notice>;
  return <button className="button primary" onClick={() => void action(false)}>{label}</button>;
}

function CurrentGroup({ eventId, project, route, overview, selected, select, onPlan, resultView, focusSelection, onFocus }: {
  eventId: string; project: string | null; route: Route; overview: string;
  selected: Material | null; select: (item: Material) => void; onPlan: (item: Plan) => void;
  resultView: boolean; focusSelection: boolean; onFocus: () => void;
}) {
  const read = useLoad<EventView>(withQuery(`${api}/${encodeURIComponent(eventId)}`, { project_id: project }));
  const mutate = useMutation();
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState(false);
  const active = useRef(true);
  useEffect(() => { active.current = true; return () => { active.current = false; }; }, []);
  const current = read.state === "ready" ? read.data : null;
  const chosen = selected && current?.materials.find((item) => item.can_detach && editionId(item) === editionId(selected));
  useEffect(() => {
    if (!focusSelection || !current) return;
    if (chosen) document.getElementById(`group-choice-${editionId(chosen)}`)?.focus();
    onFocus();
  }, [focusSelection, current, chosen, onFocus]);
  const preview = async () => {
    if (!current || !chosen || busy) return;
    setBusy(true); setProblem(false);
    const draft: Draft = { event_id: current.event_id, member: { source_id: chosen.source_id, revision_id: chosen.revision_id }, project_id: project };
    try {
      const result = await mutate<Preview>(`${api}/preview`, draft);
      if (active.current) onPlan({ draft, fingerprint: result.fingerprint });
    } catch { if (active.current) setProblem(true); }
    finally { if (active.current) setBusy(false); }
  };

  return <>
    <Page title={resultView ? "Материалы события" : "Группировка события"} />
    {read.state === "loading" && <Notice>Загружаем состав…</Notice>}
    {read.state === "error" && <RequestFailure subject="Событие недоступно" error={read.error} retry={read.retry} />}
    {current && <section className="stack grouping-layout" data-page-ready>
      <p>Материалов в событии · {current.materials.length}</p>
      {current.materials.some((item) => item.can_detach) ? <fieldset>
        <legend>Выберите редакцию для разъединения</legend>
        <MaterialList event={current} route={route} selected={chosen ? editionId(chosen) : undefined} select={select} />
      </fieldset> : <MaterialList event={current} route={route} />}
      {problem && <Notice action={<button className="button secondary" onClick={read.retry}>Обновить состав</button>}>
        Предпросмотр недоступен. Проверьте актуальный состав и повторите.
      </Notice>}
      <div className="actions grouping-actions">
        {current.materials.some((item) => item.can_detach) && <button className="button primary" id="grouping-preview-action"
          disabled={!chosen || busy} onClick={() => void preview()}>{busy ? "Проверяем состав…" : "Посмотреть состав"}</button>}
        <Link href={route("history")} className="link-button secondary" id="grouping-history">История группировки</Link>
      </div>
    </section>}
    <div className="actions grouping-actions">
      {resultView && <BackLink href={route()} from="grouping">К группировке</BackLink>}
      <BackLink href={overview} from="today">К обзору</BackLink>
    </div>
  </>;
}

function GroupPreview({ plan, route, onReceipt, onEscape }: {
  plan: Plan; route: Route; onReceipt: (receipt: Receipt) => void; onEscape: () => void;
}) {
  const [fresh, setFresh] = useState<Preview | null>(null);
  const [unavailable, setUnavailable] = useState(false);
  const { csrf, expire } = useClient();
  const { back } = useNavigation();
  const member = fresh?.before.materials.find((item) => editionId(item) === editionId(plan.draft.member));
  useEffect(() => {
    const controller = new AbortController();
    setUnavailable(false); setFresh(null);
    request<Preview>(`${api}/preview`, { method: "POST", csrf, body: plan.draft, signal: controller.signal }).then(
      (data) => {
        if (controller.signal.aborted) return;
        if (plan.fingerprint !== data.fingerprint) setUnavailable(true);
        else setFresh(data);
      },
      (error: unknown) => {
        if (controller.signal.aborted) return;
        if (error instanceof ApiError && error.status === 401) expire();
        else setUnavailable(true);
      },
    );
    return () => controller.abort();
  }, [plan, csrf, expire]);
  return <section onKeyDown={(event) => {
    if (event.key === "Escape") { event.preventDefault(); onEscape(); back(route(), "grouping"); }
  }}>
    <Page title="Проверить состав" />
    {!fresh && !unavailable && <Notice>Сверяем актуальные редакции…</Notice>}
    {unavailable && <div className="stack" data-page-ready><Notice>Состав обновился. Выберите актуальную редакцию.</Notice>
      <Link href={route()} className="link-button secondary">Открыть актуальный состав</Link></div>}
    {fresh && <section className="stack grouping-layout" data-page-ready>
      {member && <p><strong>Разъединяем</strong> «{materialName(member)}» · {moment.format(new Date(member.observed_at))}</p>}
      <p>Материалов до разъединения · {fresh.before.materials.length}</p>
      <div className="grouping-comparison">
        <section><h2>Останутся в исходном событии</h2><MaterialList event={fresh.remaining} route={route} /></section>
        <section><h2>Перейдут в отдельное событие</h2><MaterialList event={fresh.separated} route={route} />
          {!fresh.separated.has_proposal && <p>Для отдельного события пока нет предложения.</p>}
        </section>
      </div>
      <div className="actions grouping-actions">
        <CommandPanel path={api} command={{ draft: plan.draft, fingerprint: fresh.fingerprint }} label="Разъединить" onReceipt={onReceipt}
          onStale={() => { setFresh(null); setUnavailable(true); }} />
        <BackLink href={route()} from="grouping">К выбору редакции</BackLink>
      </div>
    </section>}
  </section>;
}

function GroupingRecord({ id, route, overview }: { id: string; route: Route; overview: string }) {
  const result = useLoad<Receipt>(`${api}/receipts/${encodeURIComponent(id)}`);
  if (result.state === "loading") return <><Page title="Квитанция группировки" /><Notice>Загружаем квитанцию…</Notice></>;
  if (result.state === "error") return <><Page title="Квитанция группировки" />
    <RequestFailure subject="Квитанция недоступна" error={result.error} retry={result.retry} />
    <Link href={route("history")} className="link-button secondary">История группировки</Link>
  </>;
  const receipt = result.data;
  const cancelled = receipt.undone || receipt.action === "undo";
  return <>
    <Page title={cancelled ? "Разъединение отменено" : "Разъединение сохранено"} />
    <section className="stack grouping-layout" data-page-ready>
      <h2>Квитанция {receipt.sequence}</h2>
      <p className="meta">{moment.format(new Date(receipt.recorded_at))}</p>
      <Link className="source-link" id="group-receipt-evidence"
        href={route("evidence", { source: receipt.member.source_id, revision: receipt.member.revision_id })}>Открыть точную редакцию</Link>
      {!cancelled && <div className="actions grouping-actions">
        <CommandPanel path={`${api}/undo`} command={{ receipt_id: receipt.id }} label="Отменить разъединение" onReceipt={result.retry} />
        <Link id="open-original-group" href={route("event", { event: receipt.event_id })} className="link-button secondary">Открыть исходное событие</Link>
        <Link id="open-separated-group" href={route("event", { event: receipt.separated_event_id })} className="link-button secondary">Открыть отдельное событие</Link>
      </div>}
      <div className="actions grouping-actions">
        <Link href={route("history")} className="link-button secondary">История группировки</Link>
        <BackLink href={overview} from="today">К обзору</BackLink>
      </div>
    </section>
  </>;
}

function GroupingHistory({ route, overview }: { route: Route; overview: string }) {
  const [before, setBefore] = useState<number | null>(null);
  const result = useLoad<Receipt[]>(withQuery(`${api}/receipts/history`, { before }));
  return <>
    <Page title="История группировки" />
    {result.state === "loading" && <Notice>Загружаем историю…</Notice>}
    {result.state === "error" && <RequestFailure subject="История недоступна" error={result.error} retry={result.retry} />}
    {result.state === "ready" && <section className="stack grouping-layout" data-page-ready>
      {!result.data.length && <p>На этой странице пока нет действий.</p>}
      <ul className="items grouping-materials">{result.data.map((receipt) => <li key={receipt.id}>
        <Link id={`group-receipt-${receipt.id}`} href={route("receipt", { receipt: receipt.id })} className="source-link">Квитанция {receipt.sequence}</Link>
        <span className="meta">{receipt.undone || receipt.action === "undo" ? "Отменено" : "Подтверждено"} · {moment.format(new Date(receipt.recorded_at))}</span>
      </li>)}</ul>
      <div className="actions grouping-actions">
        {before !== null && <button className="button secondary" onClick={() => setBefore(null)}>К последним действиям</button>}
        {result.data.length === 25 && <button className="button secondary" onClick={() => setBefore(result.data[24].sequence)}>Более ранние действия</button>}
        <BackLink href={route()} from="grouping">К группировке</BackLink>
        <BackLink href={overview} from="today">К обзору</BackLink>
      </div>
    </section>}
  </>;
}

function GroupingEvidence({ source, revision, route }: { source: string; revision: string; route: Route }) {
  const result = useLoad<Evidence>(`/evidence/${encodeURIComponent(source)}/${encodeURIComponent(revision)}`);
  return <>
    <Page title="Редакция публикации" />
    {result.state === "loading" && <Notice>Загружаем редакцию…</Notice>}
    {result.state === "error" && <RequestFailure subject="Редакция недоступна" error={result.error} retry={result.retry} />}
    {result.state === "ready" && <section className="stack grouping-layout" data-page-ready>
      <h2>{new URL(result.data.origin).hostname}</h2><p className="meta">{moment.format(new Date(result.data.observed_at))}</p>
      {result.data.body ? <blockquote className="preserve-lines">{result.data.body}</blockquote> : <p>Для этой редакции доступна ссылка на публикацию.</p>}
      <p><a href={result.data.origin} className="source-link" target="_blank" rel="noreferrer">Первоисточник</a></p>
    </section>}
    <BackLink href={route()} from="grouping">К материалам события</BackLink>
  </>;
}

export function Grouping({ query }: { query: URLSearchParams }) {
  const { go } = useNavigation();
  const [selection, setSelection] = useState<Material | null>(null);
  const [plan, setPlan] = useState<Plan | null>(null);
  const [focusSelection, setFocusSelection] = useState(false);
  const day = query.get("day"), project = query.get("project"), event = query.get("event") ?? "", step = query.get("step");
  const route: Route = (next, args = {}) => locationFor("grouping", { day, project, event, step: next, ...args });
  const overview = locationFor("today", { day, project });

  return <section className="grouping-layout" aria-labelledby="page-title">
    {step === "preview" ? plan && plan.draft.event_id === event ? <GroupPreview plan={plan} route={route} onEscape={() => setFocusSelection(true)}
      onReceipt={(receipt) => { setPlan(null); setSelection(null); go(route("receipt", { receipt: receipt.id }), true); }} />
      : <><Page title="Проверить состав" /><Notice>Выберите актуальную редакцию для предпросмотра.</Notice>
        <Link href={route()} className="link-button secondary">Открыть актуальный состав</Link></>
      : step === "receipt" ? <GroupingRecord key={query.get("receipt")} id={query.get("receipt") ?? ""} route={route} overview={overview} />
      : step === "history" ? <GroupingHistory route={route} overview={overview} />
      : step === "evidence" ? <GroupingEvidence source={query.get("source") ?? ""} revision={query.get("revision") ?? ""} route={route} />
      : <CurrentGroup key={event} eventId={event} project={project} route={route} overview={overview}
        selected={selection} select={setSelection} resultView={step === "event"} focusSelection={focusSelection} onFocus={() => setFocusSelection(false)}
        onPlan={(approved) => { setPlan(approved); go(route("preview")); }} />}
  </section>;
}
