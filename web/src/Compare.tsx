import { useEffect, useRef, useState } from "react";
import { ApiError, dateLabel } from "./api";
import { Link, locationFor, useNavigation } from "./navigation";
import { Notice, Page, RequestFailure, useLoad, useMutation } from "./state";

const moscowDay = new Intl.DateTimeFormat("sv-SE", { timeZone: "Europe/Moscow" });
const dimensions = [
  ["novelty", "Новизна"], ["correctness", "Верность"],
  ["relevance", "Связь с проектом"], ["actionable", "Возможность действия"],
] as const;
const answers = { yes: "Да", partial: "Частично", no: "Нет" } as const;
const choices = {
  a: "Вариант А", b: "Вариант Б", tie: "Ничья", skipped: "Пропустить оценку", unmatched: "День несопоставим",
} as const;
type Dimension = typeof dimensions[number][0];
type Rating = keyof typeof answers;
type Choice = keyof typeof choices;
type Card = { id: string; title: string; summary: string; source_id: string; revision_id: string };
type Vote = { id: string } & Record<Dimension, Rating | null>;
type Receipt = { id: string; saved_at: string; choice: Choice; ratings: Vote[]; project_arm: "a" | "b" | null };
type Comparison = { id: string; day: string; state: "ready" | "quiet" | "incomplete"; a: Card[]; b: Card[]; receipt: Receipt | null };
type Draft = { values: Record<string, Vote>; choice: Choice | "" };
type Command = { action_id: string; comparison_id: string; choice: Choice; ratings: Vote[]; active_seconds: number; longest_pause_seconds: number };
type Timing = { active: number; longestPause: number; hiddenAt: number | null };
type WindowObservation = { due_at: string; version: number; state: string; delivered_at: string | null;
  marked_at: string | null; important: boolean | null; coverage_complete: boolean | null;
  known_delay: string | null; observed_pc_offline: [string, string] | null;
  last_source_sync: string | null; queue_recovered_at: string | null };
type ArmScore = { shown: number; rated: number; useful: number };
type Report = {
  calendar_days: number; missing_days: number; quiet_days: number; incomplete_days: number; incomparable_days: number;
  skipped_days: number; unrated_days: number; comparable_days: number; tied_days: number; first_ten_project_wins: number;
  project: ArmScore; control: ArmScore;
  median_active_seconds: number | null; measured_days: number; long_pause_days: number;
  cost: string | null; cost_unit: string | null; cost_per_useful_decision: string | null; useful_decisions: number; confirmed_useful_decisions: number;
  documented_outcomes: number; holdout_cases: number; holdout_hits: number;
  delivery: { important: number; important_confirmed_pc_delay: number; important_unknown_delay: number };
  recommendation: "continue" | "extend" | "revise" | "search_only" | "stop";
};

function fromStorage<T>(key: string) {
  try { return JSON.parse(sessionStorage.getItem(key) ?? "null") as T | null; }
  catch { return null; }
}

function saveStorage(key: string, value: unknown) {
  try { if (value === null) sessionStorage.removeItem(key); else sessionStorage.setItem(key, JSON.stringify(value)); }
  catch { /* The open form still works when browser storage is disabled. */ }
}

function ReceiptNote({ receipt }: { receipt: string }) {
  const key = `second-brain:pilot-note:${receipt}`;
  const [note, setNote] = useState(() => {
    try { return localStorage.getItem(key) ?? ""; } catch { return ""; }
  });
  const [status, setStatus] = useState<string | null>(null);
  return <form className="form" onSubmit={(event) => {
    event.preventDefault();
    const text = note.trim();
    if (!text) return;
    try {
      localStorage.setItem(key, text);
      setStatus("Уточнение сохранено на этом устройстве отдельно от оценки сравнения.");
    } catch { setStatus("Браузер ограничил хранилище. Уточнение пока не сохранено."); }
  }}>
    <label>Уточнение после раскрытия<textarea required maxLength={400} rows={3} value={note}
      onChange={(event) => { setNote(event.target.value); setStatus(null); }} /></label>
    <div><button className="button secondary">Сохранить уточнение</button></div>
    {status && <Notice>{status}</Notice>}
  </form>;
}

