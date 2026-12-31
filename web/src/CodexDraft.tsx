import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, request } from "./api";
import type { Idea } from "./api";
import { Notice, useClient } from "./state";

type Handoff = {
  markdown: string;
  sections: { title: string; body: string }[];
  hash: string;
};

let clipboardQueue = Promise.resolve();

export async function acquireClipboardTurn() {
  const previous = clipboardQueue;
  let release = () => {};
  clipboardQueue = new Promise((resolve) => { release = resolve; });
  await previous;
  return release;
}

function availabilityMessage(error: unknown) {
  if (!(error instanceof ApiError)) return "Связь прервалась. Повторите проверку черновика.";
  if ([403, 404].includes(error.status)) return "Доступ к основанию отозван или материал недоступен.";
  if (error.code === "passport_unconfirmed") return "Подтвердите текущий паспорт проекта перед подготовкой черновика.";
  if (error.code === "project_archived") return "Проект перенесён в архив. Черновик недоступен.";
  if (error.status === 409) return "Основание или паспорт изменились. Откройте актуальную карточку перед копированием.";
  return "Подтвердить актуальность черновика не удалось. Повторите проверку.";
}

export function CodexDraft({ idea, decisionId }: { idea: Idea; decisionId: string }) {
  const { csrf, expire, refreshCoverage } = useClient();
  const opener = useRef<HTMLButtonElement>(null);
  const title = useRef<HTMLHeadingElement>(null);
  const manual = useRef<HTMLTextAreaElement>(null);
  const operation = useRef<{ controller: AbortController; action: "preview" | "copy" | "verify" } | null>(null);
  const [open, setOpen] = useState(false);
  const [draft, setDraft] = useState<Handoff | null>(null);
  const [showManual, setShowManual] = useState(false);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const getDraft = useCallback((signal: AbortSignal, hash?: string) => request<Handoff>("/handoffs", {
    method: "POST", csrf, signal, body: {
      decision_id: decisionId, snapshot_id: `${idea.project_id}:${idea.project_revision}`, mode: "draft", expected_hash: hash,
    },
  }), [csrf, decisionId, idea.project_id, idea.project_revision]);

  useEffect(() => () => operation.current?.controller.abort(), []);
  useEffect(() => { if (open) title.current?.focus(); }, [open]);
  useEffect(() => {
    if (showManual) {
      manual.current?.focus();
      manual.current?.select();
    }
  }, [showManual]);

  const run = useCallback(async (action: "preview" | "copy" | "verify", hash?: string) => {
    if (operation.current) {
      if (action === "verify" || operation.current.action !== "verify") return;
      operation.current.controller.abort();
    }
    const controller = new AbortController();
    operation.current = { controller, action };
    if (action !== "verify") {
      setBusy(true);
      setShowManual(false);
      setMessage("Проверяем редакцию и доступ…");
    }
    let releaseClipboard: (() => void) | undefined;
    try {
      if (action === "copy") {
        // A write already accepted by the browser cannot be aborted on navigation.
        releaseClipboard = await acquireClipboardTurn();
        if (controller.signal.aborted) return;
      }
      const current = await getDraft(controller.signal, hash);
      if (controller.signal.aborted) return;
      setDraft(current);
      if (action === "preview") setMessage(null);
      if (action !== "copy") return;
      try {
        if (!navigator.clipboard) throw new Error("Clipboard unavailable");
        await navigator.clipboard.writeText(current.markdown);
        if (!controller.signal.aborted) setMessage("Черновик скопирован. Вставьте его в выбранный проект Codex.");
      } catch {
        if (controller.signal.aborted) return;
        setShowManual(true);
        setMessage("Браузер ограничил буфер. Скопируйте выделенный текст вручную и вставьте в Codex.");
      }
    } catch (error) {
      if (controller.signal.aborted) return;
      if (error instanceof ApiError && error.status === 401) { expire(); return; }
      if (error instanceof ApiError && [403, 404].includes(error.status)) {
        refreshCoverage(idea.idea_id);
        return;
      }
      setDraft(null);
      setShowManual(false);
      setMessage(availabilityMessage(error));
      title.current?.focus();
    } finally {
      releaseClipboard?.();
      if (!controller.signal.aborted) {
        operation.current = null;
        setBusy(false);
      }
    }
  }, [getDraft, expire, idea.idea_id, refreshCoverage]);

  useEffect(() => {
    if (!draft) return;
    const verify = () => { if (document.visibilityState === "visible") void run("verify", draft.hash); };
    const timer = window.setInterval(verify, 15_000);
    window.addEventListener("focus", verify);
    document.addEventListener("visibilitychange", verify);
    return () => {
      window.clearInterval(timer);
      window.removeEventListener("focus", verify);
      document.removeEventListener("visibilitychange", verify);
    };
  }, [draft?.hash, run]);

  const close = () => {
    operation.current?.controller.abort();
    operation.current = null;
    setOpen(false);
    setDraft(null);
    setShowManual(false);
    setBusy(false);
    setMessage(null);
    requestAnimationFrame(() => opener.current?.focus());
  };

  if (!open) return <div className="case-actions actions"><button ref={opener} className="button primary" onClick={() => {
    setOpen(true); void run("preview");
  }}>Подготовить черновик для Codex</button></div>;

  return <section className="case-block stack codex-draft" aria-labelledby="codex-draft-title" onKeyDown={(event) => {
    if (event.key === "Escape") { event.stopPropagation(); close(); }
  }}>
    <div><button className="button secondary" onClick={close}>К карточке</button></div>
    <h3 ref={title} id="codex-draft-title" tabIndex={-1}>Черновик для Codex</h3>
    <p className="meta">{idea.project_name} · паспорт {idea.project_revision} · карточка {idea.version}</p>
    <p>Скопируйте текст и вставьте его в выбранный проект Codex.</p>
    {message && <Notice>{message}</Notice>}
    {draft && <article className="codex-draft-text" aria-label="Текст черновика">
      {draft.sections.map((section) => <section key={section.title}>
        <h4>{section.title}</h4><p className="preserve-lines">{section.body}</p>
      </section>)}
    </article>}
    <div className="case-actions actions">
      {draft && <button className="button primary" disabled={busy}
        onClick={() => void run("copy", draft.hash)}>Скопировать черновик</button>}
      {!draft && !busy && <button className="button secondary" onClick={() => void run("preview")}>Повторить проверку</button>}
    </div>
    {showManual && draft && <label className="field">Текст для ручного копирования<textarea readOnly rows={8}
      ref={manual} value={draft.markdown} /></label>}
  </section>;
}
