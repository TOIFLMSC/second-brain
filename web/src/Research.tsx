import { UsagePage } from "./ResearchUsage";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import type { FormEvent, ReactNode } from "react";
import { ApiError, withQuery } from "./api";
import { Link, locationFor, useNavigation } from "./navigation";
import { Notice, Page, RequestFailure, useLoad, useMutation } from "./state";
import { Experiment, Original, type Entry, type Brief } from "./ResearchTrial";
import { TelegramPhone, type Chat } from "./TelegramPhone";
import "./research.css";
import "./board.css";
import { InvestigationBoard, Sheet } from "./InvestigationBoard";
import type { BoardData, Filters, Ticket } from "./InvestigationBoard";

const statuses: Record<string, string> = {
  superseded: "Есть новая редакция", open: "На ревью", prospective: "Перспективные идеи", accepted: "В работе", implemented: "Реализовано",
  deferred: "Отложено", declined: "Отклонено", uncertain: "Нужна проверка", inapplicable: "Нет применения",
};
const actions: Record<string, string> = {
  accepted: "Взять в работу", implemented: "Отметить реализованным", deferred: "Отложить",
  declined: "Отклонить", open: "Вернуть на рассмотрение",
};
const profiles: Record<string, string> = {
  "astra-medium": "Astra Medium", "sol-high": "Sol High", "astra-high": "Astra High", "sol-medium": "Sol Medium",
};
const kinds: Record<string, string> = { direct: "Прямое", unexpected: "Неожиданное" };
const date = (value: string) => new Date(value).toLocaleDateString("ru", { day: "numeric", month: "short", year: "numeric" });
type Settings = { version: number; settings: {
  selection: string; investigation: string; second_opinion: boolean; batch_size: number; call_budget: number; token_budget: number;
} };
type Review = { anchor: number; edition: number; date: string; reason: string; return_condition: string; state: string };
type ResearchEvent = {
  experiment?: { kind: string; before?: number; after?: number; total?: number; undetermined?: number; scope?: string };
  practice?: { action: string; path: string };
  relevance?: { level: string; title: string; reason: string; trigger: string };
  supplement?: Brief["trial"]; source_entries?: Entry[]; brief?: Brief | null; priority?: "strong" | "plausible" | "exploratory" | null;
  anchor: number; edition: number; date: string; thread: string | null; archive: string | null;
  revision: number; current_revision: number; verdict: string | null;
  kind: string; conclusion: string; origin: string; repeat: boolean; entry_ids: number[]; hypothesis: string | null;
  profiles: Settings["settings"] | null; opinion: { agrees: boolean; comment: string } | null;
  result: { title: string; benefit: string; check: string; uncertainty: string } | null;
  citations: { message_id: number; origin: string; quote: string }[];
};
type Summary = { id: string; title: string; project: string; state: string };
type DotReview = {
  recommendation: "review" | "prospective" | "defer" | "decline" | "keep" | "duplicate";
  explanation: string; next_step: string; expected_effect: string; evidence: string[];
  needs_codex: boolean; reviewed_at: string;
};
type Detail = Summary & { return_reason?: string; source: string; chat?: Chat; project_id: string; version: number; decisions: Review[]; events: ResearchEvent[]; dot_review?: DotReview };
function options(values: Record<string, string>) {
  return Object.entries(values).map(([key, name]) => <option key={key} value={key}>{name}</option>);
}

const dotRecommendations: Record<DotReview["recommendation"], string> = {
  review: "Предлагает вынести на ревью", prospective: "Видит перспективу", defer: "Предлагает вернуться позже",
  decline: "Предлагает отклонить", keep: "Предлагает оставить", duplicate: "Видит повтор",
};

function DotOpinion({ review }: { review: DotReview }) {
  return <section className="dot-opinion" aria-labelledby="dot-opinion-title">
    <h3 id="dot-opinion-title">Мнение Dot</h3>
    <p className="meta"><time dateTime={review.reviewed_at}>{date(review.reviewed_at)}</time> · <strong>{dotRecommendations[review.recommendation]}</strong></p>
    <p><strong>Почему. </strong>{review.explanation}</p>
    <p><strong>Следующий шаг. </strong>{review.next_step}</p>
    <p><strong>Ожидаемый эффект. </strong>{review.expected_effect}</p>
    {!!review.evidence.length && <div><strong>Основания Dot</strong><ul>{review.evidence.map((item, index) => <li key={index}>{item}</li>)}</ul></div>}
    {review.needs_codex && <p className="meta">Dot считает, что нужна проверка в Codex.</p>}
  </section>;
}

