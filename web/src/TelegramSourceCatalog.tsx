import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import type { RefObject } from "react";
import { ApiError } from "./api";
import { Link, locationFor, useNavigation } from "./navigation";
import { ManualTelegramSource } from "./Sources";
import { Page, useClient, useMutation } from "./state";
import { TelegramQrLogin } from "./TelegramQrLogin";
import { retryDeadline, retryTime, useCatalogPages, useRetryGate } from "./telegramCatalogPages";

type Peer = {
  peer_id: string; peer_kind: "channel" | "supergroup"; title: string; username: string | null;
  public: boolean; forum: boolean;
};
type Topic = { id: string; label: string };
type CatalogPage = { items: Peer[]; next_cursor: string | null };
type TopicPage = { topics: Topic[]; next_cursor: string | null };
type Selection = { peer: Peer; topic: Topic | null };
type Receipt = { source_ids: string[]; sources: { id: string }[] };
export type CatalogSubmission = { requestId: string; rows: Selection[] };
type Screen = { kind: "catalog" } | { kind: "qr" } | { kind: "topics"; peer: Peer }
  | { kind: "review"; rows: Selection[] } | { kind: "saved"; count: number };
type Issue = { peerId: string | null; topicId: string | null; text: string; openTopics: boolean };
type SavePhase = "ready" | "saving" | "unknown" | "checking" | "missing" | "conflict";

const api = "/sources/catalog";
const registrations = `${api}/registrations`;
const qrTrigger = "connect-telegram-qr";
const maxSelection = 12;
const pendingStorage = "second-brain:telegram-registration";
const catalogSlice = (result: CatalogPage) => ({ rows: result.items, next: result.next_cursor });
const topicSlice = (result: TopicPage) => ({ rows: result.topics, next: result.next_cursor });
const peerKey = (peer: Peer) => `${peer.peer_kind}-${peer.peer_id}`;
const topicKey = (topic: Topic) => topic.id;
const scopeKey = ({ peer, topic }: Selection) => `${peerKey(peer)}-${topic?.id ?? "all"}`;
const tileId = (peer: Peer) => `telegram-source-${peerKey(peer)}`;

export function clearTelegramSubmission() {
  try { sessionStorage.removeItem(pendingStorage); } catch { /* The in-memory receipt still works. */ }
}

async function sessionFingerprint(csrf: string) {
  try {
    const bytes = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(`telegram-catalog:${csrf}`));
    return [...new Uint8Array(bytes)].map((byte) => byte.toString(16).padStart(2, "0")).join("");
  } catch { return null; }
}

function loadSubmission(session: string | null): CatalogSubmission | null {
  if (!session) return null;
  try {
    const record = JSON.parse(sessionStorage.getItem(pendingStorage) ?? "null") as {
      session?: string; command?: CatalogSubmission;
    } | null;
    const command = record?.command;
    if (record?.session === session && command && /^[0-9a-f-]{36}$/i.test(command.requestId)
      && Array.isArray(command.rows) && command.rows.length > 0 && command.rows.length <= maxSelection
      && command.rows.every((row) => row?.peer && typeof row.peer.peer_id === "string" && typeof row.peer.title === "string"
        && (row.topic === null || (typeof row.topic?.id === "string" && typeof row.topic.label === "string")))) return command;
  } catch { /* Discard an unreadable draft. */ }
  clearTelegramSubmission();
  return null;
}

function peerType(peer: Peer) {
  if (peer.forum) return peer.public ? "Публичный форум" : "Закрытый форум";
  return peer.peer_kind === "channel" ? "Канал" : "Публичная супергруппа";
}

function initials(title: string) {
  return title.trim().split(/\s+/).slice(0, 2).map((word) => [...word][0] ?? "").join("").toLocaleUpperCase("ru") || "ТГ";
}

function scopeLabel({ peer, topic }: Selection) {
  if (topic) return `${peer.title} · ${topic.label}`;
  return peer.forum ? `${peer.title} · Все темы` : peer.title;
}