function useComparisonTime(key: string, active: boolean) {
  const timing = useRef<Timing>(fromStorage<Timing>(key) ?? { active: 0, longestPause: 0, hiddenAt: null });
  const since = useRef<number | null>(null);
  useEffect(() => {
    if (!active) return;
    const show = () => {
      if (since.current !== null) return;
      if (timing.current.hiddenAt !== null) timing.current.longestPause = Math.max(
        timing.current.longestPause, (Date.now() - timing.current.hiddenAt) / 1000,
      );
      timing.current.hiddenAt = null;
      since.current = performance.now();
    };
    const hide = () => {
      if (since.current !== null) timing.current.active += (performance.now() - since.current) / 1000;
      if (timing.current.hiddenAt === null) timing.current.hiddenAt = Date.now();
      since.current = null;
      saveStorage(key, timing.current);
    };
    const change = () => { if (document.visibilityState === "visible") show(); else hide(); };
    change();
    document.addEventListener("visibilitychange", change);
    window.addEventListener("pagehide", hide);
    return () => { hide(); document.removeEventListener("visibilitychange", change); window.removeEventListener("pagehide", hide); };
  }, [key, active]);
  return () => ({
    active_seconds: Math.min(86_400, Math.floor(timing.current.active + (since.current === null ? 0 : (performance.now() - since.current) / 1000))),
    longest_pause_seconds: Math.min(86_400, Math.floor(timing.current.longestPause)),
  });
}

function complete(vote?: Vote) {
  return Boolean(vote && dimensions.every(([dimension]) => vote[dimension] !== null));
}

function CompareEvidence({ card, back, onDenied }: { card: Card; back: () => void; onDenied: () => void }) {
  const result = useLoad<{ body: string | null; origin: string }>(`/evidence/${card.source_id}/${card.revision_id}`);
  const title = useRef<HTMLHeadingElement>(null);
  useEffect(() => { title.current?.focus(); }, []);
  useEffect(() => {
    if (result.state === "error" && result.error instanceof ApiError && [403, 404].includes(result.error.status)) onDenied();
  }, [result.state]);
  return <section className="case-block stack" aria-labelledby="comparison-evidence-title">
    <h2 id="comparison-evidence-title" tabIndex={-1} ref={title}>Первичное основание</h2>
    {result.state === "loading" && <Notice>Загружаем редакцию…</Notice>}
    {result.state === "error" && <RequestFailure subject="Основание недоступно" error={result.error} retry={result.retry} />}
    {result.state === "ready" && <>
      {result.data.body && <blockquote className="preserve-lines">{result.data.body}</blockquote>}
      <a href={result.data.origin} target="_blank" rel="noreferrer" className="source-link">Первоисточник</a>
    </>}
    <div><button className="button secondary" onClick={back}>К оценке</button></div>
  </section>;
}