function useWrite(reload: (success: boolean) => void) {
  const post = useMutation();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<number>();
  async function write(path: string, body: unknown) {
    if (busy) return;
    setBusy(true);
    setError(undefined);
    try {
      await post(path, body);
      reload(true);
    } catch (err) {
      const status = err instanceof ApiError ? err.status : 0;
      if (status === 403 || status === 404) reload(false);
      else setError(status);
    } finally { setBusy(false); }
  }
  const warning = error === undefined ? null : error === 409
    ? <Notice action={<button type="button" className="button" onClick={() => reload(false)}>Обновить</button>}>
      Данные изменились. Обновите страницу перед сохранением.</Notice>
    : <Notice>{error === 422 ? "Проверьте заполненные поля." : "Не удалось подтвердить запись. Повторите сохранение."}</Notice>;
  return { write, warning, busy };
}

function SettingsPage({ back }: { back: string }) {
  const load = useLoad<Settings>("/research/settings");
  const [saved, setSaved] = useState(false);
  const { write, warning, busy } = useWrite(success => { setSaved(success); load.retry(); });
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (load.state !== "ready") return;
    const form = new FormData(event.currentTarget);
    void write("/research/settings", { version: load.data.version, settings: {
      selection: form.get("selection"), investigation: form.get("investigation"),
      batch_size: Number(form.get("size")), call_budget: Number(form.get("calls")), token_budget: Number(form.get("tokens")), second_opinion: form.get("opinion") === "on",
    } });
  }
  return <section className="research">
    <Page title="Настройки исследований" action={<Link href={back}>К исследованиям</Link>} />
    {load.state === "loading" ? <Notice>Загружаем настройки…</Notice> : load.state === "error"
      ? <RequestFailure subject="Настройки недоступны" error={load.error} retry={load.retry} />
      : <form className="case form research-settings" data-page-ready onSubmit={submit} onChange={() => setSaved(false)}>
        <p>Codex рассмотрит все подтверждённые проекты с доступной папкой. В каждой партии он ищет прямые и неожиданные применения.</p>
        <label>Отбор проектов<select name="selection" defaultValue={load.data.settings.selection}>{options(profiles)}</select></label>
        <label>Глубокий разбор<select name="investigation" defaultValue={load.data.settings.investigation}>{options(profiles)}</select></label>
        <label>Проектов в партии<input type="number" min={1} max={20} name="size" required defaultValue={load.data.settings.batch_size} /></label>
        <label>Вызовов на исследование<input type="number" name="calls" min={0} max={300} required defaultValue={load.data.settings.call_budget ?? 0} /></label>
        <label>Измеренных токенов на исследование<input type="number" name="tokens" min={0} max={100000000} required defaultValue={load.data.settings.token_budget ?? 0} /></label>
        <p className="meta">0 — без ограничения. Новый вызов не начнётся после достижения бюджета. Уже начатый вызов может превысить потолок. Старые вызовы без данных учитываются только по количеству.</p>
        <label>Второе мнение<select name="opinion" defaultValue={load.data.settings.second_opinion ? "on" : "off"}>
          <option value="off">Выключено</option><option value="on">Astra High</option>
        </select></label>
        <p className="meta">При включении Astra High дополнительно проверяет неожиданные и неоднозначные выводы. Каждая проверка расходует один ход Codex.</p>
        <p>Настройки действуют при следующем исследовании в Codex. Сохранение не переключает рабочую очередь и не запускает разбор архива.</p>
        {warning || (saved && <p role="status">Настройки сохранены.</p>)}
        <div><button disabled={busy} className="button primary">{busy ? "Сохраняем…" : "Сохранить настройки"}</button></div>
      </form>}
  </section>;
}

type Changed = (detail: Detail, state: string) => void;

