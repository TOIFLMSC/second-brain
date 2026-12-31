import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import { ApiError, request } from "./api";
import { useClient } from "./state";
import { retryDeadline, retryTime, useRetryGate } from "./telegramCatalogPages";

type State = "starting" | "scanning" | "password" | "verifying" | "saved" | "expired" | "failed" | "cancelled";
type QrAttempt = {
  attempt_id: string; state: State; reader: "unavailable" | "missing" | "connecting" | "ready" | "invalid";
  expires_at: string | null; qr_png: string | null; error: string | null; retry_after: number | null;
};
type Action = "start" | "status" | "password";

const endpoint = "/owner/telegram/qr-login";
const working = new Set<State>(["starting", "scanning", "password", "verifying"]);
const pathFor = (id: string) => `${endpoint}/${encodeURIComponent(id)}`;

function problemText(error: string | null) {
  switch (error) {
    case "telegram_qr_password_invalid": return "Пароль не подошёл. Попробуйте ещё раз.";
    case "telegram_qr_session_exists": return "Сессия уже сохранена. Проверьте подключение в каталоге.";
    case "telegram_qr_in_progress": return "Вход уже открыт в другом сеансе. Закройте его и повторите.";
    case "telegram_qr_user_required": return "Для входа нужен пользовательский аккаунт Telegram.";
    case "telegram_qr_rate_limited": return "Telegram ограничил попытки входа.";
    case "telegram_qr_restart_required": return "Сессия сохранена. Перезапустите локальный считыватель и проверьте каталог.";
    case "telegram_reader_unavailable": return "Считыватель Telegram недоступен.";
    default: return "Не удалось получить состояние входа. Повторите проверку.";
  }
}