function ComparisonRating({ initial, endpoint, refresh }: { initial: Comparison; endpoint: string; refresh: () => void }) {
  const draftKey = `second-brain:pilot-vote:${initial.id}`;
  const sentKey = `${draftKey}:sent`;
  const mutate = useMutation();
  const [draft, setDraft] = useState<Draft>(() => fromStorage<Draft>(draftKey) ?? { values: {}, choice: "" });
  const [pending, setPending] = useState<Command | null>(() => fromStorage<Command>(sentKey));
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const [source, setSource] = useState<Card | null>(null);
  const focusBack = useRef<HTMLElement | null>(null);
  const receiptHeading = useRef<HTMLHeadingElement>(null);
  const cards = [...initial.a, ...initial.b];
  const rated = cards.filter((card) => complete(draft.values[card.id])).length;
  const measuredTime = useComparisonTime(`${draftKey}:timing`, initial.state === "ready" && !initial.receipt);

  useEffect(() => {
    if (initial.receipt) {
      saveStorage(draftKey, null);
      saveStorage(sentKey, null);
      saveStorage(`${draftKey}:timing`, null);
      receiptHeading.current?.focus();
    } else saveStorage(draftKey, draft);
  }, [draftKey, sentKey, initial.receipt?.id, draft]);
  useEffect(() => { if (initial.state !== "ready") setSource(null); }, [initial.state]);

  const submit = async () => {
    if (busy) return;
    if (!pending && !draft.choice) { setMessage("Выберите вариант, ничью или причину пропуска."); return; }
    if (!pending && ["a", "b", "tie"].includes(draft.choice) && rated !== cards.length) {
      setMessage("Заполните оценки обоих вариантов, пропустите оценку или отметьте день несопоставимым."); return;
    }
    const choice = draft.choice;
    if (!pending && !choice) return;
    const command: Command = pending ?? {
      action_id: crypto.randomUUID(), comparison_id: initial.id, choice: choice as Choice,
      ratings: cards.flatMap((card) => draft.values[card.id] ? [draft.values[card.id]] : []),
      ...measuredTime(),
    };
    saveStorage(sentKey, command);
    setPending(command);
    setBusy(true);
    setMessage("Сверяем оценку…");
    try { await mutate(`${endpoint}/vote`, command); refresh(); }
    catch (error) {
      if (error instanceof ApiError && [403, 404, 409, 422].includes(error.status)) {
        saveStorage(sentKey, null);
        setPending(null);
        setMessage("Сохранение не подтверждено. Проверьте актуальность сравнения.");
        refresh();
      } else setMessage("Ответ не получен. Сверьте отправленную оценку.");
    } finally { setBusy(false); }
  };

  if (initial.state !== "ready") return <div data-page-ready className="stack">
    <Notice>{initial.state === "quiet" ? "Чтение завершено. Подходящих событий за день не было."
      : "Сравнение недоступно. Для этого дня не хватает материалов или часть редакций больше недоступна."}</Notice>
    {initial.receipt && <p className="meta">Квитанция сохранена · {dateLabel(initial.receipt.saved_at)}</p>}
  </div>;

  if (initial.receipt) return <section className="stack" data-page-ready>
    <h2 tabIndex={-1} ref={receiptHeading}>Оценка сохранена</h2>
    <p>{choices[initial.receipt.choice]} · {dateLabel(initial.receipt.saved_at)}</p>
    <p>{initial.receipt.project_arm ? `Вариант ${initial.receipt.project_arm === "a" ? "А" : "Б"} — обзор по вопросам проектов.`
      : initial.receipt.choice === "skipped" ? "Режимы скрыты. День учтён как пропуск оценки владельцем."
      : "Режимы скрыты. День исключён из сравнения."}</p>
    <p className="meta">Оценено {initial.receipt.ratings.filter(complete).length} из {cards.length} карточек</p>
    {initial.receipt.project_arm && <ol className="ledger">{initial.receipt.ratings.map((rating) => {
      const card = cards.find((entry) => entry.id === rating.id);
      return card && <li key={card.id}><h3>{card.title}</h3><p className="meta">Редакция {card.revision_id}</p>
        <p>{dimensions.map(([dimension, label]) => `${label} — ${rating[dimension] ? answers[rating[dimension]] : "Без оценки"}`).join(" · ")}</p></li>;
    })}</ol>}
    {initial.receipt.project_arm && <ReceiptNote receipt={initial.receipt.id} />}
  </section>;

  const arms = [["a", "А", initial.a], ["b", "Б", initial.b]] as const;
  const focus = (id: string) => {
    const target = document.getElementById(id);
    target?.focus({ preventScroll: true });
    target?.scrollIntoView({ block: "start" });
  };
  return <section className="stack" data-page-ready>
    <Notice>Два варианта из одного набора событий. Оцените оба перед раскрытием.</Notice>
    <nav className="actions pilot-jump" aria-label="Сравнение">
      {[["variant-a", "Вариант А"], ["variant-b", "Вариант Б"], ["pilot-rating", "Оценить"]].map(([id, label]) =>
        <a key={id} href={`#${id}`} onClick={(event) => { event.preventDefault(); focus(id); }}>{label}</a>)}
    </nav>
    <div className="pilot-columns">{arms.map(([arm, letter, items]) => <section key={arm} className="stack pilot-variant">
      <h2 id={`variant-${arm}`} tabIndex={-1}>Вариант {letter}</h2>
      {items.map((card) => <article key={card.id} className="stack pilot-card"><h3>{card.title}</h3>
        <p>{card.summary}</p><div><button className="button secondary" onClick={(event) => {
          focusBack.current = event.currentTarget; setSource(card);
        }}>Первичное основание</button></div></article>)}
    </section>)}</div>
    {source && <CompareEvidence card={source} onDenied={() => { setSource(null); refresh(); }} back={() => {
      setSource(null); requestAnimationFrame(() => focusBack.current?.focus());
    }} />}
    <form className="form" onSubmit={(event) => { event.preventDefault(); void submit(); }}>
      <h2 tabIndex={-1} id="pilot-rating">Оценка карточек</h2>
      <div className="pilot-columns">{arms.map(([arm, letter, items]) => <div key={arm} className="stack">
        {items.map((card) => <fieldset key={card.id} className="pilot-ratings" disabled={pending !== null}>
          <legend>{letter} · {card.title}</legend>
          {dimensions.map(([dimension, label]) => <label key={dimension}>{label}<select
            value={draft.values[card.id]?.[dimension] ?? ""} onChange={(event) => {
              const value = (event.target.value || null) as Rating | null;
              setDraft((previous) => {
                const vote = previous.values[card.id] ?? { id: card.id, novelty: null, correctness: null, relevance: null, actionable: null };
                return { ...previous, values: { ...previous.values, [card.id]: { ...vote, [dimension]: value } } };
              });
            }}><option value="">Без оценки</option>{Object.entries(answers).map(([value, name]) =>
              <option value={value} key={value}>{name}</option>)}</select></label>)}
        </fieldset>)}
      </div>)}</div>
      <fieldset className="actions pilot-choice" disabled={pending !== null}><legend>Какой вариант помог больше?</legend>
        {Object.entries(choices).map(([value, label]) => <label key={value}><input type="radio" name="choice"
          checked={draft.choice === value} onChange={() => setDraft((previous) => ({ ...previous, choice: value as Choice }))} />{label}</label>)}
      </fieldset>
      <p className="meta" role="status">Оценено {rated} из {cards.length} карточек</p>
      {message && <Notice>{message}</Notice>}
      <div><button className="button primary" disabled={busy}>{pending ? "Сверить сохранение" : "Сохранить оценку"}</button></div>
    </form>
  </section>;
}