function DecisionForm({ detail, proposed, saved, retry }: {
  detail: Detail; proposed: string; saved: Changed; retry: () => void;
}) {
  const next = detail.state === "accepted" ? "implemented" : ["open", "uncertain"].includes(detail.state) ? "accepted" : "open";
  const [choice, select] = useState(proposed);
  const [reason, setReason] = useState("");
  const [condition, setCondition] = useState("");
  const pending = useRef("");
  const { write, busy, warning } = useWrite(ok => ok ? saved(detail, pending.current) : retry());
  function submit(state: string) {
    if (busy) return;
    pending.current = state;
    const last = detail.events.at(-1)!;
    void write("/research/" + detail.id + "/decision", {
      version: detail.version, source: detail.source, anchor: last.anchor, edition: last.edition,
      state, reason: choice ? reason.trim() : "", return_condition: state === "deferred" ? condition : "",
    });
  }
  const available = Object.fromEntries(Object.entries(actions).filter(([key]) => key !== detail.state));
  if (!choice) return <div className="research-flow">
    <div className="research-controls">
      <button className="button primary" disabled={busy} onClick={() => submit(next)}>{detail.state === "prospective" ? "Перенести на ревью" : actions[next]}</button>
      {detail.state !== "deferred" && <button className="button" disabled={busy} onClick={() => select("deferred")}>Отложить</button>}
      {detail.state !== "declined" && <button className="button" disabled={busy} onClick={() => select("declined")}>Отклонить</button>}
      <button className="button secondary" disabled={busy} onClick={() => select(next)}>Другие решения</button>
    </div>{warning}
  </div>;
  return <form className="form" onSubmit={event => { event.preventDefault(); submit(choice); }}>
    <label>Действие<select autoFocus disabled={busy} value={choice} onChange={e => select(e.target.value)}>
      {options(available)}
    </select></label>
    <label>Комментарий (необязательно)<textarea value={reason} onChange={e => setReason(e.target.value)}
      maxLength={1000} rows={2} /></label>
    {choice === "deferred" && <label>Когда вернуться к предложению (необязательно)<input value={condition} onChange={e => setCondition(e.target.value)} maxLength={1000} /></label>}
    {warning}
    <div className="research-controls"><button className="button primary" disabled={busy}>
      {busy ? "Сохраняем…" : "Сохранить решение"}</button>
      <button type="button" className="button secondary" disabled={busy} onClick={() => { select(""); setReason(""); setCondition(""); }}>Отмена</button></div>
  </form>;
}

function ThreadLink({ item, project }: { item: ResearchEvent; project: string }) {
  if (item.archive === "archived") return <p>Тред в архиве Codex.</p>;
  if (!item.thread || !/^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/i.test(item.thread)) return null;
  return <div>{item.archive === "unknown" && <p>Codex не подтвердил архивирование.</p>}
    <a className="button" href={"codex://threads/" + item.thread}>Продолжить в Codex · {project}</a></div>;
}

function Sources({ item }: { item: ResearchEvent }) {
  return <div className="research-proof">
    {item.citations.map((c, i) => <p key={i}><a href={c.origin} target="_blank" rel="noreferrer">«{c.quote}»</a></p>)}
  </div>;
}

function Evidence({ item }: { item: ResearchEvent }) {
  return <>
    {item.revision !== item.current_revision && <p className="meta">Проверено по предыдущей версии проекта · {item.revision}</p>}
    {item.verdict === "uncertain" && <p>Вывод требует проверки.</p>}
    <p>{item.conclusion}</p>
    {item.result && <>
      <p>{item.result.benefit}</p>
      <div><h3>Как проверить</h3><p>{item.result.check}</p></div>
      {item.result.uncertainty && <p className="meta">{item.result.uncertainty}</p>}
    </>}
    {item.opinion && <div><h3>Astra High · {item.opinion.agrees ? "согласна" : "есть возражения"}</h3><p>{item.opinion.comment}</p></div>}
  </>;
}

