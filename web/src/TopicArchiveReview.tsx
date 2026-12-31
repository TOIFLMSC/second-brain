import { useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import { Link, locationFor } from "./navigation";
import { useLoad, useMutation } from "./state";

type Finding = {
  codex_thread_id?: string | null;
  project_id: string; project: string; title: string; benefit: string; check: string; uncertainty: string;
  citations: { message_id: number; quote: string; origin: string }[];
};
type SourceMessage = { message_id: number; origin: string; body: string; transcript: string | null };
type Review = {
  messages?: SourceMessage[];
  edition: number; anchor_id: number; origin: string; occurred_at: string; forwarded: boolean;
  reply_origin: string | null; body: string; conclusion: string; reviewed: boolean; feedback: string | null;
  findings: Finding[];
};
type Report = {
  state: string; analysis_state: string | null; total: number; done: number; current: Review | null;
};

const dateTime = new Intl.DateTimeFormat("ru", { dateStyle: "medium", timeStyle: "short" });
const watchPath = (sourceId: string) => `/telegram-topic-watch/${encodeURIComponent(sourceId)}`;

const counts = new Intl.PluralRules("ru");

function groupTitle(size: number) {
  const form = counts.select(size);
  return `Группа из ${size} ${form === "one" ? "сообщения" : "сообщений"}`;
}

function SourceText({ message }: { message: SourceMessage }) {
  return <>
    {message.body && <p className="preserve-lines">{message.body}</p>}
    {message.transcript && <p className="preserve-lines"><strong>Распознанный текст изображения</strong>
      <br />{message.transcript}</p>}
    {!message.body && !message.transcript && <p className="origin">Вложение без подписи</p>}
  </>;
}

function ArchiveEntry({ id, item, refresh, announce }: {
  id: string; item: Review; refresh: () => void; announce: (message: string) => void;
}) {
  const mutate = useMutation();
  const messages = item.messages ?? [{ message_id: item.anchor_id, origin: item.origin, body: item.body, transcript: null }];
  const group = messages.length > 1;
  const [feedback, setFeedback] = useState(item.feedback ?? "");
  const [state, setState] = useState<"ready" | "saving" | "saved" | "error">("ready");
  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (state === "saving" || state === "saved") return;
    setState("saving");
    try {
      await mutate(`${watchPath(id)}/${item.anchor_id}/review`, { feedback, edition: item.edition });
      setState("saved");
      announce("Оценка сохранена. Готовим следующий разбор.");
      refresh();
    } catch { setState("error"); }
  };
  const reviewed = item.reviewed || state === "saved";
  return <section className="case-block" aria-labelledby="archive-entry-title">
    <h4 id="archive-entry-title">{group ? groupTitle(messages.length) : `Сообщение ${item.anchor_id}`}</h4>
    {!group && <p className="origin">
      <a href={item.origin} target="_blank" rel="noreferrer">{dateTime.format(new Date(item.occurred_at))} · Telegram</a>
      {item.forwarded && " · Переслано"}{item.reply_origin && <> · <a href={item.reply_origin} target="_blank"
        rel="noreferrer">Сообщение, на которое ответили</a></>}
    </p>}
    <p>{item.conclusion}</p>
    {messages.length > 0 && <details>
      <summary>{group ? "Исходные сообщения" : "Исходное сообщение"}</summary>
      {group ? <ul className="source-preview archive-originals">{messages.map((message) =>
        <li key={message.message_id}>
          <a href={message.origin} target="_blank" rel="noreferrer">Сообщение №{message.message_id} · Telegram</a>
          <SourceText message={message} />
        </li>)}</ul> : <SourceText message={messages[0]} />}
    </details>}
    {item.findings.length > 0 && <div>
      <h4>Применение в проектах</h4>
      <ul className="source-preview">{item.findings.map((finding) => <li key={finding.project_id} className="case-block">
        <p className="archive-project"><Link href={locationFor("projects", { id: finding.project_id })}>{finding.project}</Link></p>
        <strong>{finding.title}</strong>
        <p>{finding.benefit}</p>
        <p><strong>Как проверить</strong> {finding.check}</p>
        {finding.uncertainty && <p className="meta">{finding.uncertainty}</p>}
        {finding.citations.map((citation, index) => <p key={index}>
          <a className="origin" href={citation.origin} target="_blank" rel="noreferrer">{citation.quote}</a>
        </p>)}
        {finding.codex_thread_id && /^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/i.test(finding.codex_thread_id)
          && <a className="archive-codex" href={`codex://threads/${finding.codex_thread_id}`}>
            Продолжить в Codex · {finding.project}
          </a>}
      </li>)}</ul>
    </div>}
    {reviewed ? <p className="meta">Оценка сохранена.</p> : <form className="form" onSubmit={(event) => void submit(event)}>
      <label htmlFor="archive-feedback">Замечание к разбору</label>
      <textarea id="archive-feedback" value={feedback} maxLength={2000}
        onChange={(event) => setFeedback(event.target.value)} />
      <p className="meta">Замечание учитывается в следующем разборе.</p>
      {state === "error" && <p className="notice" role="status">Не удалось сохранить оценку. Повтори отправку.</p>}
      <button className="button primary" disabled={state === "saving"} type="submit">
        {state === "saving" ? "Сохраняем…" : "Сохранить оценку и продолжить"}
      </button>
    </form>}
  </section>;
}