function usePageFocusAfterAppend(
  rows: string[], pending: boolean, key: string, visible: boolean, fallback: RefObject<HTMLElement | null>,
) {
  const append = useRef<{ key: string; seen: Set<string>; trigger: HTMLButtonElement } | null>(null);
  useLayoutEffect(() => {
    const action = append.current;
    if (!action) return;
    if (!visible || action.key !== key) { append.current = null; return; }
    if (pending) return;
    append.current = null;
    if (document.activeElement !== action.trigger && document.activeElement !== document.body) return;
    const next = rows.find((row) => !action.seen.has(row));
    if (next) document.getElementById(next)?.focus();
    else if (document.activeElement === document.body) fallback.current?.focus();
  }, [fallback, key, pending, rows, visible]);
  return (trigger: HTMLButtonElement) => { append.current = { key, seen: new Set(rows), trigger }; };
}

function pageError(error: Error | null, deadline: number, topics: boolean) {
  if (deadline) return `Telegram ограничил запросы. Повтор доступен после ${retryTime(deadline)}.`;
  const code = error instanceof ApiError ? error.code : null;
  if (code === "telegram_session_missing" || code === "telegram_session_unavailable") return "Сессия Telegram не подключена.";
  if (code === "telegram_session_invalid") return "Сохранённая сессия Telegram недоступна.";
  if (code === "telegram_reader_connecting") return "Подключаем считыватель Telegram…";
  if (code === "telegram_reader_unavailable") return "Считыватель Telegram недоступен.";
  if (code === "stale_catalog_cursor") return "Список изменился. Обновите его.";
  if (code === "telegram_catalog_source_unavailable") return "Форум недоступен. Вернитесь к списку источников и обновите его.";
  return topics ? "Не удалось загрузить список тем Telegram." : "Не удалось загрузить список Telegram.";
}

function scopeError(error: ApiError): Issue {
  const detail = error.detail && typeof error.detail === "object" ? error.detail : {};
  const id = "peer_id" in detail && typeof detail.peer_id === "string" ? detail.peer_id : null;
  const topic = "topic_id" in detail && typeof detail.topic_id === "string" ? detail.topic_id : null;
  const messages: Record<string, string> = {
    registration_scope_unavailable: "Источник или тема изменились. Проверьте выбранную область.",
    registration_scope_overlaps: "Эта область пересекается с добавленным источником. Уберите её из выбора.",
    registration_scope_revoked: "Допуск для этой области отозван. Уберите её из выбора.",
    registration_request_reused: "Этот запрос уже связан с другим выбором. Проверьте добавленные источники.",
    private_topic_required: "Для закрытого форума выберите конкретную тему.",
  };
  return { peerId: id, topicId: topic, text: messages[error.code ?? ""] ?? "Не удалось принять выбор. Проверьте источники.",
    openTopics: error.code === "registration_scope_unavailable" || error.code === "private_topic_required" };
}