function Reader({ detail, proposed, saved, retry }: {
  detail: Detail; proposed: string; saved: Changed; retry: () => void;
}) {
  useLayoutEffect(() => {
    if (!proposed) document.getElementById("detail-title")?.focus({ preventScroll: true });
  }, [proposed]);
  const history = [...detail.events].reverse();
  const newest = history[0];
  const current = history.find(e => !e.repeat) ?? newest;
  const decisions = [...detail.decisions].reverse();
  const latest = decisions[0];
  const brief = current.brief;
  const clarification = brief?.clarification;
  const priority = current.priority && {
    strong: "Прямое совпадение с задачей", plausible: "Нужно проверить условия", exploratory: "По аналогии",
  }[current.priority];
  const benefit = current.result?.benefit.split(" Основания — ")[0];
  const intro = brief?.change || (benefit && benefit.length < 210 ? benefit : current.conclusion);
  return <article className="case trial-reader">
    <div className="research-flow">
      <p className="meta"><Link href={locationFor("projects", { id: detail.project_id })}>{detail.project}</Link>
        {" · "}{statuses[detail.state]} · {priority || kinds[current.kind] + " применение"}
        <button type="button" className="post-jump" onClick={() => {
          const source = document.getElementById("research-original");
          source?.focus({ preventScroll: true });
          source?.scrollIntoView({ block: "start" });
        }}>К посту ↓</button></p>
      <h2 className="case-title" id="detail-title" tabIndex={-1}>{detail.title}</h2>
      {clarification ? <>
        <p className="meta">Уточнено после проверки проекта</p>
        <p><strong>О чём речь. </strong>{clarification.context}</p>
        <p><strong>Что уже работает. </strong>{clarification.prior}</p>
      </> : <>
        {(brief?.context || (current.practice && brief && current.conclusion !== intro)) &&
          <p><strong>О чём речь. </strong>{brief?.context || current.conclusion}</p>}
        {(detail.return_reason || (current.relevance?.level === "review" && current.relevance.reason)) &&
          <p><strong>Почему сейчас.</strong> {detail.return_reason || current.relevance?.reason}</p>}
      </>}
      {current.revision !== current.current_revision && <p className="meta">Проверено по предыдущей версии проекта · {current.revision}</p>}
      {current.opinion && !current.opinion.agrees && <Notice>Есть возражения · {current.opinion.comment}</Notice>}
      <p>{brief && <strong>Что предлагается. </strong>}{clarification?.change || intro}</p>
      {brief?.trial && <Experiment trial={brief.trial} />}
      {current.supplement && <section><p className="meta">Дополнительная проба · повторный разбор Codex</p>
        <Experiment trial={current.supplement} /></section>}
      {brief && <p><strong>Ожидаемый эффект. </strong>{clarification?.effect || brief.effect}</p>}
      {current.result && <section><h3>Как проверить</h3><p>{clarification?.check || current.result.check}</p>
        {!clarification && !brief?.trial && !current.supplement && <p className="meta">{current.experiment?.kind === "blind_control"
          ? <>На вымышленных примерах верных решений до изменения — {current.experiment.before} из {current.experiment.total}, после — {current.experiment.after} из {current.experiment.total}. {current.experiment.undetermined
            ? "Часть ответов не определена правилами. " : ""}Эффект в проекте ещё не измерен.</>
          : current.experiment?.kind === "local_replay"
          ? current.experiment.scope === "synthetic prototype" ? "Локальный прототип на вымышленных данных." : "Проверено локально на сохранённых данных."
          : "Пока есть только план проверки."}</p>}</section>}
      {clarification ? <p><strong>Почему пока идея. </strong>{clarification.caution}</p> : <>
        {detail.state === "prospective" && current.relevance && <>
          <p><strong>Почему пока идея. </strong>{current.relevance.reason}</p>
          <p><strong>Когда вернуться. </strong>{current.relevance.trigger}</p>
        </>}
        {current.result?.uncertainty && <p className="meta">{current.result.uncertainty}</p>}
      </>}
      {current.practice && <p className="meta">Приём из источника · {current.practice.action}</p>}
      {detail.dot_review && <DotOpinion review={detail.dot_review} />}
      <p><Link href={locationFor("research-usage", { source: detail.source, anchor: String(current.anchor), project: detail.project_id, id: detail.id })}>Расход исследования №{current.anchor}</Link></p>
      <ThreadLink item={current} project={detail.project} />
    </div>
    <aside id="research-original" tabIndex={-1} aria-label="Пост в Telegram">
      <TelegramPhone key={detail.id + ":" + newest.anchor + ":" + newest.edition} family={detail.id} source={detail.source} chat={detail.chat} current={current} repeat={newest !== current ? newest : undefined} />
    </aside>
    <footer className="research-flow">
      {latest && (latest.anchor !== newest.anchor || latest.edition !== newest.edition)
        && <strong>{newest.repeat ? "Появился повтор" : "Появилось новое основание"}</strong>}
      {newest.repeat && <p>{newest.conclusion} Сохранено прежнее решение.</p>}
      {latest && <section><h3>{date(latest.date)} · {statuses[latest.state]}</h3>{latest.reason && <p>{latest.reason}</p>}
        {latest.return_condition && <p>Вернуться к предложению — {latest.return_condition}</p>}</section>}
      {detail.state === "superseded" ? <Notice>В новой редакции этого предложения нет.</Notice> : current.result &&
        <DecisionForm detail={detail} proposed={proposed} saved={saved} retry={retry} />}
    </footer>
    <div className="trial-history research-flow">
      <h3>Ход исследования · {history.length}</h3>
      {history.map(item => <section key={item.anchor + "/" + item.edition}>
        <strong>Сообщение № {item.anchor} · редакция {item.edition + 1} · {kinds[item.kind]} применение</strong>
        {item.profiles && <p className="meta">{profiles[item.profiles.selection]}
          {!item.repeat && " → " + profiles[item.profiles.investigation]}</p>}
        {item !== current ? <>
          {(item.result?.title || item.hypothesis) && <h3>{item.relevance?.title || item.result?.title || item.hypothesis}</h3>}
          {item.repeat ? <p>Повтор без нового треда</p> : <Evidence item={item} />}
          {item.brief?.trial && <Experiment trial={item.brief.trial} />}
          <ThreadLink item={item} project={detail.project} />
          {item !== newest && <Original entries={item.source_entries} origin={item.origin} ids={item.entry_ids} />}
        </> : <>
          {item.hypothesis && item.hypothesis !== detail.title && <p>{item.hypothesis}</p>}
          {item.conclusion !== intro && <p>{item.conclusion}</p>}
          {item.result && item.result.benefit !== intro && <p>{item.result.benefit}</p>}
          {item.opinion?.agrees && <p>Astra High · {item.opinion.comment}</p>}
        </>}
        {item.result && <Sources item={item} />}
      </section>)}
      {decisions.length > 0 && <h3>История решений · {decisions.length}</h3>}
      {decisions.map((d, i) => <section key={i}><strong>{date(d.date)} · {statuses[d.state]}</strong>
        {d.reason && <p>{d.reason}</p>}{d.return_condition && <p>Когда вернуться — {d.return_condition}</p>}</section>)}
    </div>
  </article>;
}