export function TelegramQrLogin({ onBack }: { onBack: (saved: boolean) => void }) {
  const { csrf, expire } = useClient();
  const heading = useRef<HTMLHeadingElement>(null);
  const passwordInput = useRef<HTMLInputElement>(null);
  const current = useRef<QrAttempt | null>(null);
  const mounted = useRef(false);
  const running = useRef(false);
  const closing = useRef(false);
  const cancelling = useRef(false);
  const seenImage = useRef(false);
  const back = useRef(onBack);
  back.current = onBack;
  const [attempt, setAttempt] = useState<QrAttempt | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [busy, setBusy] = useState(true);
  const [exiting, setExiting] = useState(false);
  const [expiredAt, setExpiredAt] = useState<string | null>(null);
  const [retryAt, setRetryAt] = useRetryGate();

  const abortAttempt = useCallback((id: string) => request<QrAttempt>(pathFor(id), { method: "DELETE", csrf, keepalive: true }), [csrf]);

  const finishClose = useCallback(async () => {
    if (cancelling.current) return;
    cancelling.current = true;
    const active = current.current;
    if (active && working.has(active.state)) {
      try { current.current = await abortAttempt(active.attempt_id); }
      catch { /* The local attempt expires if the reader is unavailable. */ }
    }
    if (mounted.current) back.current(current.current?.state === "saved");
  }, [abortAttempt]);

  const call = useCallback(async (action: Action, secret?: string) => {
    if (running.current || closing.current) return;
    const id = current.current?.attempt_id;
    if (action !== "start" && !id) return;
    running.current = true;
    setBusy(true);
    setProblem(null);
    try {
      const path = action === "start" ? endpoint : pathFor(id!) + (action === "password" ? "/password" : "");
      const next = await request<QrAttempt>(path, { method: action === "status" ? "GET" : "POST", csrf,
        body: action === "password" ? { password: secret } : undefined });
      if (!mounted.current) {
        if (working.has(next.state)) void abortAttempt(next.attempt_id).catch(() => undefined);
        return;
      }
      current.current = next;
      if (next.qr_png) seenImage.current = true;
      if (next.retry_after) setRetryAt(Date.now() + next.retry_after * 1000);
      setAttempt(next);
    } catch (error) {
      if (!mounted.current) return;
      if (error instanceof ApiError && error.status === 401) { expire(); return; }
      const delay = retryDeadline(error);
      if (delay) setRetryAt(delay);
      if (error instanceof ApiError && error.code === "telegram_qr_attempt_unavailable") {
        current.current = null;
        setAttempt(null);
      }
      setProblem(problemText(error instanceof ApiError ? error.code : null));
    } finally {
      running.current = false;
      if (mounted.current) {
        setBusy(false);
        if (closing.current) void finishClose();
      }
    }
  }, [abortAttempt, csrf, expire, finishClose, setRetryAt]);

  useLayoutEffect(() => { heading.current?.focus(); }, []);
  useEffect(() => {
    mounted.current = true;
    void call("start");
    const abandon = () => {
      const active = current.current;
      if (active && working.has(active.state) && !closing.current) void abortAttempt(active.attempt_id).catch(() => undefined);
    };
    window.addEventListener("pagehide", abandon);
    return () => {
      mounted.current = false;
      window.removeEventListener("pagehide", abandon);
      abandon();
    };
  }, [abortAttempt, call]);

  const state = attempt?.state;
  const error = attempt?.error;
  const codeExpiry = attempt?.expires_at;
  const ready = state === "saved" && attempt?.reader === "ready";
  const connecting = state === "saved" && !ready && attempt?.reader === "connecting" && !error;
  const checkReader = state === "saved" && !ready && attempt?.reader !== "invalid" && !error;
  useEffect(() => {
    if (!attempt || busy || exiting || problem || retryAt || (!working.has(attempt.state) && !checkReader)) return;
    const timer = setTimeout(() => { void call("status"); }, 800);
    return () => clearTimeout(timer);
  }, [attempt, busy, call, checkReader, exiting, problem, retryAt]);

  useEffect(() => {
    if (!codeExpiry) return;
    const timer = setTimeout(() => setExpiredAt(codeExpiry), Math.max(0, Date.parse(codeExpiry) - Date.now()));
    return () => clearTimeout(timer);
  }, [codeExpiry]);

  useLayoutEffect(() => {
    if (state === "password" && !problem) passwordInput.current?.focus();
  }, [state, error, problem]);

  const close = useCallback(() => {
    if (closing.current) return;
    closing.current = true;
    setExiting(true);
    if (current.current || !running.current) void finishClose();
  }, [finishClose]);

  useEffect(() => {
    const escape = (event: KeyboardEvent) => { if (event.key === "Escape") { event.preventDefault(); close(); } };
    document.addEventListener("keydown", escape);
    return () => document.removeEventListener("keydown", escape);
  }, [close]);

  const confirm = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const input = passwordInput.current;
    if (!input || busy || exiting || !input.value) return;
    const value = input.value;
    input.value = "";
    void call("password", value);
  };

  const image = !problem && !exiting && codeExpiry && expiredAt !== codeExpiry ? attempt?.qr_png : null;
  const terminal = state === "expired" || state === "cancelled" || state === "failed";
  const prompt = state === "password" && !problem && !exiting;
  const restartRequired = state === "saved" && error === "telegram_qr_restart_required";
  const text = ready ? "Telegram подключён." : restartRequired ? "" : state === "saved"
    ? connecting ? "Сессия сохранена. Подключаем каталог…" : "Сессия сохранена. Каталог пока недоступен."
    : image ? "Ожидаем подтверждение в Telegram." : state === "verifying" ? "Подтверждаем вход…"
    : state === "expired" ? "Попытка входа завершилась. Запросите новый QR-код."
    : state === "cancelled" ? "Вход отменён." : terminal || prompt || problem ? ""
    : seenImage.current ? "Обновляем QR…" : "Получаем QR-код…";
  const notice = problem ?? (state === "failed" || restartRequired || prompt && error ? problemText(error ?? null) : null);
  const action = terminal ? "start" : current.current ? "status" : "start";

  return <section aria-labelledby="telegram-qr-title" className="telegram-qr">
    <h2 id="telegram-qr-title" ref={heading} tabIndex={-1}>Подключить Telegram</h2>
    {!state || state === "starting" || state === "scanning" ?
      <p>Телефон → Telegram → Настройки → Устройства → Подключить устройство</p> : null}
    {image && <img className="telegram-qr-image" src={`data:image/png;base64,${image}`}
      width={216} height={216} alt="QR-код для входа в Telegram" />}
    {text && <p role="status">{text}</p>}
    {notice && <p className="notice" role="alert">{notice}{retryAt ? ` Повтор доступен после ${retryTime(retryAt)}.` : ""}</p>}
    {prompt && <form className="form telegram-qr-password" onSubmit={confirm}>
      <label htmlFor="telegram-qr-password">Пароль двухэтапной проверки</label>
      <input id="telegram-qr-password" type="password" autoComplete="off" ref={passwordInput} required maxLength={512} />
      <button type="submit" className="button primary" disabled={busy}>Подтвердить</button>
    </form>}
    <div className="actions telegram-actions">
      {ready && <button className="button primary" type="button" onClick={close}>Открыть каталог</button>}
      {!ready && (terminal || problem) && <button className="button primary" type="button" disabled={busy || exiting || Boolean(retryAt)}
        onClick={() => void call(action)}>{action === "status" ? "Повторить проверку" : "Запросить новый QR"}</button>}
      {!ready && <button className="button secondary" type="button" disabled={exiting} onClick={close}>
        {exiting ? "Закрываем…" : state === "saved" || terminal ? "К источникам" : "Отменить"}</button>}
    </div>
  </section>;
}
