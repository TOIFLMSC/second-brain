import { useLayoutEffect, useRef, useState } from "react";
import { ApiError, withQuery } from "./api";
import type { Idea } from "./api";
import { Link, useNavigation } from "./navigation";
import { Notice, Page, RequestFailure, useLoad, useMutation } from "./state";

const labels = {
  known: "Уже знаю", not_project: "Не мой проект", tried: "Уже пробовал", later: "Позже",
};
type Reason = keyof typeof labels;
type Action = Reason | "feed";
type Receipt = { id: string; sequence: number; action: Action | "undo"; recorded_at: string };
type Entry = Receipt & { title: string | null; project_name: string | null; undone: boolean };
type Preview = {
  fingerprint: string; title: string; project_name: string; source_name: string;
  affected_title: string | null; unaffected_title: string | null;
};
type Operation = { path: string; body: Record<string, unknown> & { id: string } };
type Pending = "idle" | "working" | "unknown" | "absent" | "conflict";

function useReceipt(onSaved: (receipt: Receipt) => void) {
  const mutate = useMutation();
  const [status, setStatus] = useState<Pending>("idle");
  const pending = useRef<Operation | null>(null);
  const busy = useRef(false);

  const perform = async (operation: Operation, verify = false) => {
    if (busy.current) return;
    busy.current = true;
    pending.current = operation;
    setStatus("working");
    try {
      const saved = verify
        ? await mutate<Receipt>(`/brief/feedback/${operation.body.id}`, undefined, "GET")
        : await mutate<Receipt>(operation.path, operation.body);
      pending.current = null;
      setStatus("idle");
      onSaved(saved);
    } catch (error) {
      if (verify && error instanceof ApiError && error.status === 404) setStatus("absent");
      else if (!verify && error instanceof ApiError && error.status === 409) setStatus("conflict");
      else setStatus("unknown");
    } finally {
      busy.current = false;
    }
  };
  return {
    status, perform,
    recover: () => { if (pending.current) void perform(pending.current, status !== "absent"); },
    reset: () => { pending.current = null; setStatus("idle"); },
  };
}

function ReceiptNotice({ status, recover }: { status: Pending; recover: () => void }) {
  if (status === "working") return <Notice>Подождите, проверяем квитанцию…</Notice>;
  if (status === "conflict") return <Notice>Это подтверждение устарело. Откройте актуальное состояние.</Notice>;
  if (status === "idle") return null;
  return <Notice action={<button className="button secondary" onClick={recover}>
    {status === "unknown" ? "Проверить состояние" : "Повторить подтверждение"}
  </button>}>
    {status === "unknown" ? "Сохранение не подтверждено." : "Квитанция пока не найдена."}
  </Notice>;
}

function Undo({ id, onSaved, onConflict }: { id: string; onSaved: () => void; onConflict: () => void }) {
  const operation = useReceipt(onSaved);
  return operation.status === "idle" ? <button className="button secondary" onClick={() => {
    void operation.perform({ path: "/brief/feedback/undo", body: { id: crypto.randomUUID(), receipt_id: id } });
  }}>Отменить действие</button> : <>
    <ReceiptNotice status={operation.status} recover={operation.recover} />
    {operation.status === "conflict" && <button className="button secondary" onClick={onConflict}>Обновить состояние</button>}
  </>;
}

type Step = "closed" | "choose" | "preview" | "rule" | "saved" | "undone" | "stale";

