import { useEffect, useRef, useState } from "react";
import type { FormEvent, MouseEvent } from "react";
import { ApiError } from "./api";
import { Link, locationFor, useNavigation } from "./navigation";
import { Notice, Page, RequestFailure, useLoad, useMutation } from "./state";

type Mode = "reference" | "analyze";
export type RssSource = {
  id: string;
  name: string | null;
  address: string | null;
  mode: Mode | "deny";
  state: string;
  generation: number;
  paused: boolean;
  revoked: boolean;
  checking: boolean;
  first_success: string | null;
  last_success: string | null;
  last_attempt: string | null;
};
type Preview = {
  address: string;
  name: string;
  domain: string;
  example: string | null;
  proof: string | null;
  existing: RssSource | null;
  interval_minutes: number;
};
export type RssDraft = { address: string; mode: Mode; preview: Preview | null };
export const initialRssDraft: RssDraft = { address: "", mode: "reference", preview: null };

const messages: Record<string, string> = {
  invalid_address: "Укажите полный HTTPS-адрес публичной RSS-ленты.",
  invalid_feed: "По этому адресу нет подходящей RSS-ленты. Проверьте адрес файла XML.",
  redirect: "Проверка остановлена. Адрес ленты перенаправляет на другой URL.",
  unavailable: "Лента временно недоступна. Адрес сохранён для повторной проверки.",
  preview_expired: "Проверьте адрес заново и подтвердите режим обработки.",
  source_exists: "Лента уже подключена. Проверьте адрес, чтобы увидеть действующий режим.",
};
const states: Record<string, string> = {
  pending: "Ожидаем первую успешную проверку.", first: "Первое чтение подтверждено.",
  updated: "Появились новые или изменённые записи.", unchanged: "Проверка завершена. Нет новых или изменённых записей.",
  invalid: "Ответ ленты не удалось прочитать. Последний успешный результат сохранён.",
  failed: "Лента временно недоступна. Последний успешный результат сохранён.",
  redirect: "Адрес ленты перенаправляет на другой URL. Запрос остановлен.",
  resumed: "Чтение возобновлено. Период без чтения открыт до успешной проверки.",
  paused: "Проверки приостановлены.", revoked: "Допуск отозван.", unavailable: "Доступ к ленте ограничен.",
};
const modeName = { reference: "Только ссылки", analyze: "Анализ текста", deny: "Доступ ограничен" };
const formatter = new Intl.DateTimeFormat("ru", { timeZone: "Europe/Moscow", dateStyle: "medium", timeStyle: "short" });
const moment = (value: string | null) => value ? `${formatter.format(new Date(value))} · Москва` : "Ещё не было";
const formRoute = locationFor("rss-add");
const previewRoute = locationFor("rss-add", { step: "preview" });
const kindRoute = locationFor("source-kind");
const sourcesRoute = locationFor("sources", { focus: "add" });
const detailRoute = (source: string) => locationFor("rss-source", { id: source });
const detailPath = (source: string) => `/rss/sources/${encodeURIComponent(source)}`;

export function rssName(source: RssSource) { return source.name ?? "RSS-лента"; }
export function rssReception(source: RssSource) {
  if (source.revoked) return "Допуск отозван";
  if (source.mode === "deny") return "Доступ ограничен";
  if (source.paused) return "На паузе";
  if (source.state === "redirect") return "Чтение остановлено";
  return source.last_success ? "Чтение включено" : "Ожидает первого чтения";
}

export function SourceKind() {
  return <section aria-labelledby="page-title">
    <Page title="Добавить источник" />
    <div className="stack" data-page-ready>
      <h2>Тип источника</h2>
      <div className="actions rss-actions">
        <Link id="choose-rss" className="link-button primary" href={formRoute}>RSS-лента</Link>
        <Link id="choose-telegram" className="link-button secondary" href={locationFor("source-catalog")}>Telegram</Link>
      </div>
      <Link href={sourcesRoute} className="source-link">К источникам</Link>
    </div>
  </section>;
}

