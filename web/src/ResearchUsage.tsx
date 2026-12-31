import { Link, locationFor } from "./navigation";
import { Notice, Page, RequestFailure, useLoad } from "./state";
import { withQuery } from "./api";

type Totals = { total: number | null; input: number | null; cached: number | null; output: number | null; reasoning: number | null; cache_write: number | null };
type Stage = { stage: string; model: string; effort: string; calls: number; measured: number; tokens: number | null };
type SnapshotWindow = { bucket: string; window: string; used: number; minutes: number; reset: number };
type Window = SnapshotWindow & { after: number; after_reset: number; delta: number | null };
type Run = {
  source: string; name: string; anchor: number; edition: number; run_id: string | null; day: string;
  started: string | null; ended: string | null; calls: number; measured: number; completed: number;
  totals: Totals; stages: Stage[]; limits: Window[];
  before_windows?: SnapshotWindow[]; after_windows?: SnapshotWindow[];
  recommendations: number | null; per_recommendation: number | null; before_at: string | null; after_at: string | null;
};

const number = (value: number | null) => value === null ? "—" : value.toLocaleString("ru-RU");
const time = (value: string | number) => new Date(typeof value === "number" ? value * 1000 : value).toLocaleString("ru-RU");
const stages: Record<string, string> = { publication: "Публикация", practices: "Извлечение приёмов", selection: "Отбор проектов",
  match: "Сопоставление", screen: "Отбор гипотез", deep: "Глубокий разбор", trial: "Проба", critic: "Критик",
  mockup: "Правки макета", final: "Итоговый отбор", return: "Условие возврата", analysis: "Анализ", other: "Другой этап" };

function RunUsage({ run }: { run: Run }) {
  const partial = run.completed < run.calls;
  return <article className="usage-run">
    <h2>{run.name} · №{run.anchor}</h2>
    <p className="meta">{run.edition === 0 ? "Основной разбор" : run.edition > 0 ? "Повтор " + run.edition
      : run.edition === -70 ? "Проверка условия возврата" : "Сравнительный запуск " + Math.abs(run.edition)}
      {" · "}{run.started ? time(run.started) : run.day}</p>
    <div className="usage-grid">
      <div><span>Всего токенов</span><strong>{number(run.totals.total)}</strong>
        <small>{run.measured} из {run.calls} вызовов измерено{partial ? " · неполный учёт" : ""}</small></div>
      <div><span>Вызовов Codex</span><strong>{number(run.calls)}</strong><small>Завершено с измерением {run.completed}</small></div>
      <div><span>Рекомендаций к показу</span><strong>{number(run.recommendations)}</strong><small>{run.per_recommendation === null ? "Расход на рекомендацию —" : number(run.per_recommendation) + " токенов на рекомендацию"}</small></div>
    </div>
    {run.measured > 0 ? <dl className="usage-metrics">
      <div><dt>Вход</dt><dd>{number(run.totals.input)}</dd></div>
      <div><dt>Из входа — кеш</dt><dd>{number(run.totals.cached)}</dd></div>
      <div><dt>Выход</dt><dd>{number(run.totals.output)}</dd></div>
      <div><dt>Из выхода — reasoning</dt><dd>{number(run.totals.reasoning)}</dd></div>
    </dl> : <p className="meta">Телеметрия токенов отсутствует.</p>}
    <section><h3>Общий лимит аккаунта</h3>
      {run.limits.length ? run.limits.map(w => <p key={w.bucket + w.window}>
        {w.bucket} · {w.minutes % 1440 === 0 ? w.minutes / 1440 + " дн." : w.minutes % 60 === 0 ? w.minutes / 60 + " ч." : w.minutes + " мин."}
        {" · "}{number(w.used)}% → {number(w.after)}% {w.delta !== null ? "(" + (w.delta > 0 ? "+" : "") + number(w.delta) + " п.п.)" : "· сравнение недоступно (окно или счётчик изменился)"}
        <small className="usage-reset">Сброс {time(w.after_reset)}</small>
      </p>) : <p className="meta">Сравнение недоступно. Нет двух сопоставимых снимков.</p>}
      {(["before", "after"] as const).flatMap(side => (run[side + "_windows" as "before_windows" | "after_windows"] || [])
        .filter(w => !run.limits.some(l => l.bucket === w.bucket && l.window === w.window))
        .map(w => <p key={side + w.bucket + w.window}>{side === "before" ? "До" : "После"} · {w.bucket} · {number(w.used)}%
          <small className="usage-reset">Окно {w.minutes} мин. · сброс {time(w.reset)}</small></p>))}
      {run.before_at && run.after_at && <p className="meta">{time(run.before_at)} — {time(run.after_at)}. Включает активность других чатов.</p>}
    </section>
    {run.stages.length > 0 && <details><summary>Этапы и модели</summary>
      <ul className="usage-stage-list">{run.stages.map(s => <li key={s.stage + s.model + s.effort}>
        <span>{stages[s.stage] || s.stage}<small>{s.model} · {s.effort}</small></span>
        <span>{number(s.tokens)} токенов<small>Измерено {s.measured} из {s.calls}</small></span>
      </li>)}</ul>
    </details>}
  </article>;
}

export function UsagePage({ query }: { query: URLSearchParams }) {
  const source = query.get("source") || "", anchor = query.get("anchor") || "";
  const page = Math.max(1, Number(query.get("page")) || 1);
  const load = useLoad<{items: Run[]; total: number}>(withQuery("/research/usage", { source, anchor, page }));
  const back = locationFor("research", { project: query.get("project") || "", id: query.get("id") || "" });
  const toPage = (n: number) => locationFor("research-usage", { source, anchor, page: String(n),
    project: query.get("project") || "", id: query.get("id") || "" });
  return <section className="research usage-page">
    <Page title="Расход исследований" action={<Link className="button secondary" href={back}>К исследованиям</Link>} />
    <p>Токены по запускам Codex. Изменение лимита отражает активность всего аккаунта за время исследования.</p>
    {anchor && <p>Сообщение №{anchor} · <Link href={locationFor("research-usage", {})}>Все исследования</Link></p>}
    {load.state === "loading" ? <Notice>Загружаем расход…</Notice> : load.state === "error" ?
      <RequestFailure subject="Не удалось загрузить расход" error={load.error} retry={load.retry} /> :
      <div data-page-ready>
        {!load.data.items.length ? <Notice>В этой выборке ещё нет вызовов Codex.</Notice> :
          load.data.items.map(run => <RunUsage key={[run.source, run.anchor, run.edition, run.run_id].join("/")} run={run} />)}
        <nav className="research-actions" aria-label="Страницы расхода">
          {page > 1 && <Link className="button secondary" href={toPage(page-1)}>Назад</Link>}
          {page*30 < load.data.total && <Link className="button secondary" href={toPage(page+1)}>Далее</Link>}
        </nav>
      </div>}
  </section>;
}
