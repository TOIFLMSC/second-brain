import type { ReactNode } from "react";
import "./trial.css";

type Row = { before: string; after: string; hint: string | null };
type Measurement = { size: number; queries: number; runs: number; before_us: number; after_us: number };
type Trial = { scenario: string; basis: string } & (
  { kind: "screen"; rows: Row[] } | { kind: "concept"; requirement: string; rows: Row[] } |
  { kind: "lookup" | "membership" | "deduplicate"; measurement: Measurement }
);
type Clarification = { context: string; prior: string; change: string; effect: string; check: string; caution: string };
export type Brief = { change: string; effect: string; trial: Trial | null; context?: string; clarification?: Clarification };
type Mark = { start: number; end: number; kind: "strong" | "em" | "s" | "u" | "code" | "link"; href: string | null };
export type Entry = {
  marks?: Mark[];
  message_id: number; origin: string; occurred_at: string; forwarded: boolean; body: string;
  reply_to: number | null; reply_origin: string | null; has_photo: boolean; transcript: string | null;
};

const operations = {
  lookup: [["Поиск по списку", "next((v for k, v in records if k == q), None)"],
    ["Индекс по уникальному ключу", "index = dict(records)\nindex.get(q)"]],
  membership: [["Поиск по списку", "q in keys"], ["Множество", "members = set(keys)\nq in members"]],
  deduplicate: [["Проверка каждого значения", "if value not in unique:\n    unique.append(value)"],
    ["С сохранением порядка", "list(dict.fromkeys(stream))"]],
};
const format = new Intl.NumberFormat("ru", { maximumFractionDigits: 2 });

export function Experiment({ trial }: { trial: Trial }) {
  if (trial.kind === "screen" || trial.kind === "concept") return <section className="trial">
    <h3>{trial.scenario}</h3>
    {trial.kind === "concept" ? <p className="meta">Два макета по требованию «{trial.requirement}»</p>
      : <p className="meta">Макет по материалам проекта · пример на одинаковых данных</p>}
    <div className="trial-pair">{(["before", "after"] as const).map(side =>
      <div className="trial-version" key={side}>
        <strong>{trial.kind === "concept" ? side === "before" ? "Вариант А" : "Вариант Б"
          : side === "before" ? "До" : "После"}</strong>
        {trial.rows.map((row, i) => <div key={i} className="trial-row">{row[side]}
          {side === "after" && row.hint && <small>{row.hint}</small>}</div>)}
      </div>)}</div>
    <p className="meta">Основание · {trial.basis}</p>
  </section>;
  const m = trial.measurement;
  const batch = trial.kind === "deduplicate" ? (m.size + m.queries) + " значений с повторами"
    : m.queries + " запросов по " + m.size + " ключам с учётом построения индекса";
  const max = Math.max(1, m.before_us, m.after_us);
  return <section className="trial">
    <h3>{trial.scenario}</h3>
    <p className="meta">Микротест Python · синтетические данные · {batch}</p>
    <div className="trial-pair">{operations[trial.kind].map(([label, snippet], i) => {
      const time = i ? m.after_us : m.before_us;
      return <div className="trial-version" key={label}>
        <strong>{i ? "После" : "До"} · {label}</strong>
        <div className="trial-track"><div style={{width: (100 * time / max) + "%"}} /></div>
        <b>{format.format(time)} мкс</b><pre>{snippet}</pre>
      </div>;
    })}</div>
    <p>Ответы совпали. Показана медиана за {m.runs} прогонов. Скорость самого проекта ещё нужно измерить.</p>
    <p className="meta">Основание · {trial.basis}</p>
  </section>;
}

export function formatted({ body, marks }: Entry) {
  if (!marks?.length) return body;
  const cuts = [...new Set([0, body.length, ...marks.flatMap(m => [m.start, m.end])])].sort((a, b) => a - b);
  return cuts.slice(1).map((end, i) => {
    const active = marks.filter(m => m.start <= cuts[i] && m.end >= end);
    let part: ReactNode = body.slice(cuts[i], end);
    for (const { kind: Tag } of active) {
      if (["strong", "em", "s", "u", "code"].includes(Tag)) part = <Tag>{part}</Tag>;
    }
    const url = active.find(m => m.kind === "link")?.href;
    return url && /^https?:\/\//i.test(url)
      ? <a key={end} target="_blank" rel="noreferrer" href={url}>{part}</a>
      : <span key={end}>{part}</span>;
  });
}

export function Original({ entries, origin, ids }: { entries?: Entry[]; origin: string; ids: number[] }) {
  return <section className="original">
    {entries?.length ? entries.map(m => <div className="original-entry" key={m.message_id}>
      <div className="meta">
        <a href={m.origin} target="_blank" rel="noreferrer">Telegram · № {m.message_id}</a>
        {" · "}{new Date(m.occurred_at).toLocaleString("ru", { dateStyle: "medium", timeStyle: "short" })}
        {m.forwarded && " · Пересылка"}
        {m.reply_to && <> · {m.reply_origin ? <a href={m.reply_origin} target="_blank" rel="noreferrer">
          Ответ на № {m.reply_to}</a> : "Ответ на № " + m.reply_to}</>}
      </div>
      {m.body && <p dir="auto">{formatted(m)}</p>}
      {(m.has_photo || !m.body) && <a href={m.origin} target="_blank" rel="noreferrer">
        {m.has_photo ? "Посмотреть фото в Telegram" : "Открыть оригинал в Telegram"}</a>}
      {m.transcript && <div><strong>Распознанный текст</strong><p>{m.transcript}</p></div>}
    </div>) : <a href={origin} target="_blank" rel="noreferrer">Telegram · № {ids.join(", ")}</a>}
  </section>;
}