const outcomes = {
  continue: "Продолжить пилот", extend: "Продлить сравнение", revise: "Переработать вопросы проектов",
  search_only: "Использовать поиск по запросу", stop: "Остановить передачу",
};

function PilotReport({ day }: { day: string }) {
  const result = useLoad<Report>(`/brief/comparisons/report/${encodeURIComponent(day)}`);
  const title = useRef<HTMLHeadingElement>(null);
  useEffect(() => { title.current?.focus(); }, []);
  const report = result.state === "ready" ? result.data : null;
  const amounts = report && [
    ["Период наблюдения", `${report.calendar_days - report.missing_days} из ${report.calendar_days} дней содержат данные · по ${day}`],
    ["Оценки проектного обзора", `${report.project.rated} из ${report.project.shown}`],
    ["Оценки общего обзора", `${report.control.rated} из ${report.control.shown}`],
    ["Полезные карточки проекта", `${report.project.useful} из ${report.project.rated}`],
    ["Победы проектного обзора", `${report.first_ten_project_wins} из ${Math.min(report.comparable_days, 10)}`],
    ["Ничьи", `${report.tied_days} из ${report.comparable_days}`],
    ["Дни с неполным покрытием", report.incomplete_days], ["Несопоставимые дни", report.incomparable_days],
    ["Дни без оценки", `${report.skipped_days} пропущено владельцем · ${report.unrated_days} без ответа`],
    ["Тихие дни после полного чтения", report.quiet_days], ["Дни без данных в наблюдаемом периоде", report.missing_days],
    ["Медиана активного просмотра", report.median_active_seconds === null ? "Данных пока нет" : `${report.median_active_seconds} с · ${report.measured_days} дней`],
    ["Дни с длинной паузой", report.long_pause_days],
    ["Расход на обзоры", report.cost === null ? "Данных пока нет" : `${report.cost} ${report.cost_unit ?? ""}`],
    ["Полезные решения с подтверждённым эффектом", report.confirmed_useful_decisions],
    ["Стоимость полезного решения", report.useful_decisions === 0 ? "Нет полезных решений" : report.cost_per_useful_decision === null
      ? "Расходы пока неизвестны" : `${report.cost} / ${report.useful_decisions} = ${report.cost_per_useful_decision} ${report.cost_unit ?? ""}`],
    ["Задокументированные исходы", report.documented_outcomes],
    ["Отложенные поисковые вопросы", `${report.holdout_hits} ответов в первых пяти результатах из ${report.holdout_cases}`],
    ["Важные окна с подтверждённым выключением ПК", `${report.delivery.important_confirmed_pc_delay} из ${report.delivery.important}`],
    ["Важные окна с неизвестной причиной задержки", report.delivery.important_unknown_delay],
  ];
  return <section className="case-block stack" aria-labelledby="pilot-report-title">
    <h2 id="pilot-report-title" tabIndex={-1} ref={title}>Результаты пилота</h2>
    {result.state === "loading" && <Notice>Считаем накопленные результаты…</Notice>}
    {result.state === "error" && <RequestFailure subject="Отчёт недоступен" error={result.error} retry={result.retry} />}
    {report && amounts && <><p className="lede">{outcomes[report.recommendation]}</p>
      <dl className="pilot-stats">{amounts.map(([label, amount]) => <div key={label}><dt>{label}</dt><dd>{amount}</dd></div>)}</dl>
      <p className="meta">В оценке постоянно включённого узла учитываются только подтверждённые простои компьютера для заранее отмеченных важных окон.</p>
    </>}
  </section>;
}

