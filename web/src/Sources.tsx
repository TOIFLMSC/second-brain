import { useEffect, useId, useRef, useState } from "react";
import type { FormEvent } from "react";
import { ApiError } from "./api";
import { Link, locationFor, useNavigation } from "./navigation";
import { PrivateTopicHistory } from "./PrivateTopicHistory";
import { RssDetail, rssName, rssReception } from "./RssSources";
import type { RssSource } from "./RssSources";
import { TopicArchiveReview } from "./TopicArchiveReview";
import { Notice, Page, RequestFailure, useLoad, useMutation } from "./state";

type Role = "collection" | "editorial" | "feed";
type Mode = "deny" | "reference" | "analyze";
type Kind = "channel" | "supergroup";
type Choice = { id: string; name: string };
type Scope = { topic_id: string | null; allowed_author_ids: string[] };
type Resolved = {
  name: string; username: string; peer_id: string; peer_kind: Kind; forum: boolean;
  allowed_roles: Role[]; topics: Choice[]; authors: Choice[];
};
type Source = Scope & {
  id: string; name: string; username: string | null; peer_id: string; peer_kind: Kind; forum: boolean;
  role: Role; mode: Mode; blocked_reason: string | null; since: string; paused: boolean;
  revoked: boolean; generation: number; last_received_at: string | null;
  private_history?: boolean;
  coverage: { through: string; highest_seen: string; gap_after: string | null; gap_through: string | null;
    checked_at: string | null } | null;
};
type Finding = {
  revision_id: string; origin: string; body: string | null; observed_at: string; mode: Mode;
};

const roles: Record<Role, string> = {
  collection: "Моя подборка", editorial: "Редакционный канал", feed: "Открытая лента",
};
const modes: Record<Mode, string> = { deny: "Нет допуска", reference: "Только ссылка", analyze: "Анализ разрешён" };
const access: Record<string, string> = {
  address_reassigned: "Адрес ведёт к другому источнику", address_changed: "Публичный адрес изменился",
  not_public: "Источник перестал быть публичным", peer_mismatch: "Тип или ID источника изменился",
  copy_restricted: "Источник ограничил копирование", session_expired: "Сеанс Telegram завершился",
  message_copy_restricted: "Копирование одной из публикаций ограничено",
  rate_limited: "Telegram ограничил частоту запросов", unavailable: "Telegram временно недоступен",
  topic_unavailable: "Тема недоступна", scope_unavailable: "Есть непроверенная роль или автор",
  wrong_channel_type: "Этот тип источника больше не подходит для выбранной роли",
};
const listLocation = locationFor("sources");
const addLocation = locationFor("source-kind");
const emptyScope: Scope = { topic_id: null, allowed_author_ids: [] };
const sourcePath = (id: string) => `/sources/${encodeURIComponent(id)}`;

function dateTime(value: string) {
  return new Intl.DateTimeFormat("ru", { dateStyle: "medium", timeStyle: "short" }).format(new Date(value));
}

function reception(source: Source) {
  if (source.username === null) {
    if (source.revoked) return "Подключение отозвано";
    if (source.paused) return "На паузе";
    if (source.blocked_reason) return "Тема недоступна";
    return source.private_history ? "Чтение по запросу" : "Чтение всей темы недоступно";
  }
  if (source.revoked) return "Допуск отозван";
  if (source.blocked_reason) return "Приём остановлен";
  if (source.paused) return "На паузе";
  return source.mode === "deny" ? "Ожидает допуска" : "Приём включён";
}

function scopeFrom(source: Scope, options: Resolved): Scope {
  return {
    topic_id: options.topics.some((topic) => topic.id === source.topic_id) ? source.topic_id : null,
    allowed_author_ids: source.allowed_author_ids.filter((id) => options.authors.some((author) => author.id === id)),
  };
}