export function BriefFeedback({ idea, version, timezone, onOpen, onClose, onChanged, onUpdatedCard }: {
  idea: string; version: number; timezone: string; onOpen: () => void; onClose: () => void;
  onChanged: () => void; onUpdatedCard: (version: number) => void;
}) {
  const mutate = useMutation();
  const [step, setStep] = useState<Step>("closed");
  const [reason, setReason] = useState<Reason>("not_project");
  const [date, setDate] = useState("");
  const [preview, setPreview] = useState<Preview | null>(null);
  const [rulePreview, setRulePreview] = useState<Preview | null>(null);
  const [loading, setLoading] = useState(false);
  const [failed, setFailed] = useState(false);
  const [saved, setSaved] = useState<Receipt | null>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const wasOpen = useRef(false);
  const current = step === "rule" ? rulePreview : preview;
  const operation = useReceipt((receipt) => {
    setSaved(receipt);
    setStep("saved");
    onChanged();
  });

  useLayoutEffect(() => {
    if (step === "closed") {
      if (wasOpen.current) (trigger.current ?? document.getElementById("page-title"))?.focus();
    } else {
      wasOpen.current = true;
      heading.current?.focus();
    }
  }, [step]);

  const draft = (action: Action) => ({
    idea_id: idea, version, timezone, action, not_before: action === "later" && date ? date : null,
  });
  const showPreview = async (action: Action) => {
    setLoading(true);
    setFailed(false);
    try {
      const result = await mutate<Preview>("/brief/feedback/preview", draft(action));
      if (action === "feed") setRulePreview(result);
      else setPreview(result);
      setStep(action === "feed" ? "rule" : "preview");
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) setStep("stale");
      else setFailed(true);
    } finally {
      setLoading(false);
    }
  };
  const close = () => {
    setStep("closed");
    setFailed(false);
    operation.reset();
    onClose();
  };
  const back = () => {
    if (loading || !["idle", "absent"].includes(operation.status)) return;
    setFailed(false);
    operation.reset();
    if (step === "rule") setStep("preview");
    else if (step === "preview") setStep("choose");
    else close();
  };
  const confirm = () => {
    if (!current) return;
    const body = { id: crypto.randomUUID(), draft: draft(step === "rule" ? "feed" : reason), fingerprint: current.fingerprint };
    void operation.perform({ path: "/brief/feedback", body });
  };
  const openUpdated = async () => {
    setFailed(false);
    setLoading(true);
    try {
      const currentIdea = await mutate<Idea>(`/api/ideas/${idea}`, undefined, "GET");
      operation.reset();
      onUpdatedCard(currentIdea.current_version);
      setStep("choose");
    } catch (error) {
      setFailed(true);
    } finally {
      setLoading(false);
    }
  };
  const stateHeading = step === "choose" ? "Почему находка сейчас не нужна"
    : step === "saved" ? (saved?.action === "feed" ? "Предпочтение сохранено" : "Уточнение сохранено")
    : step === "undone" ? "Действие отменено"
    : step === "stale" || operation.status === "conflict" ? "Карточка обновилась"
    : step === "rule" ? "Предпочтение проекта" : "Проверьте изменение";
  const effect = {
    known: "Те же сведения не будут повторяться для этого проекта.",
    not_project: "Эта связь с проектом скрыта. В другом проекте находка остаётся.",
    tried: "Та же проверка не будет предложена снова.",
    later: `Карточка вернётся при новом основании${date ? ` с ${date.split("-").reverse().join(".")}` : ""}.`,
  };

  return <section className="case-block brief-feedback" aria-labelledby={step === "closed" ? undefined : "feedback-title"}
    onKeyDown={(event) => {
      if (event.key === "Escape" && step !== "closed") { event.preventDefault(); back(); }
    }}>
    {step === "closed" ? <div className="case-actions">
      <button ref={trigger} className="button secondary" onClick={() => {
        setReason("not_project"); setDate(""); onOpen(); setStep("choose");
      }}>Уточнить обзор</button>
    </div> : <h3 ref={heading} id="feedback-title" tabIndex={-1}>{stateHeading}</h3>}
    {step === "choose" && <form onSubmit={(event) => { event.preventDefault(); void showPreview(reason); }}>
      <fieldset><legend>Причина</legend>{(Object.keys(labels) as Reason[]).map((value) => <label key={value}>
        <input type="radio" name="brief-reason" checked={reason === value} onChange={() => setReason(value)} /> {labels[value]}
      </label>)}</fieldset>
      {reason === "later" && <>
        <p>Вернуть в обзор, когда появится новое основание.</p>
        <div className="field"><label htmlFor="brief-feedback-date">Не раньше даты</label>
          <input id="brief-feedback-date" type="date" value={date} onChange={(event) => setDate(event.currentTarget.value)} />
        </div>
      </>}
      <div className="case-actions">
        <button className="button primary" disabled={loading}>Посмотреть изменения</button>
        <button type="button" className="button secondary" disabled={loading} onClick={close}>Отмена</button>
      </div>
    </form>}
    {(step === "preview" || step === "rule") && current && operation.status !== "conflict" && <>
      <dl className="feedback-comparison">
        {step === "rule" ? <>
          <dt>Правило</dt><dd>Показывать ниже находки из «{current.source_name}».</dd>
          <dt>Область</dt><dd>Проект «{current.project_name}»</dd>
          <dt>Изменится</dt><dd>{current.affected_title ? `«${current.affected_title}» уступит место находкам из других источников.`
            : "В сегодняшнем обзоре позиции сохранятся."}</dd>
          <dt>Останется</dt><dd>{current.unaffected_title ? `«${current.unaffected_title}» останется на прежнем месте.`
            : "Находки из других источников сохранят свой приоритет."}</dd>
        </> : <>
          <dt>Причина</dt><dd>{labels[reason]}</dd>
          <dt>Область</dt><dd>Эта находка в проекте «{current.project_name}»</dd>
          <dt>До</dt><dd>В обзоре есть «{current.title}».</dd>
          <dt>После</dt><dd>{effect[reason]}</dd>
        </>}
      </dl>
      {operation.status === "idle" && <div className="case-actions">
        <button className="button primary" disabled={loading} onClick={confirm}>
          {step === "rule" ? "Сохранить предпочтение" : "Подтвердить изменение"}
        </button>
        {step === "preview" && <button className="button secondary" disabled={loading}
          onClick={() => void showPreview("feed")}>Настроить предпочтение проекта</button>}
        <button className="button secondary" onClick={back} disabled={loading}>
          {step === "rule" ? "К уточнению" : "К причине"}
        </button>
      </div>}
      <ReceiptNotice status={operation.status} recover={operation.recover} />
      {operation.status === "absent" && <button className="button secondary" onClick={back}>
        {step === "rule" ? "К уточнению" : "К причине"}
      </button>}
    </>}
    {(step === "stale" || operation.status === "conflict") && <>
      <Notice>Сверьте новую редакцию перед подтверждением.</Notice>
      <button className="button secondary" disabled={loading} onClick={() => void openUpdated()}>Открыть обновлённую карточку</button>
    </>}
    {step === "saved" && saved && <>
      <Notice>{saved.action === "feed" ? `Настройка влияет на находки из «${rulePreview?.source_name}» в этом проекте.`
        : `Уточнение влияет на эту находку в проекте «${preview?.project_name}».`}</Notice>
      <div className="case-actions"><Undo id={saved.id} onSaved={() => { setStep("undone"); onChanged(); }}
        onConflict={() => { setStep("undone"); onChanged(); }} />
        <button className="button secondary" onClick={close}>К карточке</button></div>
    </>}
    {step === "undone" && <><Notice>Действие отменено. Обзор обновлён.</Notice>
      <button className="button secondary" onClick={close}>К карточке</button></>}
    {loading && <Notice>Готовим предпросмотр…</Notice>}
    {failed && <Notice>{step === "stale" || operation.status === "conflict"
      ? "Обновлённая карточка недоступна." : "Предпросмотр недоступен. Попробуйте ещё раз."}</Notice>}
  </section>;
}

