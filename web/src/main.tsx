import { useCallback, useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import { createRoot } from "react-dom/client";
import { ApiError, request } from "./api";
import type { Session } from "./api";
import { Inbox, CaptureForm } from "./Inbox";
import { Compare, Finding } from "./Idea";
import { DecisionEntry, DecisionJournal } from "./Decisions";
import { Research } from "./Research";
import { Projects } from "./Projects";
import { PersonalBot } from "./PersonalBot";
import { TelegramBatch } from "./TelegramBatch";
import { AddSource, Sources } from "./Sources";
import { clearTelegramSubmission, TelegramSourceCatalog } from "./TelegramSourceCatalog";
import type { CatalogSubmission } from "./TelegramSourceCatalog";
import { AddRssSource, SourceKind, initialRssDraft } from "./RssSources";
import type { RssDraft } from "./RssSources";
import { Today } from "./Today";
import { BriefFeedbackHistory } from "./BriefFeedback";
import { Grouping } from "./Grouping";
import { BriefSchedule } from "./BriefSchedule";
import { Search } from "./Search";
import { PilotComparison } from "./Compare";
import { Link, Navigator, locationFor, useNavigation, usePageFocus } from "./navigation";
import { ClientProvider, Notice, Page, RequestFailure } from "./state";
import type { Draft } from "./state";
import "./style.css";
import "./workspace.css";

type Auth = { state: "loading" | "anonymous" | "expired" }
  | { state: "active"; session: Session }
  | { state: "offline"; error: unknown };

function Login({ expired, signIn }: { expired: boolean; signIn: (session: Session) => void }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const password = useRef<HTMLInputElement>(null);
  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      signIn(await request<Session>("/session", {
        method: "POST", body: { passphrase: password.current?.value },
      }));
    } catch (failure) {
      setError(failure instanceof ApiError && failure.status === 401
        ? "Пароль не подошёл. Проверьте его и попробуйте снова."
        : "Локальный сервис не ответил. Повторите вход.");
      password.current?.focus();
    } finally { setBusy(false); }
  };
  return <section className="stack login">
    <Page title="Вход" />
    {expired && <Notice>Сеанс завершился. После входа вы вернётесь к открытому экрану.</Notice>}
    {error && <Notice>{error}</Notice>}
    <form className="form" onSubmit={(event) => void submit(event)}>
      <label>Пароль<input ref={password} type="password" autoComplete="current-password" required /></label>
      <div><button className="button primary" disabled={busy}>{busy ? "Входим…" : "Войти"}</button></div>
    </form>
  </section>;
}

const tabs = [
  ["inbox", "Входящие"], ["today", "Сегодня"], ["projects", "Проекты"], ["research", "Исследования"],
  ["journal", "Решения"],
  ["sources", "Источники"], ["telegram", "Telegram"],
] as const;