function ScopeFields({ options, scope, change }: {
  options: Resolved; scope: Scope; change: (scope: Scope) => void;
}) {
  const topicId = useId();
  return <div className="source-setup">
    {options.forum && <><label htmlFor={topicId}>Тема</label><select id={topicId} value={scope.topic_id ?? ""}
      onChange={(event) => change({ ...scope, topic_id: event.target.value || null })}>
      <option value="">Все темы</option>
      {options.topics.map((topic) => <option key={topic.id} value={topic.id}>{topic.name}</option>)}
    </select></>}
    {options.authors.length > 0 && <fieldset><legend>Дополнительные авторы</legend>
      {options.authors.map((author) => <label key={author.id} className="source-choice">
        <input type="checkbox" checked={scope.allowed_author_ids.includes(author.id)} onChange={(event) => change({
          ...scope, allowed_author_ids: event.target.checked ? [...scope.allowed_author_ids, author.id]
            : scope.allowed_author_ids.filter((id) => id !== author.id),
        })} />{author.name}
      </label>)}
    </fieldset>}
    <p className="meta">В подборку попадают сообщения владельца и выбранных авторов.</p>
  </div>;
}

export function AddSource() {
  return <><Page title="Добавить источник" /><ManualTelegramSource /></>;
}

export function ManualTelegramSource({ visible = true, onCancel, onSaving }: {
  visible?: boolean; onCancel?: () => void; onSaving?: (saving: boolean) => void;
}) {
  const { go } = useNavigation();
  const mutate = useMutation();
  const [address, setAddress] = useState("");
  const [options, setOptions] = useState<Resolved | null>(null);
  const [role, setRole] = useState<Role>("collection");
  const [scope, setScope] = useState<Scope>(emptyScope);
  const [pending, setPending] = useState<"check" | "save" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const input = useRef<HTMLInputElement>(null);
  const result = useRef<HTMLHeadingElement>(null);
  const checkVersion = useRef(0);
  const isVisible = useRef(visible);
  isVisible.current = visible;

  useEffect(() => { if (visible && options) result.current?.focus(); }, [visible, options]);
  useEffect(() => { if (visible && onCancel) input.current?.focus(); }, [visible, onCancel]);
  useEffect(() => { if (!visible) { checkVersion.current++; setPending(null); } }, [visible]);

  const check = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const version = ++checkVersion.current;
    setPending("check"); setError(null); setOptions(null);
    try {
      const found = await mutate<Resolved>("/sources/check", { address });
      if (version !== checkVersion.current || !isVisible.current) return;
      setRole(found.allowed_roles.includes("collection") ? "collection" : found.allowed_roles[0]);
      setScope(emptyScope); setOptions(found);
    } catch (failure) {
      if (version !== checkVersion.current || !isVisible.current) return;
      setError(failure instanceof ApiError && failure.status === 422
        ? "Укажите доступный публичный канал или супергруппу. Ссылка по приглашению не подходит."
        : "Публичный адрес не удалось проверить. Проверьте сеанс Telegram и повторите.");
      input.current?.focus();
    } finally { if (version === checkVersion.current) setPending(null); }
  };

  const save = async () => {
    if (!options || pending) return;
    setPending("save"); setError(null); onSaving?.(true);
    try {
      const saved = await mutate<Source>("/sources", {
        address, role, expected_peer_id: options.peer_id, expected_peer_kind: options.peer_kind,
        ...(role === "collection" ? scope : emptyScope),
      });
      if (input.current && isVisible.current) go(locationFor("source", { id: saved.id }), true);
    } catch (failure) {
      setError(failure instanceof ApiError && failure.status === 409
        ? "Источник уже добавлен или адрес изменился. Проверьте адрес ещё раз."
        : "Источник не удалось сохранить. Проверьте адрес и выбранные настройки.");
      setOptions(null); input.current?.focus();
    } finally { setPending(null); onSaving?.(false); }
  };

  return <section className="stack source-setup" data-page-ready hidden={!visible}>
      <form className="form" onSubmit={(event) => void check(event)}>
        <label htmlFor="source-address">Публичный адрес Telegram</label>
        <input ref={input} id="source-address" value={address} required maxLength={180}
          aria-invalid={Boolean(error)} aria-describedby={`source-address-hint${error ? " source-address-error" : ""}`}
          disabled={pending === "save"} placeholder="@username" onChange={(event) => {
            checkVersion.current++; setAddress(event.target.value); setOptions(null); setPending(null); setError(null);
          }} />
        <p className="meta" id="source-address-hint">Укажите имя или прямую ссылку t.me.</p>
        {error && <p className="notice" role="alert" id="source-address-error">{error}</p>}
        <div className="actions">
          <button className="button primary" disabled={pending !== null}>
            {pending === "check" ? "Проверяем адрес…" : "Проверить адрес"}
          </button>
          {onCancel ? <button type="button" className="button secondary" onClick={onCancel} disabled={pending === "save"}>
            Закрыть ввод</button> : <Link className="link-button secondary" href={listLocation}>К источникам</Link>}
        </div>
      </form>
      {options && <section className="case-block" aria-labelledby="resolved-source">
        <h2 id="resolved-source" tabIndex={-1} ref={result}>{options.name}</h2>
        <p className="meta origin">@{options.username} · {options.peer_kind === "channel"
          ? "Публичный канал" : "Публичная супергруппа"} · ID {options.peer_id}</p>
        <fieldset><legend>Роль источника</legend>
          {(Object.keys(roles) as Role[]).map((value) => <label key={value} className="source-choice">
            <input type="radio" name="source-role" checked={role === value} onChange={() => setRole(value)}
              disabled={!options.allowed_roles.includes(value) || pending === "save"} />{roles[value]}
          </label>)}
        </fieldset>
        {role === "collection" && <ScopeFields options={options} scope={scope} change={setScope} />}
        <p>Наблюдение начнётся с момента включения.</p>
        <div className="actions"><button className="button primary" onClick={() => void save()} disabled={pending !== null}>
          {pending === "save" ? "Сохраняем…" : "Сохранить источник"}
        </button></div>
      </section>}
  </section>;
}