const localTimestamp = new Intl.DateTimeFormat("ru", { timeZone: "Europe/Moscow", dateStyle: "medium", timeStyle: "short" });

export function BriefFeedbackHistory({ home }: { home: string }) {
  const { back } = useNavigation();
  const [before, setBefore] = useState<number | null>(null);
  const [message, setMessage] = useState("");
  const result = useLoad<Entry[]>(withQuery("/brief/feedback", { before }), true);
  return <section className="stack" aria-labelledby="page-title">
    <Page title="История обратной связи" action={<Link className="source-link" href={home} onClick={(event) => {
      if (event.button || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
      event.preventDefault();
      back(home, "today");
    }}>К обзору</Link>} />
    {message && <Notice>{message}</Notice>}
    {result.state === "loading" && <Notice>Загружаем историю…</Notice>}
    {result.state === "error" && <RequestFailure subject="Не удалось открыть историю" error={result.error} retry={result.retry} />}
    {result.state === "ready" && <div data-page-ready className="stack">
      {result.data.length === 0 && <p>На этой странице пока нет действий.</p>}
      {result.data.length > 0 && <ul className="items feedback-history">{result.data.map((item) => <li key={item.id}>
        <h2>{item.action === "feed" ? "Предпочтение проекта" : item.action === "undo" ? "Отмена действия" : labels[item.action]}</h2>
        <p>{item.title ?? "Карточка недоступна"}{item.project_name && ` · ${item.project_name}`}</p>
        <p className="meta">{localTimestamp.format(new Date(item.recorded_at))}{item.undone && " · Отменено"}</p>
        {item.action !== "undo" && !item.undone && <Undo id={item.id}
          onSaved={() => { setMessage("Действие отменено."); result.retry(); }}
          onConflict={() => { setMessage("Действие уже отменено."); result.retry(); }} />}
      </li>)}</ul>}
      <div className="case-actions">
        {before !== null && <button className="button secondary" onClick={() => setBefore(null)}>К последним действиям</button>}
        {result.data.length === 25 && <button className="button secondary" onClick={() => setBefore(result.data[24].sequence)}>
          Более ранние действия
        </button>}
      </div>
    </div>}
  </section>;
}