function archiveStatus(report: Report) {
  if (report.state === "waiting") return "Ожидает считывателя для загрузки архива.";
  if (report.state === "unavailable") return "Тема сейчас недоступна.";
  if (report.state === "indexing") return `Загружаем архив. Получено записей: ${report.total}.`;
  if (report.state === "complete") return report.total ? `Разбор завершён. Обработано ${report.done} из ${report.total}.`
    : "В архиве нет доступных сообщений.";
  const progress = `Разобрано сообщений: ${report.done} из ${report.total}.`;
  if (report.analysis_state === "research_budget") return `${progress} Исследование достигло бюджета. Измените его в настройках исследований.`;
  if (report.analysis_state === "codex_interrupted") return `${progress} Разбор прерван. Проверь последний тред проекта в Codex перед повторным запуском. Автоматический повтор остановлен.`;
  if (report.analysis_state === "source_changed") return `${progress} Очередь остановилась: основание текущего разбора недоступно.`;
  if (report.current && !report.current.reviewed) return `${progress} Следующий разбор после твоей оценки.`;
  if (report.analysis_state === "limit") return `${progress} Дневной лимит исчерпан.`;
  if (report.analysis_state === "retry") return `${progress} Разбор ожидает повторной попытки.`;
  if (report.analysis_state === "no_projects") return `${progress} Пока нет подтверждённых проектов.`;
  return `${progress} Готовим следующий разбор.`;
}

export function TopicArchiveReview({ id }: { id: string }) {
  const report = useLoad<Report>(watchPath(id), true);
  const status = useRef<HTMLParagraphElement>(null);
  const refresh = useRef(report.retry);
  const previous = useRef<Report | null>(null);
  const [notice, setNotice] = useState<{ anchor: number; message: string } | null>(null);
  refresh.current = report.retry;
  if (report.state === "ready") previous.current = report.data;
  const value = previous.current;
  const enabled = value !== null && value.state !== "disabled" && value.state !== "complete";
  useEffect(() => {
    if (!enabled) return;
    const timer = window.setInterval(() => refresh.current(), 5000);
    return () => window.clearInterval(timer);
  }, [enabled]);
  if (value === null || value.state === "disabled") return null;
  const entry = value.current;
  const interrupted = ["retry", "limit", "research_budget", "no_projects", "source_changed", "codex_interrupted"].includes(value.analysis_state ?? "");
  const announced = notice && entry?.anchor_id === notice.anchor && !interrupted
    && value.state !== "complete" ? notice.message : null;
  return <section className="case-block" aria-labelledby="archive-title">
    <h3 id="archive-title">Разбор архива</h3>
    <p ref={status} role="status" tabIndex={-1}>{announced ?? archiveStatus(value)}</p>
    {report.state === "error" && <p className="meta">Свежий статус пока недоступен. Текст замечания остался в форме.</p>}
    {entry && <ArchiveEntry key={entry.anchor_id} id={id} item={entry} refresh={report.retry} announce={(message) => {
      setNotice({ anchor: entry.anchor_id, message });
      status.current?.focus();
    }} />}
  </section>;
}