function SourceCard({ initial, reading, update, reload }: {
  initial: Source; reading: boolean; update: (source: Source) => void; reload: () => void;
}) {
  const { back } = useNavigation();
  const mutate = useMutation();
  const [source, setSource] = useState(initial);
  const [editing, setEditing] = useState<Resolved | null>(null);
  const [scope, setScope] = useState<Scope>(initial);
  const [revoking, setRevoking] = useState(false);
  const [preview, setPreview] = useState<Finding[] | null>(null);
  const [pending, setPending] = useState<string | null>(null);
  const [message, setMessage] = useState("");
  const [stale, setStale] = useState(false);
  const heading = useRef<HTMLHeadingElement>(null);
  const settings = useRef<HTMLButtonElement>(null);
  const revoke = useRef<HTMLButtonElement>(null);
  const panel = useRef<HTMLElement>(null);
  const topicStatus = useRef<HTMLElement>(null);
  const attempt = useRef(0);
  const privateTopic = source.username === null;

  useEffect(() => {
    if (reading && ["", "main", "page-title"].includes(document.activeElement?.id ?? "")) heading.current?.focus();
    return () => { attempt.current++; };
  }, [reading]);
  useEffect(() => {
    if (revoking || editing) panel.current?.querySelector<HTMLElement>(
      privateTopic ? "[data-cancel-revoke]" : "input, select, button",
    )?.focus();
  }, [revoking, editing, privateTopic]);
  useEffect(() => { if (privateTopic && source.revoked && message) topicStatus.current?.focus(); },
    [privateTopic, source.revoked, message]);

  const closePanel = () => {
    if (revoking) { setRevoking(false); if (privateTopic) setMessage(""); revoke.current?.focus(); }
    if (editing) { setEditing(null); settings.current?.focus(); }
  };
  const goBack = () => back(listLocation, "sources");
  useEffect(() => {
    if (!reading) return;
    const escape = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      if (editing || revoking) closePanel();
      else if (preview) setPreview(null);
      else goBack();
    };
    document.addEventListener("keydown", escape);
    return () => document.removeEventListener("keydown", escape);
  });

  const apply = (value: Source) => { setSource(value); update(value); setStale(false); };
  const run = async (action: string, operation: () => Promise<void>) => {
    const version = ++attempt.current;
    setPending(action); setMessage(""); setPreview(null);
    try { await operation(); }
    catch (failure) {
      if (version !== attempt.current) return;
      if (failure instanceof ApiError && [403, 404, 409].includes(failure.status)) {
        setStale(true); setMessage("Состояние источника изменилось. Обновите карточку.");
      } else setMessage(privateTopic && action === "revoke"
        ? "Не удалось отозвать подключение. Повторите попытку."
        : "Запрос не завершился. Проверьте подключение и повторите.");
    } finally { if (version === attempt.current) setPending(null); }
  };
  const action = (name: string, values: object = {}) => {
    const version = attempt.current + 1;
    return run(name, async () => {
      const value = await mutate<Source>(`${sourcePath(source.id)}/${name}`, {
        generation: source.generation, ...values,
      });
      if (version !== attempt.current) return;
      apply(value);
      if (name === "settings") {
        closePanel();
        setMessage(value.generation === source.generation ? "Настройки уже сохранены."
          : "Для новой области нужен допуск. Прежние материалы остаются во входящих по их допуску.");
      } else if (name === "coverage") {
        setMessage(value.coverage?.gap_after ? "Пропуск пока сохраняется." : "Проверка охвата завершена.");
      } else if (name === "recheck") {
        setMessage(value.blocked_reason ? "Приём остановлен. Причина указана в карточке." : "Публичный адрес и ID подтверждены.");
      }
    });
  };
  const edit = () => {
    const version = attempt.current + 1;
    return run("edit", async () => {
      const found = await mutate<Resolved>("/sources/check", { address: `@${source.username}` });
      if (version !== attempt.current) return;
      if (found.peer_id !== source.peer_id || found.peer_kind !== source.peer_kind) {
        await action("recheck"); return;
      }
      setScope(scopeFrom(source, found)); setEditing(found);
    });
  };
  const openPreview = () => {
    if (preview) { setPreview(null); return; }
    const version = attempt.current + 1;
    return run("preview", async () => {
      const found = await mutate<{ items: Finding[] }>(`${sourcePath(source.id)}/preview`, undefined, "GET");
      if (version === attempt.current) setPreview(found.items);
    });
  };
  const confirmRemoval = () => {
    const version = attempt.current + 1;
    return run("revoke", async () => {
      await mutate(`${sourcePath(source.id)}/revoke`);
      if (version !== attempt.current) return;
      setRevoking(false);
      apply({ ...source, mode: "deny", revoked: true, coverage: null, last_received_at: null });
      setMessage(privateTopic ? "Подключение отозвано" : "Допуск отозван.");
      if (!privateTopic) heading.current?.focus();
    });
  };

  const publicAccess = !privateTopic && !source.blocked_reason && !source.revoked;
  const canPreview = publicAccess && source.mode !== "deny" && !stale;
  const canEdit = !privateTopic && (publicAccess || source.blocked_reason === "topic_unavailable"
    || source.blocked_reason === "scope_unavailable");
  const busy = pending !== null;
  const coverage = source.coverage;
  const canManage = !source.revoked && !stale;
  const facts = [
    ["Доступ через сессию", source.revoked ? "Допуск отозван"
      : source.blocked_reason ? access[source.blocked_reason] ?? "Доступ ограничен" : "Доступен"],
    ["Обработка", modes[source.mode]],
    ["Охват", coverage ? `Подтверждён до позиции ${coverage.through}.${coverage.gap_after
      ? ` Пропуск после позиции ${coverage.gap_after} до ${coverage.gap_through}.` : ""}` : "Ещё не проверен"],
    ["Режим приёма", reception(source)], ["Начало наблюдения", dateTime(source.since)],
    ["Последнее принятое событие", source.last_received_at ? dateTime(source.last_received_at) : "Пока нет"],
    ...(source.forum && (source.role === "collection" || source.topic_id) ? [["Тема", source.topic_id ? `ID ${source.topic_id}` : "Все темы"]] : []),
    ...(source.role === "collection" ? [["Авторы", source.allowed_author_ids.length > 0
      ? `Владелец и ${source.allowed_author_ids.length} доп.` : "Владелец"]] : []),
  ];

  return <article className="case source-card" data-page-ready>
    <Link href={listLocation} className="mobile-back" onClick={(event) => { event.preventDefault(); goBack(); }}>К источникам</Link>
    {!privateTopic && <p className="trail">{roles[source.role]}</p>}
    <h2 className="case-title" id="detail-title" tabIndex={-1} ref={heading}>{source.name}</h2>
    <p className="meta origin">{privateTopic ? "Закрытый форум" : `@${source.username} · ID ${source.peer_id}`}</p>
    {privateTopic ? <dl className="source-facts">
      <div><dt>Тема</dt><dd>ID {source.topic_id}</dd></div>
      <div><dt>Чтение</dt><dd role="status" tabIndex={-1} ref={topicStatus}>{reception(source)}</dd></div>
    </dl> : <dl className="source-facts">{facts.map(([label, value]) => <div key={label}>
      <dt>{label}</dt><dd>{value}</dd>
    </div>)}</dl>}
    {privateTopic && source.private_history && !source.revoked && !revoking && <TopicArchiveReview id={source.id} />}
    {privateTopic && source.private_history && !source.revoked && !stale && pending !== "revoke"
      && !(revoking && message) && <PrivateTopicHistory
        id={source.id} key={source.generation} generation={source.generation} managing={revoking} reload={reload} />}
    {source.blocked_reason === "address_reassigned" && <Notice>Сохранён прежний ID. Новый канал не подключён.</Notice>}
    {publicAccess && source.mode === "deny" && <Notice action={<Link href={locationFor("capture")}>
      Добавить личную заметку</Link>}>Для материала нет допуска к разбору.</Notice>}
    {message && !(privateTopic && (revoking || source.revoked)) && <Notice action={stale && <button className="button secondary" onClick={reload}>Обновить</button>}>
      {message}</Notice>}
    {!privateTopic && <div className="actions case-actions">
      {!source.revoked && <button className="button primary" disabled={!canPreview || source.paused || busy}
        onClick={() => void action("coverage")}>
        {pending === "coverage" ? "Проверяем охват…" : "Проверить охват"}
      </button>}
      {canPreview && <button className="button secondary" disabled={busy}
        aria-expanded={preview !== null} onClick={() => void openPreview()}>Предпросмотр</button>}
    </div>}
    {canManage && <details className="source-operations" onToggle={(event) => {
      if (privateTopic && revoking && !event.currentTarget.open) {
        setRevoking(false); setMessage(""); event.currentTarget.querySelector("summary")?.focus();
      }
    }}>
      <summary>Управление источником</summary>
      <div className="actions case-actions">
        {publicAccess && source.mode !== "deny" && <button className="button secondary" disabled={busy}
          onClick={() => void action("pause", { paused: !source.paused })}>{source.paused ? "Продолжить приём" : "Пауза"}</button>}
        {canEdit && source.role === "collection" && <button className="button secondary" ref={settings}
          disabled={busy && pending !== "coverage"} onClick={() => void edit()}>
          {source.forum ? "Изменить тему и авторов" : "Изменить авторов"}</button>}
        {!privateTopic && <button className="button secondary" disabled={busy} onClick={() => void action("recheck")}>Проверить доступ</button>}
        <button className="button secondary" ref={revoke} disabled={pending === "revoke"} onClick={() => {
          attempt.current++; setPending(null); setPreview(null); setEditing(null); setRevoking(true);
        }}>{privateTopic ? "Отозвать подключение" : "Отозвать допуск"}</button>
      </div>
    </details>}
    {revoking && <section className="case-block" ref={panel} aria-labelledby="revoke-title">
      <h3 id="revoke-title">{privateTopic ? "Отозвать подключение темы?" : "Отозвать допуск для этого источника?"}</h3>
      <p>{privateTopic ? "Эту тему больше нельзя будет подключить в Second Brain."
        : "Текст полученных материалов и зависимые данные станут недоступны."}</p>
      {privateTopic && message && <Notice action={stale && <button className="button secondary" onClick={reload}>Обновить</button>}>
        {message}</Notice>}
      <div className="actions"><button className="button primary" disabled={busy || stale}
        onClick={() => void confirmRemoval()}>Подтвердить отзыв</button>
      <button className="button secondary" data-cancel-revoke disabled={busy} onClick={closePanel}>Отмена</button></div>
    </section>}
    {editing && <section className="case-block" ref={panel} aria-label="Настройки подборки">
      <ScopeFields options={editing} scope={scope} change={setScope} />
      <div className="actions"><button className="button primary" disabled={busy || stale}
        onClick={() => void action("settings", scope)}>Сохранить настройки</button>
      <button className="button secondary" disabled={busy} onClick={closePanel}>Отмена</button></div>
    </section>}
    {preview && canPreview && <section className="case-block" aria-labelledby="preview-title">
      <h3 id="preview-title">Предпросмотр</h3>
      {preview.length === 0 && <p>Пока нет доступных материалов.</p>}
      <ul className="source-preview">{preview.map((item) => <li key={item.revision_id}>
        <a className="origin" href={item.origin} target="_blank" rel="noreferrer">{item.origin}</a>
        {item.mode === "analyze" && source.mode === "analyze" && item.body && <p>{item.body}</p>}
      </li>)}</ul>
    </section>}
  </article>;
}