type Undo = { id: string; project: string; body?: Record<string, unknown> };

function feedback(detail: Detail): Undo {
  const event = detail.events.at(-1)!;
  const prior = detail.decisions.at(-1);
  const body = actions[detail.state] || ["uncertain", "prospective"].includes(detail.state) ? {
    version: detail.version + 1, source: detail.source, anchor: event.anchor, edition: event.edition,
    state: detail.state, reason: prior?.state === detail.state ? prior.reason : "",
    return_condition: prior?.state === detail.state ? prior.return_condition : "",
  } : undefined;
  return { id: detail.id, project: detail.project_id, body };
}

function useRevalidate(refresh: () => void) {
  const retry = useRef(refresh);
  retry.current = refresh;
  useEffect(() => {
    const check = () => { if (!document.hidden) retry.current(); };
    const timer = window.setInterval(check, 25000);
    document.addEventListener("visibilitychange", check);
    return () => { window.clearInterval(timer); document.removeEventListener("visibilitychange", check); };
  }, []);
}

function TicketPanel({ id, proposed, saved, close, settings }: {
  id: string; proposed: string; saved: Changed; close: () => void; settings: ReactNode;
}) {
  const load = useLoad<{ detail: Detail }>(withQuery("/research", { id }), true);
  useRevalidate(load.retry);
  return <Sheet reader label="Исследование" close={close} extra={settings}>
    {load.state === "loading" ? <Notice>Загружаем карточку…</Notice> : load.state === "error"
      ? <RequestFailure subject="Не удалось открыть карточку" error={load.error} retry={load.retry} />
      : <Reader key={load.data.detail.version + "/" + load.data.detail.events.length} detail={load.data.detail} proposed={proposed} saved={saved} retry={load.retry} />}
  </Sheet>;
}