function App() {
  const { location } = useNavigation();
  const query = new URLSearchParams(location);
  const view = query.get("view") ?? "inbox";
  const section = view === "entry" || view === "journal" ? "journal"
    : view === "research" || view === "research-settings" || view === "research-usage" ? "research"
    : view === "schedule" ? "telegram"
    : view === "feedback-history" || view === "grouping" || view === "brief-comparison" ? "today"
    : ["sources", "source", "source-add", "source-catalog", "source-kind", "rss-add", "rss-source"].includes(view) ? "sources"
    : view === "projects" || view === "telegram" || view === "today" ? view : "inbox";
  const [auth, setAuth] = useState<Auth>({ state: "loading" });
  const [boot, retry] = useState(0);
  const [coverage, recheck] = useState(0);
  const [rssDraft, setRssDraft] = useState<RssDraft>(initialRssDraft);
  const drafts = useRef(new Map<string, Draft>());
  const catalogSubmission = useRef<CatalogSubmission | null>(null);
  const expire = useCallback(() => {
    drafts.current.clear();
    catalogSubmission.current = null;
    clearTelegramSubmission();
    setRssDraft(initialRssDraft);
    setAuth({ state: "expired" });
  }, []);
  const refreshCoverage = useCallback((discardDraftFor?: string) => {
    if (discardDraftFor) drafts.current.delete(discardDraftFor);
    recheck((value) => value + 1);
  }, []);
  usePageFocus();

  useEffect(() => {
    const controller = new AbortController();
    setAuth({ state: "loading" });
    request<Session>("/session", { signal: controller.signal }).then(
      (session) => { if (!controller.signal.aborted) setAuth({ state: "active", session }); },
      (error: unknown) => {
        if (controller.signal.aborted) return;
        if (error instanceof ApiError && error.status === 401) {
          clearTelegramSubmission();
          setAuth({ state: query.get("view") ? "expired" : "anonymous" });
        } else setAuth({ state: "offline", error });
      },
    );
    return () => controller.abort();
  // Session discovery runs on startup and explicit retry.
  }, [boot]);

  const active = auth.state === "active";
  const id = query.get("id") ?? "";
  const itemView = view === "idea" || view === "capture-detail";
  useEffect(() => {
    const caption = active ? tabs.find(([key]) => key === section)?.[1] : "Вход";
    document.title = `${caption} — Second Brain`;
  }, [active, section]);
  return <>
    <a className="skip" href="#main">К содержанию</a>
    <header className={active && section !== "research" ? "masthead desk-head" : "masthead"}>
      <div className="masthead-inner">
        <Link className="brand" href={locationFor("inbox")}>Second Brain</Link>
        {active && <nav className="tabs" aria-label="Разделы">
          {tabs.map(([key, title]) => <Link key={key} href={locationFor(key)}
            aria-current={section === key ? "page" : undefined}>{title}</Link>)}
        </nav>}
        {active && <Search expire={expire} />}
      </div>
    </header>
    <main id="main" data-section={active && section !== "research" ? section : undefined} className="workspace" tabIndex={-1}>
      {auth.state === "loading" && <Notice>Проверяем сеанс…</Notice>}
      {auth.state === "offline" && <RequestFailure subject="Локальный сервис недоступен"
        error={auth.error} retry={() => retry((value) => value + 1)} />}
      {(auth.state === "anonymous" || auth.state === "expired") &&
        <Login expired={auth.state === "expired"} signIn={(session) => setAuth({ state: "active", session })} />}
      {auth.state === "active" && <ClientProvider key={coverage} value={{
        csrf: auth.session.csrf_token, expire, refreshCoverage, drafts: drafts.current,
      }}>
        {section === "inbox" && (view === "inbox" || itemView || !["capture", "compare"].includes(view)) &&
          <Inbox key={location} query={query}>
            {view === "telegram-batch" ? <TelegramBatch query={query} /> : itemView ? <Finding id={id} query={query} /> : undefined}
          </Inbox>}
        {view === "capture" && <CaptureForm key={location} projectId={query.get("project")} />}
        {view === "compare" && <Compare key={location} id={id} query={query} />}
        {view === "projects" && <Projects key={location} projectId={id} />}
        {section === "research" && <Research query={query} />}
        {view === "journal" && <DecisionJournal key={location} query={query} />}
        {view === "entry" && <DecisionEntry key={location} id={id} query={query} />}
        {view === "today" && <Today key={location} query={query} />}
        {view === "grouping" && <Grouping query={query} />}
        {view === "brief-comparison" && <PilotComparison key={location} query={query} />}
        {view === "feedback-history" && <BriefFeedbackHistory key={location} home={locationFor("today", {
          day: query.get("day"), project: query.get("project"),
        })} />}
        {view === "schedule" && <BriefSchedule key={location} query={query} />}
        {["sources", "source", "rss-source"].includes(view) && <Sources key={location} id={view === "sources" ? "" : id}
          kind={view === "rss-source" ? "rss" : "telegram"} addFocus={query.get("focus") === "add"}
          beginAdd={() => setRssDraft(initialRssDraft)} invalidateRss={(address) => setRssDraft((draft) =>
            draft.preview && draft.preview.address === address ? { ...draft, preview: null } : draft)} />}
        {view === "source-add" && <AddSource key={location} />}
        {view === "source-catalog" && <TelegramSourceCatalog key={location} pending={catalogSubmission} />}
        {view === "source-kind" && <SourceKind key={location} />}
        {view === "rss-add" && <AddRssSource key={location} draft={rssDraft} change={setRssDraft} confirming={query.get("step") === "preview"} />}
        {view === "telegram" && <PersonalBot key={location} query={query} />}
      </ClientProvider>}
    </main>
  </>;
}

const root = document.getElementById("root");
if (root) createRoot(root).render(<Navigator><App /></Navigator>);
