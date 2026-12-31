import type { MouseEvent, PropsWithChildren } from "react";
import { Link, useNavigation } from "./navigation";
import { messageCount } from "./telegramBatchApi";
import type { BatchMessage, BatchSummary, BatchView } from "./telegramBatchApi";

export type BatchRoute = (values?: Record<string, string | number | null | undefined>) => string;

export const batchClock = new Intl.DateTimeFormat("ru", { timeZone: "Europe/Moscow", timeStyle: "medium" });
const labels = { publication: "Заметка в теме", selection: "Пересылка", comment: "Ответ" };

export function firstLine(message: BatchMessage) {
  return message.text.trim().split(/\r?\n/, 1)[0].slice(0, 160);
}

export function batchCaption(batch: BatchSummary) {
  return `${batch.source_name} · Тема ${batch.topic_id} · ${messageCount(batch.message_count)}`;
}

export function BatchBack({ href, from, children }: PropsWithChildren<{ href: string; from: string }>) {
  const { back } = useNavigation();
  return <Link className="source-link" href={href} onClick={(event) => {
    if (event.button || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    event.preventDefault();
    back(href, from);
  }}>{children}</Link>;
}

export function BatchPanel({ heading, caption, home, ready = true, children }: PropsWithChildren<{
  heading: string; caption?: string; home: string; ready?: boolean;
}>) {
  return <article className="case telegram-batch" aria-labelledby="detail-title" data-page-ready={ready || undefined}>
    <div className="case-inner">
      <div className="mobile-back"><BatchBack href={home} from="inbox">К входящим</BatchBack></div>
      {caption && <p className="trail">{caption}</p>}
      <h2 className="case-title" id="detail-title" tabIndex={-1}>{heading}</h2>
      {children}
    </div>
  </article>;
}

function isReply(message: BatchMessage) {
  return message.intent === "comment" || message.reply_to_message_id !== null;
}

export function BatchTimeline({ rows, context, prefix }: { rows: BatchMessage[]; context: BatchMessage[]; prefix: string }) {
  const id = (message: number) => `batch-${prefix}-${message}`;
  const follow = (event: MouseEvent<HTMLAnchorElement>, message: number) => {
    if (event.button || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    const target = document.getElementById(id(message));
    if (!target) return;
    event.preventDefault();
    const detail = target.querySelector("details");
    if (detail) detail.open = true;
    target.focus();
  };
  return <ol className="batch-timeline">{rows.map((entry) => {
    const parent = context.find((message) => message.message_id === entry.reply_to_message_id);
    return <li id={id(entry.message_id)} key={entry.message_id} tabIndex={-1} className={isReply(entry) ? "batch-reply" : undefined}>
      <p className="meta"><time dateTime={entry.occurred_at}>{batchClock.format(new Date(entry.occurred_at))}</time>
        {(!parent || entry.intent !== "comment") && ` · ${labels[entry.intent]}`}
        {entry.grouped_id && " · Альбом"}
        {parent && <> · Ответ на <a href={`#${id(parent.message_id)}`} id={`${id(entry.message_id)}-parent`}
          onClick={(event) => follow(event, parent.message_id)}>{firstLine(parent)}</a></>}
      </p>
      <details>
        <summary>{firstLine(entry)}</summary>
        <blockquote className="preserve-lines">{entry.text}</blockquote>
        <a className="source-link" href={entry.origin} target="_blank" rel="noreferrer">Открыть сообщение в Telegram</a>
      </details>
    </li>;
  })}</ol>;
}

export function BatchComposition({ batch }: { batch: BatchView }) {
  const series = new Map<number, BatchMessage[]>();
  const replies: BatchMessage[] = [];
  for (const message of batch.messages) {
    if (isReply(message)) replies.push(message);
    else {
      const members = series.get(message.series_id);
      if (members) members.push(message);
      else series.set(message.series_id, [message]);
    }
  }
  return <>
    {[...series].map(([key, rows], index) => <section key={key} className="batch-series">
      <h3>{series.size === 1 ? "Сообщения" : `Серия ${index + 1}`}</h3>
      <BatchTimeline rows={rows} context={batch.messages} prefix="composition" />
    </section>)}
    {!!replies.length && <section className="batch-series"><h3>Ответы в теме</h3>
      <BatchTimeline rows={replies} context={batch.messages} prefix="composition" />
    </section>}
  </>;
}