function PilotDetails({ endpoint, day }: { endpoint: string; day: string }) {
  const result = useLoad<WindowObservation | null>(`${endpoint}/window`);
  const mutate = useMutation();
  const [report, openReport] = useState(false);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const window = result.state === "ready" ? result.data : null;
  const mark = async (important: boolean) => {
    if (busy || !window) return;
    setBusy(true);
    setMessage(null);
    try { await mutate(`${endpoint}/window`, { important, version: window.version, due_at: window.due_at }); result.retry(); }
    catch { setMessage("Не удалось подтвердить отметку. Проверьте текущее окно."); result.retry(); }
    finally { setBusy(false); }
  };
  const stateLabel: Record<string, string> = {
    pending: "Ожидается", sent: "Доставлено", quiet: "Тихий день", gap: "Неполное чтение", missed: "Окно пропущено",
    unavailable: "Доставка недоступна", unknown: "Исход доставки неизвестен",
  };
  const causes: Record<string, string> = {
    pc_offline: "Компьютер был выключен", network: "Сеть", telegram: "Telegram", model: "Модель", unknown: "Причина неизвестна",
  };
  return <section className="case-block stack" aria-labelledby="pilot-window-title">
    <h2 id="pilot-window-title">Журнал доставки</h2>
    {result.state === "loading" && <Notice>Загружаем окно доставки…</Notice>}
    {result.state === "error" && <RequestFailure subject="Окно доставки недоступно" error={result.error} retry={result.retry} />}
    {result.state === "ready" && !window && <p>Для выбранного дня окно доставки не зарегистрировано.</p>}
    {window && <>
      <dl className="pilot-stats">
        <div><dt>Запланировано</dt><dd>{dateLabel(window.due_at)}</dd></div>
        <div><dt>Состояние</dt><dd>{stateLabel[window.state] ?? "Неизвестно"}</dd></div>
        {window.delivered_at && <div><dt>Доставлено</dt><dd>{dateLabel(window.delivered_at)}</dd></div>}
        <div><dt>Покрытие чтения</dt><dd>{window.coverage_complete === null ? "Нет подтверждения" : window.coverage_complete ? "Чтение подтверждено" : "Неполное чтение"}</dd></div>
        <div><dt>Последнее успешное чтение</dt><dd>{window.last_source_sync ? dateLabel(window.last_source_sync) : "Время не подтверждено"}</dd></div>
        <div><dt>Важность окна</dt><dd>{window.important === null ? "Не отмечена" : `${window.important ? "Важно" : "Неважно"} · ${dateLabel(window.marked_at!)}`}</dd></div>
        {(window.known_delay || ["unknown", "missed", "unavailable"].includes(window.state)) &&
          <div><dt>Причина задержки</dt><dd>{causes[window.known_delay ?? "unknown"]}</dd></div>}
        {window.observed_pc_offline && <div><dt>Подтверждённый простой</dt><dd>{window.observed_pc_offline.map(dateLabel).join(" — ")}</dd></div>}
        {window.queue_recovered_at && <div><dt>Очередь готова</dt><dd>{dateLabel(window.queue_recovered_at)}</dd></div>}
      </dl>
      {window.state === "pending" && new Date(window.due_at).getTime() > Date.now() && <div className="actions">
        <button className="button secondary" disabled={busy || window.important === true} onClick={() => void mark(true)}>Отметить этот обзор как важный</button>
        <button className="button secondary" disabled={busy || window.important === false} onClick={() => void mark(false)}>Отметить как неважный</button>
      </div>}
      {message && <Notice>{message}</Notice>}
    </>}
    <div><button className="button secondary" onClick={() => openReport(true)} hidden={report}>Посмотреть показатели пилота</button></div>
    {report && <PilotReport day={day} />}
  </section>;
}