function SourceDetail({ id, reading, update }: { id: string; reading: boolean; update: (source: Source) => void }) {
  const data = useLoad<Source>(sourcePath(id));
  if (data.state === "loading") return <div className="case"><Notice>Загружаем карточку…</Notice></div>;
  if (data.state === "error") return <div className="case">
    <RequestFailure subject="Карточка недоступна" error={data.error} retry={data.retry} />
    <Link href={listLocation}>К источникам</Link>
  </div>;
  return <SourceCard key={id} initial={data.data} reading={reading} update={update} reload={data.retry} />;
}

export function Sources({ id, kind, addFocus, beginAdd, invalidateRss }: {
  id: string; kind: "telegram" | "rss"; addFocus: boolean;
  beginAdd: () => void; invalidateRss: (address: string | null) => void;
}) {
  const read = useLoad<Source[]>("/sources");
  const rss = useLoad<RssSource[]>("/rss/sources");
  const add = useRef<HTMLAnchorElement>(null);
  const [updated, setUpdated] = useState<Source | null>(null);
  const [updatedRss, setUpdatedRss] = useState<RssSource | null>(null);
  const sources = read.state === "ready" ? read.data.map((source) => updated?.id === source.id ? updated : source) : [];
  const feeds = rss.state === "ready" ? rss.data.map((source) => updatedRss?.id === source.id ? updatedRss : source) : [];
  const ready = read.state !== "loading" && rss.state !== "loading";
  const selected = id || (ready ? sources[0]?.id || feeds[0]?.id : undefined);
  const selectedKind = id ? kind : sources.length ? "telegram" : "rss";
  useEffect(() => { if (addFocus) add.current?.focus(); }, [addFocus]);
  return <>
    <header className={`page${id ? " page-reading" : ""}`}>
      <h1 id="page-title" tabIndex={-1}>Источники</h1>
      <Link ref={add} id="add-source" href={addLocation} className="link-button primary" onClick={beginAdd}>Добавить источник</Link>
    </header>
    <div className={`split${id ? " reading" : ""}`}>
      <aside className="inbox-list" aria-label="Источники">
        <p className="source-list-title">Подключённые источники</p>
        {(read.state === "loading" || rss.state === "loading") && <Notice>Загружаем источники…</Notice>}
        {read.state === "error" && <RequestFailure subject="Не удалось загрузить источники Telegram"
          error={read.error} retry={read.retry} />}
        {rss.state === "error" && <RequestFailure subject="Не удалось загрузить RSS-ленты" error={rss.error} retry={rss.retry} />}
        {(read.state === "ready" || rss.state === "ready") && <div data-page-ready={ready || undefined}>
          {sources.length + feeds.length === 0 && read.state === "ready" && rss.state === "ready" ?
            <p>Здесь появятся выбранные каналы, темы Telegram и RSS-ленты.</p> :
            <ol className="items">{sources.map((source) => <li key={source.id}>
              <Link className="item" id={`source-${source.id}`} aria-current={selected === source.id ? "page" : undefined}
                href={locationFor("source", { id: source.id })}>
                <span className="item-title">{source.name}</span>
                <span className="item-meta">{source.username === null ? `Закрытый форум · Тема ID ${source.topic_id}`
                  : roles[source.role]}</span>
                <span className="queue-state">{reception(source)}{source.username !== null && ` · ${modes[source.mode]}`}</span>
              </Link>
            </li>)}{feeds.map((feed) => <li key={feed.id}>
              <Link className="item" id={`rss-source-${feed.id}`} aria-current={selected === feed.id ? "page" : undefined}
                href={locationFor("rss-source", { id: feed.id })}>
                <span className="item-title">{rssName(feed)}</span>
                <span className="item-meta">RSS · {rssReception(feed)}</span>
                {feed.last_success && <span className="queue-state">Проверена {dateTime(feed.last_success)}</span>}
              </Link>
            </li>)}</ol>}
        </div>}
      </aside>
      {selected && (selectedKind === "telegram" ?
        <SourceDetail key={selected} id={selected} reading={Boolean(id)} update={setUpdated} /> :
        <RssDetail key={selected} id={selected} reading={Boolean(id)} update={setUpdatedRss} invalidate={invalidateRss} />)}
    </div>
  </>;
}