function ForumTopics({ peer, chosen, remaining, issue, gate, back, refresh, apply }: {
  peer: Peer; chosen: Selection[]; remaining: number; issue: Issue | null;
  gate: ReturnType<typeof useRetryGate>; back: () => void; refresh: () => void; apply: (rows: Selection[]) => void;
}) {
  const heading = useRef<HTMLHeadingElement>(null);
  const [whole, setWhole] = useState(peer.public && !issue && chosen.some((row) => row.topic === null));
  const [topics, setTopics] = useState(() => chosen.flatMap((row) => row.topic && row.topic.id !== issue?.topicId ? [row.topic] : []));
  const page = useCatalogPages(`${api}/topics`, peerKey(peer), { peer_id: peer.peer_id, peer_kind: peer.peer_kind }, topicSlice, topicKey, gate);
  const topicInput = (topic: Topic) => `telegram-forum-topic-${topic.id}`;
  const focusAfterAppend = usePageFocusAfterAppend(page.rows.map(topicInput), page.pending, peerKey(peer), !whole, heading);
  useLayoutEffect(() => { heading.current?.focus(); }, []);
  const toggle = (topic: Topic) => setTopics((previous) => previous.some((item) => item.id === topic.id)
    ? previous.filter((item) => item.id !== topic.id) : [...previous, topic]);
  const count = whole ? 1 : topics.length;
  const canApply = count <= remaining && (!count || (!page.stale && (!issue || (whole ? page.loaded :
    topics.every((topic) => page.rows.some((row) => row.id === topic.id))))));
  return <section aria-labelledby="telegram-forum-title">
    <button className="button secondary" type="button" onClick={back}>К источникам</button>
    <h2 id="telegram-forum-title" tabIndex={-1} ref={heading}>{peer.title}</h2>
    {peer.public && <fieldset className="telegram-choices">
      <legend>Область чтения</legend>
      <label><input type="radio" name="telegram-forum-scope" checked={!whole} onChange={() => setWhole(false)} />Выбранные темы</label>
      <label><input type="radio" name="telegram-forum-scope" checked={whole} onChange={() => setWhole(true)} />Все темы</label>
    </fieldset>}
    {(!whole || page.stale || (issue && !page.loaded)) && <div aria-busy={page.pending && !page.deadline}>
      {!whole && <div className="telegram-choices">
        {page.rows.map((topic) => {
          const checked = topics.some((item) => item.id === topic.id);
          return <label key={topic.id}><input id={topicInput(topic)} type="checkbox" checked={checked} disabled={!checked && topics.length >= remaining}
            onChange={() => toggle(topic)} />{topic.label}{page.rows.some((other) => other.label === topic.label && other.id !== topic.id)
              && ` · ID ${topic.id}`}</label>;
        })}
      </div>}
      {page.pending && !page.deadline && <p role="status">Загружаем темы…</p>}
      {(page.error || page.deadline > 0) && <p className="notice" role="status">{pageError(page.error, page.deadline, true)}</p>}
      {page.loaded && !page.pending && !page.error && !page.next && !page.rows.length && <p>Доступных тем нет.</p>}
      {(page.stale || (page.error && !page.next)) && <button className="button secondary" type="button"
        disabled={page.pending || Boolean(page.deadline)} onClick={page.first}>{page.stale ? "Обновить список тем" : "Повторить загрузку тем"}</button>}
      {(page.stale || issue) && <button className="button secondary" type="button" onClick={refresh}>Обновить список источников</button>}
      {page.next && !page.stale && <button className="button secondary" type="button"
        disabled={page.pending || Boolean(page.deadline)} onClick={(event) => { focusAfterAppend(event.currentTarget); page.more(); }}>
        {page.error ? "Повторить загрузку тем" : "Загрузить ещё темы"}</button>}
    </div>}
    <div className="actions telegram-actions"><button className="button primary" type="button" disabled={!canApply}
      onClick={() => apply(whole ? [{ peer, topic: null }] : topics.map((topic) => ({ peer, topic })))}>Подтвердить темы</button></div>
  </section>;
}