export function PilotComparison({ query }: { query: URLSearchParams }) {
  const today = moscowDay.format(new Date());
  const latestClosed = new Date(Date.parse(`${today}T00:00:00Z`) - 86_400_000).toISOString().slice(0, 10);
  const day = query.get("day") || latestClosed;
  const returnDay = query.get("returnDay");
  const project = query.get("project");
  const endpoint = `/brief/comparisons/${encodeURIComponent(day)}`;
  const result = useLoad<Comparison>(endpoint, true);
  const mutate = useMutation();
  const { back, go } = useNavigation();
  const [error, setError] = useState<string | null>(null);
  const [preparing, setPreparing] = useState(false);
  const refresh = result.retry;
  const destination = locationFor("today", { day: returnDay, project });
  useEffect(() => {
    const check = () => { if (document.visibilityState === "visible") refresh(); };
    const timer = window.setInterval(check, 15_000);
    document.addEventListener("visibilitychange", check);
    window.addEventListener("focus", check);
    return () => { window.clearInterval(timer); document.removeEventListener("visibilitychange", check); window.removeEventListener("focus", check); };
  }, [endpoint]);
  const missing = result.state === "error" && result.error instanceof ApiError && result.error.status === 404;
  return <section className="stack pilot-comparison">
    <Page title="Сравнение обзоров" />
    <p className="meta">{day}</p>
    <div><Link href={destination} className="link-button secondary" onClick={(event) => {
      if (event.button || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
      event.preventDefault(); back(destination, "today");
    }}>К обзору</Link></div>
    <form className="form comparison-date" onSubmit={(event) => {
      event.preventDefault();
      const selected = new FormData(event.currentTarget).get("day");
      if (typeof selected === "string" && selected && selected !== day && selected <= latestClosed) {
        go(locationFor("brief-comparison", { day: selected, returnDay, project }), true);
      }
    }}>
      <div className="field">
        <label htmlFor="comparison-day">День сравнения</label>
        <input id="comparison-day" name="day" type="date" defaultValue={day} max={latestClosed} required />
      </div>
      <button className="button secondary" type="submit">Открыть день</button>
    </form>
    {result.state === "loading" && <Notice>Загружаем сравнение…</Notice>}
    {missing && <section className="stack" data-page-ready>
      <h2>Сравнение за день ещё не подготовлено</h2>
      <p>Оба варианта будут собраны из доступных материалов за указанный день.</p>
      {error && <Notice>{error}</Notice>}
      <div><button className="button primary" disabled={preparing} onClick={() => {
        setPreparing(true);
        setError(null);
        void mutate(endpoint, {}).then(refresh).catch((failure: unknown) => setError(failure instanceof ApiError && failure.status === 409
          ? "Сравнение можно подготовить после закрытия дня."
          : "Подготовить сравнение не удалось. Повторите попытку.")).finally(() => setPreparing(false));
      }}>{preparing ? "Готовим варианты…" : "Подготовить варианты"}</button></div>
    </section>}
    {result.state === "ready" && <ComparisonRating initial={result.data} key={result.data.id} endpoint={endpoint} refresh={refresh} />}
    {result.state === "error" && !missing && <RequestFailure subject="Не удалось открыть сравнение" error={result.error} retry={refresh} />}
    <PilotDetails day={day} endpoint={endpoint} />
  </section>;
}