export function Research({ query }: { query: URLSearchParams }) {
  const filters: Filters = { q: query.get("q") || "", project: query.get("project") || "",
    state: query.get("state") || "", kind: query.get("kind") || "" };
  const id = query.get("id") || "";
  if (query.get("view") === "research-usage") return <UsagePage query={query} />;
  if (query.get("view") === "research-settings") return <SettingsPage back={locationFor("research", { ...filters, id })} />;
  return <Library key={JSON.stringify([filters.q, filters.state, filters.kind])} filters={filters} id={id} />;
}

function Library({ filters, id }: { filters: Filters; id: string }) {
  const { go, back, location } = useNavigation();
  const [undo, setUndo] = useState<Undo>();
  const [proposed, propose] = useState("");
  const [stage, move] = useState("open");
  const [selected, select] = useState("");
  const [page, setPage] = useState(1);
  const [dialog, show] = useState("");
  const [returnTo, focus] = useState("");
  const load = useLoad<BoardData>(withQuery("/research", {
    kanban: 1, q: filters.q, state: filters.state, kind: filters.kind, page,
  }), true);
  const board = load.state === "ready" ? load.data : undefined;
  const previousBoard = useRef<BoardData | undefined>(undefined);
  const { write, warning, busy } = useWrite(() => {
    previousBoard.current = board;
    if (undo) { move(String(undo.body?.state || "open")); focus("research-" + undo.id); }
    setUndo(undefined); load.retry();
  });
  useRevalidate(load.retry);
  useLayoutEffect(() => {
    if (id || !returnTo || !board || board === previousBoard.current) return;
    previousBoard.current = undefined;
    const item = document.getElementById(returnTo);
    item?.closest("details")?.setAttribute("open", "");
    (item?.getClientRects().length ? item : document.querySelector<HTMLElement>(".project-rail [aria-selected=true]"))?.focus();
    focus("");
  }, [id, returnTo, board, location]);
  function open(item: Ticket, desired = "") {
    propose(desired); select(item.project_id); setUndo(undefined); focus("research-" + item.id);
    go(locationFor("research", { ...filters, project: item.project_id, id: item.id }));
  }
  function close() {
    propose(""); focus("research-" + id); load.retry();
    back(locationFor("research", filters), "research");
  }
  function saved(detail: Detail, state: string) {
    previousBoard.current = board;
    setUndo(feedback(detail)); propose(""); move(filters.state || state);
    focus("research-" + detail.id);
    go(locationFor("research", { ...filters, project: detail.project_id }), true);
    load.retry();
  }
  const settings = <div className="research-actions"><Link className="button secondary" href={locationFor("research-usage", {})}>Расход</Link>
    <Link className="button secondary" href={locationFor("research-settings", { ...filters, id })}>Настройки</Link></div>;
  return <section className="research kanban">
    <Page title="Исследования" action={id ? undefined : settings} />
    {load.state === "loading" ? <Notice>Загружаем исследования…</Notice> : load.state === "error"
      ? <RequestFailure subject="Не удалось загрузить исследования" error={load.error} retry={load.retry} />
      : <div data-page-ready>
        {load.data.states.includes("limit") && <Notice>Достигнут дневной лимит разборов.</Notice>}
        {load.data.states.includes("research_budget") && <Notice>Исследование достигло бюджета. Чтобы продолжить, измените бюджет в настройках.</Notice>}
        {load.data.states.includes("codex_interrupted") && <Notice>Исследование прервано. Требуется проверка треда Codex.</Notice>}
        {load.data.states.includes("retry") && <Notice>Обработка остановилась. Ожидается повторная попытка.</Notice>}
        <InvestigationBoard data={load.data} filters={{ ...filters, project: filters.project || (load.data.projects[selected] ? selected : "") }} statuses={statuses} stage={stage} move={move}
          open={open} page={page} setPage={setPage} panel={dialog} show={show}>
          {undo && undo.project === filters.project && load.data.projects[undo.project] &&
            <div className="research-controls saved" role="status">Решение сохранено.
              {undo.body && <button className="bare" disabled={busy} onClick={() => void write("/research/" + undo.id + "/decision", undo.body)}>Отменить</button>}
            </div>}
          {warning}
        </InvestigationBoard>
        {id && <TicketPanel key={id} id={id} proposed={proposed} saved={saved} close={close} settings={settings} />}
      </div>}
  </section>;
}