export function TelegramSourceCatalog({ pending }: { pending: RefObject<CatalogSubmission | null> }) {
  const mutate = useMutation();
  const { csrf } = useClient();
  const { back } = useNavigation();
  const restored = pending.current;
  const [chosen, setChosen] = useState<Selection[]>(restored?.rows ?? []);
  const [screen, setScreen] = useState<Screen>(restored ? { kind: "review", rows: restored.rows } : { kind: "catalog" });
  const [phase, setPhase] = useState<SavePhase>(restored ? "unknown" : "ready");
  const [issue, setIssue] = useState<Issue | null>(null);
  const [message, setMessage] = useState("");
  const [query, setQuery] = useState("");
  const [manual, setManual] = useState<"closed" | "visible" | "hidden">("closed");
  const [manualSaving, setManualSaving] = useState(false);
  const [retryAt, setRetryAt] = useRetryGate();
  const browseGate = useRetryGate();
  const [storageReady, setStorageReady] = useState(Boolean(restored));
  const search = useRef<HTMLInputElement>(null);
  const openingManual = useRef<HTMLButtonElement>(null);
  const review = useRef<HTMLHeadingElement>(null);
  const status = useRef<HTMLParagraphElement>(null);
  const done = useRef<HTMLButtonElement>(null);
  const focusOnCatalog = useRef<string | null>(null);
  const active = useRef(false);
  const running = useRef(false);
  const storageSession = useRef<string | null>(null);
  const normalizedQuery = query.trim();
  const page = useCatalogPages(api, normalizedQuery, { query: normalizedQuery }, catalogSlice, peerKey, browseGate, 180,
    storageReady && screen.kind === "catalog");
  const focusAfterAppend = usePageFocusAfterAppend(page.rows.map(tileId), page.pending, normalizedQuery, screen.kind === "catalog", search);

  useEffect(() => { active.current = true; return () => { active.current = false; }; }, []);
  useEffect(() => {
    let cancelled = false;
    void sessionFingerprint(csrf).then((session) => {
      if (cancelled) return;
      storageSession.current = session;
      if (!pending.current) {
        const command = loadSubmission(session);
        if (command) {
          pending.current = command;
          setChosen(command.rows);
          setScreen({ kind: "review", rows: command.rows });
          setPhase("unknown");
        }
      }
      setStorageReady(true);
    });
    return () => { cancelled = true; };
  }, [csrf, pending]);
  useLayoutEffect(() => {
    if (screen.kind === "catalog" && focusOnCatalog.current) {
      const target = document.getElementById(focusOnCatalog.current);
      focusOnCatalog.current = null;
      if (target instanceof HTMLButtonElement && !target.disabled) target.focus();
      else search.current?.focus();
    } else if (screen.kind === "review") review.current?.focus();
    else if (screen.kind === "saved") status.current?.focus();
  }, [screen.kind]);
  useLayoutEffect(() => {
    if (screen.kind === "review" && message && ["unknown", "missing", "conflict", "ready"].includes(phase)) status.current?.focus();
  }, [message, phase, screen.kind]);

  const closeManual = useCallback(() => {
    setManual("hidden");
    openingManual.current?.focus();
  }, []);
  const backFromTopics = useCallback((peer: Peer) => {
    focusOnCatalog.current = tileId(peer);
    setScreen({ kind: "catalog" });
  }, []);
  useEffect(() => {
    if (screen.kind !== "topics") return;
    const escape = (event: KeyboardEvent) => { if (event.key === "Escape") backFromTopics(screen.peer); };
    document.addEventListener("keydown", escape);
    return () => document.removeEventListener("keydown", escape);
  }, [backFromTopics, screen]);

  function choose(peer: Peer) {
    if (manualSaving) return;
    if (peer.forum) { setScreen({ kind: "topics", peer }); return; }
    if (chosen.some((row) => peerKey(row.peer) === peerKey(peer))) {
      setChosen((previous) => previous.filter((row) => peerKey(row.peer) !== peerKey(peer)));
      if (issue?.peerId === peer.peer_id) setIssue(null);
    } else if (chosen.length < maxSelection) setChosen((previous) => [...previous, { peer, topic: null }]);
  }

  function remove(row: Selection) {
    const remaining = chosen.filter((item) => scopeKey(item) !== scopeKey(row));
    setChosen(remaining);
    if (issue?.peerId === row.peer.peer_id && (issue.topicId === null || issue.topicId === row.topic?.id)) setIssue(null);
    if (remaining.length && !issue) done.current?.focus();
    else search.current?.focus();
  }

  function edit() {
    pending.current = null;
    clearTelegramSubmission();
    setMessage("");
    setPhase("ready");
    const selected = chosen.find((row) => row.peer.peer_id === issue?.peerId)?.peer;
    const peer = selected && (page.rows.find((row) => peerKey(row) === peerKey(selected)) ?? selected);
    if (peer?.forum && issue?.openTopics) { setScreen({ kind: "topics", peer }); return; }
    focusOnCatalog.current = peer ? tileId(peer) : "telegram-review";
    setScreen({ kind: "catalog" });
  }

  async function submit(check: boolean) {
    if (screen.kind !== "review" || running.current || retryAt) return;
    if (check && !pending.current) return;
    const command = pending.current ?? { requestId: crypto.randomUUID(), rows: screen.rows };
    pending.current = command;
    if (storageSession.current) {
      try { sessionStorage.setItem(pendingStorage, JSON.stringify({ session: storageSession.current, command })); }
      catch { /* Retain the command in memory while this tab is open. */ }
    }
    running.current = true;
    setMessage("");
    setPhase(check ? "checking" : "saving");
    try {
      const receipt = check ? await mutate<Receipt>(`${registrations}/${command.requestId}`, undefined, "GET")
        : await mutate<Receipt>(registrations, { request_id: command.requestId, sources: command.rows.map(({ peer, topic }) => ({
          peer_id: peer.peer_id, peer_kind: peer.peer_kind, username: peer.username, topic_id: topic?.id ?? null,
        })) });
      if (!active.current) return;
      pending.current = null;
      clearTelegramSubmission();
      setChosen([]);
      setPhase("ready");
      setScreen({ kind: "saved", count: receipt.source_ids.length });
    } catch (error) {
      if (!active.current) return;
      if (check && error instanceof ApiError && error.code === "registration_receipt_unavailable") {
        setMessage("Результат пока не найден. Можно повторить отправку того же выбора.");
        setPhase("missing");
      } else if (!check && error instanceof ApiError && (error.status === 422 || error.status === 409)) {
        pending.current = null;
        clearTelegramSubmission();
        const conflict = scopeError(error);
        setIssue(conflict.peerId ? conflict : null);
        setMessage(conflict.text);
        setPhase("conflict");
      } else if (!check && error instanceof ApiError && error.code === "telegram_rate_limited" && retryDeadline(error)) {
        const deadline = retryDeadline(error);
        setRetryAt(deadline);
        setMessage(`Telegram ограничил запросы. Повтор доступен после ${retryTime(deadline)}.`);
        setPhase("ready");
      } else {
        setMessage("Ответ о сохранении не получен. Проверьте результат этого добавления.");
        setPhase("unknown");
      }
    } finally { running.current = false; }
  }

  const pendingPhase = phase === "saving" || phase === "checking" || phase === "unknown" || phase === "missing";
  const saving = phase === "saving" || phase === "checking";
  const canConnect = page.error instanceof ApiError && page.error.code === "telegram_session_missing";
  const blocked = Boolean(issue) || manualSaving;
  const selectedPeers = new Set(chosen.map(({ peer }) => peerKey(peer)));
  return <div className="telegram-catalog-page">
    <Page title="Добавить источники Telegram" action={screen.kind === "catalog" && <Link className="link-button secondary"
      href={locationFor("source-kind")} onClick={(event) => { event.preventDefault(); back(locationFor("source-kind"), "source-kind"); }}>
      К выбору типа источника</Link>} />
    {!storageReady && <p role="status">Проверяем состояние добавления…</p>}
    <section className="stack telegram-catalog" data-page-ready={storageReady || undefined} hidden={!storageReady}>
      <div hidden={screen.kind !== "catalog"}>
        <label className="telegram-search" htmlFor="telegram-source-search">Поиск по названию</label>
        <input ref={search} id="telegram-source-search" type="search" value={query} placeholder="Канал или чат"
          onChange={(event) => setQuery(event.target.value)} />
        <div className="telegram-grid" aria-busy={page.pending}>
          {page.rows.map((peer) => {
            const selected = selectedPeers.has(peerKey(peer));
            return <button id={tileId(peer)} key={peerKey(peer)} type="button" className="button secondary telegram-tile"
              aria-pressed={selected} disabled={manualSaving || (!peer.forum && !selected && chosen.length >= maxSelection)}
              onClick={() => choose(peer)}>
              <span className="telegram-initials" aria-hidden="true">{initials(peer.title)}</span>
              <strong>{peer.title}</strong><span className="meta">{peerType(peer)}</span>
              {selected && <span className="telegram-tile-check" aria-hidden="true">✓</span>}
            </button>;
          })}
        </div>
        {page.pending && !page.deadline && <p role="status">Загружаем источники…</p>}
        {(page.error || page.deadline > 0) && <p className="notice" role="status">{pageError(page.error, page.deadline, false)}</p>}
        {page.loaded && !page.pending && !page.error && !page.next && !page.rows.length && <p>Совпадений нет.</p>}
        {canConnect && <button id={qrTrigger} className="button primary" type="button" disabled={manualSaving}
          onClick={() => setScreen({ kind: "qr" })}>Подключить Telegram по QR</button>}
        {(page.stale || issue || (page.error && !page.next && !canConnect)) && <button className="button secondary" type="button"
          disabled={page.pending || Boolean(page.deadline)} onClick={page.first}>{page.stale || issue ? "Обновить список" : "Повторить"}</button>}
        {page.next && !page.stale && <button className="button secondary" type="button" disabled={page.pending || Boolean(page.deadline)}
          onClick={(event) => { focusAfterAppend(event.currentTarget); page.more(); }}>{page.error ? "Повторить загрузку" : "Загрузить ещё"}</button>}
        <section className="case-block" aria-labelledby="telegram-selected">
          <h2 id="telegram-selected">Выбранные источники{chosen.length > 0 && ` · ${chosen.length}`}</h2>
          <div className="telegram-selected">
            {chosen.map((row) => <button key={scopeKey(row)} className="button secondary" type="button" disabled={manualSaving}
              aria-label={`Убрать ${scopeLabel(row)}`} onClick={() => remove(row)}>{scopeLabel(row)} <span aria-hidden="true">×</span></button>)}
          </div>
          {chosen.length === maxSelection && <p className="meta">За одно добавление можно выбрать до 12 областей.</p>}
          {issue && screen.kind === "catalog" && <p className="notice" role="status">{issue.text}</p>}
        </section>
        <div className="actions telegram-actions">
          <button ref={done} id="telegram-review" className="button primary" type="button" disabled={!chosen.length || blocked} onClick={() => {
            setPhase("ready"); setMessage(""); setScreen({ kind: "review", rows: [...chosen] });
          }}>Проверить и добавить</button>
          <button ref={openingManual} className="button secondary" type="button" aria-expanded={manual === "visible"}
            disabled={manualSaving} onClick={() => setManual(manual === "visible" ? "hidden" : "visible")}>Ввести адрес</button>
        </div>
      </div>
      {screen.kind === "qr" && <TelegramQrLogin onBack={(saved) => {
        focusOnCatalog.current = saved ? "telegram-source-search" : qrTrigger;
        setScreen({ kind: "catalog" });
        if (saved) page.first();
      }} />}
      {screen.kind === "topics" && <ForumTopics key={peerKey(screen.peer)} peer={screen.peer}
        chosen={chosen.filter((row) => peerKey(row.peer) === peerKey(screen.peer))}
        remaining={maxSelection - chosen.filter((row) => peerKey(row.peer) !== peerKey(screen.peer)).length}
        issue={issue?.peerId === screen.peer.peer_id ? issue : null} gate={browseGate} back={() => backFromTopics(screen.peer)}
        refresh={() => {
          const target = screen.peer.username ?? screen.peer.title;
          if (target === normalizedQuery) page.first();
          else setQuery(target);
          focusOnCatalog.current = "telegram-source-search";
          setScreen({ kind: "catalog" });
        }} apply={(rows) => {
          setChosen((previous) => [...previous.filter((row) => peerKey(row.peer) !== peerKey(screen.peer)), ...rows]);
          if (issue?.peerId === screen.peer.peer_id) setIssue(null);
          backFromTopics(screen.peer);
        }} />}
      {screen.kind === "review" && <section aria-labelledby="telegram-review-title">
        <h2 id="telegram-review-title" tabIndex={-1} ref={review}>Проверка выбранных областей</h2>
        <ul className="telegram-review-list">
          {screen.rows.map((row) => <li key={scopeKey(row)}>{scopeLabel(row)}{row.topic && ` · ID ${row.topic.id}`} · Нужен допуск</li>)}
        </ul>
        {(message || phase === "unknown") && <p className="notice" role="status" tabIndex={-1} ref={status}>
          {message || "Ответ о сохранении не получен. Проверьте результат этого добавления."}</p>}
        {saving && <p role="status">{phase === "saving" ? "Добавляем источники…" : "Проверяем результат…"}</p>}
        <div className="actions telegram-actions">
          {phase === "ready" && <button className="button primary" type="button" disabled={Boolean(retryAt)}
            onClick={() => void submit(false)}>Добавить источники</button>}
          {!pendingPhase && !retryAt && <button className="button secondary" type="button" onClick={edit}>Вернуться к выбору</button>}
          {(phase === "unknown" || phase === "missing") && <button className="button primary" type="button"
            onClick={() => void submit(true)}>Проверить результат</button>}
          {phase === "missing" && <button className="button secondary" type="button" onClick={() => void submit(false)}>Повторить отправку</button>}
        </div>
      </section>}
      {screen.kind === "saved" && <>
        <p role="status" tabIndex={-1} ref={status}>Источники добавлены ({screen.count}). Для чтения каждой области нужен допуск.</p>
        <Link className="link-button primary" href={locationFor("sources")}>К источникам</Link>
      </>}
    </section>
    {manual !== "closed" && <ManualTelegramSource visible={manual === "visible" && screen.kind === "catalog"}
      onCancel={closeManual} onSaving={setManualSaving} />}
  </div>;
}
