import { useLayoutEffect, useRef, useState } from "react";
import { ApiError } from "./api";
import { Notice, Page, RequestFailure, useLoad, useMutation } from "./state";

const path = "/owner/telegram/connection";
type Connection = {
  state: "unconfigured" | "unlinked" | "waiting_start" | "waiting_confirmation" | "linked";
  link_id: string | null;
  expires_at: string | null;
};
type Start = Connection & { url: string };

function Pairing({ initial, refresh }: { initial: Connection; refresh: () => void }) {
  const mutate = useMutation();
  const [connection, setConnection] = useState(initial);
  const [deepLink, setDeepLink] = useState<string | null>(null);
  const [confirmUnlink, setConfirmUnlink] = useState(false);
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);
  const title = useRef<HTMLHeadingElement>(null);
  const unbindButton = useRef<HTMLButtonElement>(null);
  const focusHeading = useRef(false);
  const focusUnbind = useRef(false);

  useLayoutEffect(() => {
    if (focusHeading.current) {
      focusHeading.current = false;
      title.current?.focus();
    } else if (focusUnbind.current && !confirmUnlink) {
      focusUnbind.current = false;
      unbindButton.current?.focus();
    }
  }, [busy, connection.state, confirmUnlink]);

  const change = async (action: "start" | "confirm" | "unlink") => {
    if (busy) return;
    const telegram = action === "start" ? window.open("about:blank", "_blank") : null;
    if (telegram) telegram.opener = null;
    setBusy(true);
    setFailure(null);
    try {
      if (action === "start") {
        const next = await mutate<Start>(path);
        setDeepLink(next.url);
        setConnection(next);
        if (telegram && !telegram.closed) telegram.location.replace(next.url);
      } else if (connection.link_id && action === "confirm") {
        setConnection(await mutate<Connection>(`${path}/confirm`, { link_id: connection.link_id }));
        setDeepLink(null);
      } else if (connection.link_id) {
        const intent = connection.state === "linked" ? "unlink" : "cancel";
        await mutate(path, { link_id: connection.link_id, action: intent }, "DELETE");
        setConnection({ state: "unlinked", link_id: null, expires_at: null });
        setDeepLink(null);
        setConfirmUnlink(false);
      }
      focusHeading.current = true;
    } catch (error) {
      telegram?.close();
      setFailure(error instanceof ApiError && error.status === 409
        ? "Состояние привязки изменилось. Проверьте его и повторите действие."
        : "Действие не завершилось. Проверьте состояние подключения.");
    } finally { setBusy(false); }
  };

  const check = async () => {
    if (busy) return;
    setBusy(true);
    setFailure(null);
    try {
      const current = await mutate<Connection>(path, undefined, "GET");
      setConnection(current);
      if (current.state !== "waiting_start" || current.link_id !== connection.link_id) setDeepLink(null);
      if (current.state === "waiting_start") setFailure("Бот ещё не получил команду. Нажмите «Запустить» в личном чате.");
      else focusHeading.current = true;
    } catch (error) {
      if (!(error instanceof ApiError && error.status === 401)) {
        setFailure("Состояние не удалось получить. Проверьте подключение и повторите.");
      }
    } finally { setBusy(false); }
  };

  const heading = confirmUnlink ? "Отвязать личный чат?" : {
    unconfigured: "Личный бот не настроен",
    unlinked: "Личный чат не привязан",
    waiting_start: "Запустите бота",
    waiting_confirmation: "Бот запущен",
    linked: "Личный чат привязан",
  }[connection.state];

  return <section className="telegram-connection" data-page-ready aria-labelledby="telegram-link-state">
    <h2 id="telegram-link-state" ref={title} tabIndex={-1}>{heading}</h2>
    {confirmUnlink ? <>
      <p>Чтобы снова использовать чат, понадобится новая привязка.</p>
      <div className="actions">
        <button className="button primary" disabled={busy} onClick={() => void change("unlink")}>Отвязать чат</button>
        <button className="button secondary" disabled={busy} onClick={() => {
          focusUnbind.current = true;
          setConfirmUnlink(false);
          setFailure(null);
        }}>Назад</button>
      </div>
    </> : <>
      {connection.state === "unconfigured" && <p>Укажите параметры личного бота в локальной конфигурации сервиса.</p>}
      {connection.state === "unlinked" && <>
        <p>Откройте бота и нажмите «Запустить». Затем подтвердите действие здесь.</p>
        <div className="actions"><button className="button primary" disabled={busy}
          onClick={() => void change("start")}>Открыть личного бота</button></div>
      </>}
      {connection.state === "waiting_start" && <>
        <p>Нажмите «Запустить» в личном чате. Вернитесь сюда и проверьте состояние.</p>
        <div className="actions">
          {deepLink ? <a className="link-button primary" href={deepLink} target="_blank" rel="noreferrer">Открыть личного бота</a>
            : <button className="button primary" disabled={busy} onClick={() => void change("start")}>Получить новую ссылку</button>}
          <button className="button secondary" disabled={busy} onClick={() => void check()}>Проверить привязку</button>
          <button className="button secondary" disabled={busy} onClick={() => void change("unlink")}>Отменить</button>
        </div>
      </>}
      {connection.state === "waiting_confirmation" && <>
        <p>Подтвердите, что бот должен использовать этот личный чат.</p>
        <div className="actions">
          <button className="button primary" disabled={busy} onClick={() => void change("confirm")}>Подтвердить привязку</button>
          <button className="button secondary" disabled={busy} onClick={() => void change("unlink")}>Отменить</button>
        </div>
      </>}
      {connection.state === "linked" && <>
        <div className="actions"><button className="button secondary" ref={unbindButton} onClick={() => {
          focusHeading.current = true;
          setConfirmUnlink(true);
        }}>Отвязать</button></div>
      </>}
    </>}
    {failure && <Notice action={<button className="button secondary" disabled={busy} onClick={refresh}>Обновить состояние</button>}>{failure}</Notice>}
  </section>;
}

export function PersonalBot() {
  const read = useLoad<Connection>(path);
  return <>
    <Page title="Telegram" />
    {read.state === "loading" && <Notice>Проверяем состояние привязки…</Notice>}
    {read.state === "error" && <RequestFailure subject="Состояние привязки недоступно" error={read.error} retry={read.retry} />}
    {read.state === "ready" && <Pairing initial={read.data} refresh={read.retry} />}
  </>;
}
