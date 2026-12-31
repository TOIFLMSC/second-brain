import { useEffect, useRef, useState } from "react";
import { ApiError, dateLabel, request, withQuery } from "./api";
import type { Decision, Idea, TelegramCard } from "./api";
import { cardCode } from "./Decisions";
import { ideaLocation, Link, locationFor, useNavigation } from "./navigation";

type Entry = { id: string; title: string; meta: string; href: string };
type SearchReply = { key: string; entries: Entry[]; error: string | null };
type SearchPosition = { text: string; date: string; selected: string; scroll: number };

export function Search({ expire }: { expire: () => void }) {
  const { go } = useNavigation();
  const opener = useRef<HTMLButtonElement>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  const input = useRef<HTMLInputElement>(null);
  const invoker = useRef<HTMLElement | null>(null);
  const returning = useRef<SearchPosition | null>(null);
  const positions = useRef(new Map<string, SearchPosition>());
  const [open, setOpen] = useState(false);
  const [text, setText] = useState("");
  const [date, setDate] = useState("");
  const [attempt, retry] = useState(0);
  const [reply, setReply] = useState<SearchReply | null>(null);
  const query = text.trim();
  const byCode = cardCode.test(query);
  const key = `${query}\n${byCode ? "" : date}`;
  const results = reply?.key === key ? reply : null;

  useEffect(() => {
    function show(origin: HTMLElement | null, restoring = false) {
      if (dialog.current?.open) { input.current?.focus(); return; }
      invoker.current = origin;
      if (!restoring) returning.current = null;
      dialog.current?.showModal();
      setOpen(true);
      input.current?.focus();
    }
    function keyDown(event: KeyboardEvent) {
      if (!(event.ctrlKey || event.metaKey) || event.key.toLowerCase() !== "k") return;
      event.preventDefault();
      const active = document.activeElement;
      show(active instanceof HTMLElement && active !== document.body ? active : opener.current);
    }
    function restore() {
      const position = positions.current.get(history.state?.restoreSearch);
      if (!position) return;
      returning.current = position;
      setText(position.text);
      setDate(position.date);
      setReply(null);
      retry((value) => value + 1);
      show(opener.current, true);
    }
    document.addEventListener("keydown", keyDown);
    window.addEventListener("popstate", restore);
    return () => {
      document.removeEventListener("keydown", keyDown);
      window.removeEventListener("popstate", restore);
    };
  }, []);

  useEffect(() => {
    if (!open || !query) return;
    const refresh = () => { if (document.visibilityState === "visible") retry((value) => value + 1); };
    const timer = window.setInterval(refresh, 15_000);
    window.addEventListener("focus", refresh);
    document.addEventListener("visibilitychange", refresh);
    return () => {
      window.clearInterval(timer);
      window.removeEventListener("focus", refresh);
      document.removeEventListener("visibilitychange", refresh);
    };
  }, [open, query]);

  useEffect(() => {
    if (!open || !query) return;
    const controller = new AbortController();
    const timer = window.setTimeout(async () => {
      try {
        let entries: Entry[];
        if (byCode) {
          const card = await request<TelegramCard>(withQuery("/owner/telegram/card-code", { code: query }), { signal: controller.signal });
          const decision = query.toUpperCase().startsWith("RD-") && card.decision_id;
          const meta = decision
            ? await request<Decision>(`/decisions/${encodeURIComponent(decision)}`, { signal: controller.signal })
            : await request<Idea>(withQuery(`/api/ideas/${encodeURIComponent(card.idea_id)}`, { version: card.version }), { signal: controller.signal });
          entries = [{
            id: decision || card.idea_id, title: card.title,
            meta: [decision ? "Решение" : "Карточка", meta.project_name,
              dateLabel("decided_at" in meta ? meta.decided_at : meta.published_at), query.toUpperCase(), `редакция ${card.version}`].filter(Boolean).join(" · "),
            href: decision ? locationFor("entry", { id: decision, from: "search" })
              : ideaLocation(card.idea_id, { version: card.version, from: "search" }),
          }];
          if ("evidence_status" in meta && meta.evidence_status !== "available") throw new ApiError(404, null);
        } else {
          const decisions = await request<Decision[]>(withQuery("/decisions", { q: query, date }), { signal: controller.signal });
          entries = decisions.flatMap((decision) => decision.evidence_status === "available" && decision.title ? [{
            id: decision.id, title: decision.title,
            meta: ["Решение", decision.project_name, dateLabel(decision.decided_at)].filter(Boolean).join(" · "),
            href: locationFor("entry", { id: decision.id, from: "search" }),
          }] : []);
        }
        if (!controller.signal.aborted) {
          const active = document.activeElement?.id;
          if (active?.startsWith("search-result-") && !entries.some((entry) => active === `search-result-${entry.id}`)) input.current?.focus();
          setReply({ key, entries, error: null });
        }
      } catch (error) {
        if (controller.signal.aborted) return;
        if (error instanceof ApiError && error.status === 401) { expire(); return; }
        if (document.activeElement?.id.startsWith("search-result-")) input.current?.focus();
        setReply({ key, entries: [], error: error instanceof ApiError && error.status === 404 && byCode
          ? "Карточка или решение по этому коду недоступны."
          : "Сервис поиска недоступен. Повторите поиск." });
      }
    }, 140);
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [open, query, byCode, date, key, attempt, expire]);

  useEffect(() => {
    if (open) input.current?.focus();
  }, [open]);

  useEffect(() => {
    const position = returning.current;
    if (!open || !results || !position) return;
    const link = document.getElementById(`search-result-${position.selected}`);
    (link ?? input.current)?.focus({ preventScroll: true });
    if (dialog.current) dialog.current.scrollTop = position.scroll;
    returning.current = null;
  }, [open, results]);

  return <>
    <button className="button secondary search-open" type="button" ref={opener} id="open-search"
      aria-keyshortcuts="Control+k Meta+k" onClick={() => {
        invoker.current = opener.current;
        returning.current = null;
        setReply(null);
        dialog.current?.showModal();
        setOpen(true);
        input.current?.focus();
      }}>Поиск <kbd>Ctrl K</kbd></button>
    <dialog ref={dialog} className="owner-search" aria-labelledby="owner-search-title"
      onClose={() => {
        if (dialog.current?.open) return;
        setOpen(false);
        setReply(null);
        if (dialog.current?.returnValue === "result") return;
        const target = invoker.current;
        (target?.getClientRects().length ? target : opener.current)?.focus();
      }} onCancel={(event) => { event.preventDefault(); dialog.current?.close("dismiss"); }}
      onKeyDown={(event) => {
        const links = Array.from(dialog.current?.querySelectorAll<HTMLAnchorElement>(".search-results a") ?? []);
        const active = document.activeElement;
        const index = links.findIndex((link) => link === active);
        if (!links.length || (index < 0 && active !== input.current)) return;
        if (event.key === "ArrowDown") { event.preventDefault(); links[Math.min(index + 1, links.length - 1)].focus(); }
        if (event.key === "ArrowUp") {
          event.preventDefault();
          (index === 0 ? input.current : links[index < 0 ? links.length - 1 : index - 1])?.focus();
        }
        if (event.key === "Enter" && active === input.current) { event.preventDefault(); links[0].click(); }
      }}>
      <header className="search-heading"><h2 id="owner-search-title">Поиск</h2>
        <button className="button secondary" onClick={() => dialog.current?.close("dismiss")}>Закрыть</button></header>
      {open && <>
      <form className="form" onSubmit={(event) => { event.preventDefault(); setReply(null); retry((value) => value + 1); }}>
        <label>Причина решения или код<input type="search" value={text} ref={input} maxLength={200} aria-describedby="owner-search-help"
          onChange={(event) => { setText(event.target.value); returning.current = null; }} /></label>
        <p className="meta" id="owner-search-help">Фраза ищется в причинах решений. Полный код SB- или RD- открывает точную запись.</p>
        <label>Дата решения<input type="date" value={date} disabled={byCode} onChange={(event) => setDate(event.target.value)} /></label>
        {byCode && <p className="meta">Дата применяется к поиску по фразе.</p>}
        <div><button className="button secondary" type="submit">Найти</button></div>
      </form>
      <p className="search-status" role="status">{query && (!results ? "Ищем…" : results.error ?? (results.entries.length
        ? `Результатов: ${results.entries.length}` : "Совпадений нет. Измените фразу, код или дату."))}</p>
      {results?.entries.length ? <ul className="ledger search-results">{results.entries.map((entry) => <li key={entry.id}>
        <Link className="record-link" href={entry.href} id={`search-result-${entry.id}`} onClick={(event) => {
          if (event.button || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
          event.preventDefault();
          if (event.currentTarget.href === window.location.href) {
            dialog.current?.close("dismiss");
            return;
          }
          const id = crypto.randomUUID();
          const previous = history.state?.restoreSearch;
          if (previous) positions.current.delete(previous);
          positions.current.set(id, { text, date, selected: entry.id, scroll: dialog.current?.scrollTop ?? 0 });
          history.replaceState({ ...history.state, restoreSearch: id }, "");
          setOpen(false);
          setReply(null);
          dialog.current?.close("result");
          go(entry.href);
        }}>{entry.title}</Link><p className="meta">{entry.meta}</p>
      </li>)}</ul> : null}
      </>}
    </dialog>
  </>;
}