function FoundSubscription({ id, invalidate }: { id: string; invalidate: () => void }) {
  const found = useLoad<RssSource>(detailPath(id));
  const revoked = found.state === "ready" && found.data.revoked;
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    if (revoked) invalidate();
    else if (found.state === "ready") heading.current?.focus();
  }, [found.state, revoked, invalidate]);
  if (found.state === "loading" || revoked) return <Notice>Проверяем действующий доступ…</Notice>;
  if (found.state === "error") return <RequestFailure subject="Не удалось проверить подписку" error={found.error} retry={found.retry} />;
  const source = found.data;
  return <div className="stack rss-layout" data-page-ready>
    <h2 tabIndex={-1} ref={heading}>{rssName(source)}</h2>
    <p>Эта лента уже подключена. Текущий режим · {modeName[source.mode]}.</p>
    <div className="actions rss-actions"><Link href={detailRoute(id)} className="link-button primary">Открыть источник</Link>
      <Link href={formRoute} className="link-button secondary">Изменить адрес</Link>
    </div>
  </div>;
}

export function AddRssSource({ draft, change, confirming }: { draft: RssDraft; change: (draft: RssDraft) => void; confirming: boolean }) {
  const { go, back, restoring } = useNavigation();
  const mutate = useMutation();
  const [pending, setPending] = useState<"check" | "save" | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const address = useRef<HTMLInputElement>(null);
  const failureMessage = useRef<HTMLParagraphElement>(null);
  const attempt = useRef(0);
  const preview = confirming ? draft.preview : null;

  useEffect(() => {
    if (restoring) return;
    if (preview) heading.current?.focus();
    else address.current?.focus();
  }, [preview, restoring]);
  useEffect(() => { if (problem) failureMessage.current?.focus(); }, [problem]);
  useEffect(() => () => { attempt.current++; }, []);

  const check = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (pending) return;
    const version = ++attempt.current;
    setPending("check"); setProblem(null);
    try {
      const selected = await mutate<Preview>("/rss/sources/check", { address: draft.address.trim() });
      if (attempt.current !== version) return;
      change({ ...draft, preview: selected });
      go(previewRoute);
    } catch (error) {
      if (attempt.current === version) setProblem(error instanceof ApiError && error.code ? messages[error.code] ?? messages.unavailable : messages.unavailable);
    } finally { if (attempt.current === version) setPending(null); }
  };

  const save = async () => {
    if (!preview?.proof || pending) return;
    const version = ++attempt.current;
    setPending("save"); setProblem(null);
    try {
      const source = await mutate<RssSource>("/rss/sources", { proof: preview.proof, mode: draft.mode });
      if (attempt.current === version) go(detailRoute(source.id), true);
    } catch (error) {
      if (attempt.current !== version) return;
      if (error instanceof ApiError && error.status === 409) {
        change({ ...draft, preview: null });
        setProblem(error.code === "source_exists" ? messages.source_exists : messages.preview_expired);
      } else setProblem("Ленту не удалось подключить. Повторите подтверждение.");
    } finally { if (attempt.current === version) setPending(null); }
  };

  const invalidate = () => { change({ ...draft, preview: null }); go(formRoute, true); };
  const edit = (event: MouseEvent<HTMLAnchorElement>) => {
    if (event.button || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    event.preventDefault(); back(formRoute, "rss-add");
  };
  const error = problem && <p className="notice" role="alert" id="rss-address-error" ref={failureMessage} tabIndex={-1}>{problem}</p>;

  return <section className="rss-page" aria-labelledby="page-title">
    <Page title={preview ? "Подключить RSS" : "Добавить RSS-ленту"} />
    {preview?.existing ? <FoundSubscription id={preview.existing.id} invalidate={invalidate} /> :
      <div className="stack rss-layout" data-page-ready>
        {!preview ? <form className="form" onSubmit={(event) => void check(event)} noValidate>
          <label htmlFor="rss-address">Адрес RSS-ленты</label>
          <input ref={address} id="rss-address" type="url" maxLength={2048} autoComplete="url"
            value={draft.address} disabled={pending === "check"} aria-invalid={Boolean(problem)}
            onChange={(event) => { setProblem(null); change({ ...draft, address: event.target.value, preview: null }); }}
            aria-describedby={problem ? "rss-hint rss-address-error" : "rss-hint"} />
          <p className="meta" id="rss-hint">Проверка прочитает указанный публичный XML-файл.</p>
          {error}
          <div className="actions rss-actions"><button className="button primary" disabled={pending === "check"}>
            {pending === "check" ? "Проверяем адрес…" : "Проверить адрес"}
          </button>
            <Link href={kindRoute} className="link-button secondary" onClick={(event) => {
              if (event.button || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
              event.preventDefault(); back(kindRoute, "source-kind");
            }}>К выбору типа</Link>
            <Link href={sourcesRoute} className="link-button secondary">К источникам</Link>
          </div>
        </form> : <>
          <h2 ref={heading} tabIndex={-1}>{preview.name}</h2>
          <dl className="rss-facts">
            <dt>Доступ</dt><dd>Публичная RSS-лента</dd>
            <dt>Конечный домен</dt><dd>{preview.domain}</dd>
            <dt>Проверенный адрес</dt><dd>{preview.address}</dd>
            <dt>Пример публикации</dt><dd>{preview.example ?? "В ленте пока нет записей."}</dd>
          </dl>
          <p>Подключение разрешает проверять этот адрес каждые {preview.interval_minutes} минут.</p>
          <fieldset className="rss-modes" disabled={pending === "save"}><legend>Режим обработки</legend>
            <label><input type="radio" name="rss-mode" checked={draft.mode === "reference"}
              onChange={() => change({ ...draft, mode: "reference" })} />
              <span>Только ссылки<small>Сохранить заголовки и ссылки для поиска.</small></span></label>
            <label><input type="radio" name="rss-mode" checked={draft.mode === "analyze"}
              onChange={() => change({ ...draft, mode: "analyze" })} />
              <span>Анализ текста<small>Разбирать текст из RSS и использовать находки в обзоре.</small></span></label>
          </fieldset>
          {error}
          <div className="actions rss-actions"><button type="button" className="button primary" disabled={pending === "save"} onClick={() => void save()}>
            {pending === "save" ? "Подключаем…" : "Подключить ленту"}</button>
            <Link href={formRoute} className="link-button secondary" onClick={edit}>Изменить адрес</Link>
            <Link href={sourcesRoute} className="link-button secondary">К источникам</Link>
          </div>
        </>}
      </div>}
  </section>;
}

export function RssDetail({ id, reading, update, invalidate }: {
  id: string; reading: boolean; update: (value: RssSource) => void; invalidate: (address: string | null) => void;
}) {
  const result = useLoad<RssSource>(detailPath(id));
  const [current, setCurrent] = useState<RssSource | null>(null);
  const [pending, setPending] = useState<"poll" | "pause" | "revoke" | null>(null);
  const [confirm, setConfirm] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const { back } = useNavigation();
  const mutate = useMutation();
  const pageTitle = useRef<HTMLHeadingElement>(null);
  const confirmation = useRef<HTMLHeadingElement>(null);
  const restore = useRef<HTMLButtonElement>(null);
  const status = useRef<HTMLParagraphElement>(null);
  const present = useRef(true);
  const source = current ?? (result.state === "ready" ? result.data : null);
  const canManage = source && !source.revoked && source.mode !== "deny";
  useEffect(() => { present.current = true; return () => { present.current = false; }; }, []);
  useEffect(() => { if (reading && result.state === "ready") pageTitle.current?.focus(); }, [reading, result.state]);
  useEffect(() => { if (confirm) confirmation.current?.focus(); }, [confirm]);

  const cancel = () => { setConfirm(false); restore.current?.focus(); };
  const run = async (action: "poll" | "pause" | "revoke") => {
    if (!source || pending) return;
    setPending(action); setProblem(null);
    try {
      let updated: RssSource;
      if (action === "revoke") {
        await mutate(`/sources/${encodeURIComponent(id)}/revoke`);
        invalidate(source.address);
        updated = { ...source, revoked: true, mode: "deny", checking: false, state: "revoked", address: null, name: null,
          first_success: null, last_success: null, last_attempt: null };
      } else {
        updated = await mutate<RssSource>(`${detailPath(id)}/${action}`, action === "pause"
          ? { paused: !source.paused, generation: source.generation } : undefined);
      }
      if (!present.current) return;
      setConfirm(false); setCurrent(updated); update(updated);
      status.current?.focus();
    } catch (error) {
      if (!present.current) return;
      if (error instanceof ApiError && error.status === 409) {
        setCurrent(null); result.retry();
        setProblem(error.code === "busy" ? "Проверка уже выполняется." : "Состояние источника изменилось. Открываем актуальные данные.");
      } else setProblem("Запрос не завершился. Попробуйте ещё раз.");
    } finally { if (present.current) setPending(null); }
  };

  if (!source) return <div className="case">
    {result.state === "error" ? <RequestFailure subject="Карточка недоступна" error={result.error} retry={result.retry} />
      : <Notice>Загружаем карточку…</Notice>}
  </div>;
  let stateMessage = states[source.state] ?? states.unavailable;
  if (source.paused && !source.revoked && !source.first_success) stateMessage = "Первое чтение ожидает возобновления проверок.";
  else if (source.paused && !source.revoked) stateMessage = "Проверки приостановлены. В обзоре виден период без чтения.";
  if (pending === "poll" || source.checking) stateMessage = "Проверяем ленту…";

  return <article className="case source-card rss-layout" data-page-ready onKeyDown={(event) => {
    if (event.key === "Escape" && confirm && !pending) { event.preventDefault(); cancel(); }
  }}>
    <Link href={sourcesRoute} className="source-link" onClick={(event) => {
      if (event.button || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
      event.preventDefault(); back(sourcesRoute, "sources");
    }}>К источникам</Link>
    <h2 className="case-title" tabIndex={-1} ref={pageTitle}>{rssName(source)}</h2>
    <section className="case-block" aria-labelledby="rss-read-heading">
      <h3 id="rss-read-heading">Чтение ленты</h3>
      <dl className="rss-facts">
        <dt>Статус</dt><dd>{rssReception(source)}</dd>
        {!source.revoked && <>
          <dt>Режим</dt><dd>{modeName[source.mode]}</dd>
          <dt>Адрес</dt><dd>{source.address}</dd>
          <dt>Последняя попытка</dt><dd>{moment(source.last_attempt)}</dd>
          <dt>Последнее успешное чтение</dt><dd>{moment(source.last_success)}</dd>
        </>}
      </dl>
      <p className="notice" ref={status} role="status" tabIndex={-1}>{stateMessage}</p>
      {problem && <Notice>{problem}</Notice>}
      {canManage && (confirm ? <section className="case-block" aria-labelledby="rss-revoke-title">
        <h3 id="rss-revoke-title" ref={confirmation} tabIndex={-1}>Отозвать допуск к ленте?</h3>
        <p>Публикации этой ленты и их основания станут недоступны.</p>
        <div className="actions rss-actions">
          <button className="button primary" disabled={Boolean(pending)} onClick={() => void run("revoke")}>Отозвать допуск</button>
          <button className="button secondary" disabled={Boolean(pending)} onClick={cancel}>Отмена</button>
        </div>
      </section> : <div className="actions rss-actions">
        {!source.paused && <button className="button primary" disabled={Boolean(pending) || source.checking} onClick={() => void run("poll")}>
          {source.state === "failed" || source.state === "redirect" || source.state === "invalid" ? "Повторить проверку" : "Проверить сейчас"}
        </button>}
        <button className="button secondary" disabled={Boolean(pending)} onClick={() => void run("pause")}>
          {source.paused ? "Возобновить чтение" : "Поставить на паузу"}
        </button>
        <button ref={restore} className="button secondary" disabled={Boolean(pending)} onClick={() => { setProblem(null); setConfirm(true); }}>
          Отозвать допуск
        </button>
      </div>)}
    </section>
  </article>;
}
