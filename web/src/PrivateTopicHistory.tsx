import { useLayoutEffect, useRef, useState } from "react";
import { ApiError } from "./api";
import { Link, locationFor } from "./navigation";
import { useMutation } from "./state";

type TopicMessage = {
  id: number; occurred_at: string; origin: string; body: string;
  forwarded: boolean; reply_to: number | null; reply_origin: string | null;
};
type State = { kind: "idle" | "loading" } | { kind: "error"; message: string; code?: string | null }
  | { kind: "ready"; items: TopicMessage[] };

function readError(error: unknown) {
  if (error instanceof ApiError) {
    if (error.code === "telegram_topic_changed") return "Тема изменилась. Обновите карточку.";
    if (error.code === "telegram_topic_lookup_incomplete") {
      return "Найдите этот чат в каталоге Telegram, чтобы считыватель снова его увидел.";
    }
    if (error.status === 404 || error.code === "telegram_topic_unavailable") {
      return "Тема недоступна через текущую сессию Telegram.";
    }
    if (error.code?.startsWith("telegram_session_")) return "Сессия Telegram недоступна.";
    if (error.status === 429) return "Telegram ограничил запросы. Повторите позже.";
  }
  return "Не удалось прочитать тему. Проверьте подключение и повторите.";
}

const time = new Intl.DateTimeFormat("ru", { dateStyle: "medium", timeStyle: "short" });

export function PrivateTopicHistory({ id, generation, managing, reload }: {
  id: string; generation: number; managing: boolean; reload: () => void;
}) {
  const mutate = useMutation();
  const [state, setState] = useState<State>({ kind: "idle" });
  const action = useRef<HTMLButtonElement>(null);
  const title = useRef<HTMLHeadingElement>(null);
  const announced = useRef(state);
  useLayoutEffect(() => {
    if (announced.current === state) return;
    announced.current = state;
    if (managing) return;
    if (state.kind === "error") action.current?.focus();
    if (state.kind === "ready") title.current?.focus();
  }, [state, managing]);

  const read = async () => {
    setState({ kind: "loading" });
    try {
      const { items } = await mutate<{ items: TopicMessage[] }>(
        `/sources/catalog/private-history/${encodeURIComponent(id)}`, { generation },
      );
      setState({ kind: "ready", items });
    } catch (error) {
      setState({ kind: "error", message: readError(error), code: error instanceof ApiError ? error.code : null });
    }
  };

  const refresh = state.kind === "error" && state.code === "telegram_topic_changed";
  return <>
    {!managing && <div className="actions case-actions">
      <button className="button primary" type="button" ref={action} disabled={state.kind === "loading"}
        onClick={() => refresh ? reload() : void read()}>
        {refresh ? "Обновить карточку" : state.kind === "error" ? "Повторить" : state.kind === "ready" ? "Обновить сообщения"
          : "Прочитать последние сообщения"}
      </button>
      {state.kind === "error" && state.code === "telegram_topic_lookup_incomplete"
        && <Link className="link-button secondary" href={locationFor("source-catalog")}>Открыть каталог Telegram</Link>}
    </div>}
    {state.kind === "loading" && <p role="status">Читаем тему…</p>}
    {state.kind === "error" && <p className="notice" role="status">{state.message}</p>}
    {state.kind === "ready" && <section className="case-block" aria-labelledby="private-history-title">
      <h3 id="private-history-title" ref={title} tabIndex={-1}>Последние сообщения</h3>
      {state.items.length === 0 && <p>Текстовых сообщений пока нет.</p>}
      {state.items.length > 0 && <ol className="source-preview">{state.items.map((item) => <li key={item.id}>
        <a className="origin" href={item.origin} target="_blank" rel="noreferrer">
          {time.format(new Date(item.occurred_at))} · Сообщение {item.id}</a>
        <p className="preserve-lines">{item.body}</p>
        {item.forwarded && <span className="meta">Переслано</span>}
        {item.reply_to && item.reply_origin && <div>
          <a className="origin" href={item.reply_origin} target="_blank" rel="noreferrer">
            Ответ на сообщение {item.reply_to}</a>
        </div>}
      </li>)}</ol>}
    </section>}
  </>;
}
