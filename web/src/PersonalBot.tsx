import { useLayoutEffect, useRef, useState } from "react";
import { ApiError } from "./api";
import type { TelegramCard } from "./api";
import { Link, locationFor, useNavigation } from "./navigation";
import { Notice, Page, RequestFailure, useLoad, useMutation } from "./state";

const path = "/owner/telegram/connection";
type Connection = {
  state: "unconfigured" | "unlinked" | "waiting_start" | "waiting_confirmation" | "linked";
  link_id: string | null;
  expires_at: string | null;
};
type Start = Connection & { url: string };

function Pairing({ initial, refresh, changed }: { initial: Connection; refresh: () => void; changed: () => void }) {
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
      changed();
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
      {connection.state === "unconfigured" && <>
        <p>Личный бот доставляет обзоры. Укажите параметры личного бота в локальной конфигурации сервиса.</p>
        <p>Каналы и чаты читаются через отдельную сессию Telegram.</p>
        <Link className="link-button secondary" href={locationFor("sources")}>К источникам</Link>
      </>}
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

export function PersonalBot({ query }: { query: URLSearchParams }) {
  const read = useLoad<Connection>(path);
  const { back } = useNavigation();
  const schedule = locationFor("schedule", { day: query.get("day"), project: query.get("project") });
  const [deliveryRevision, setDeliveryRevision] = useState(0);
  return <>
    <Page title="Telegram" action={query.get("from") === "schedule" && <Link className="source-link" href={schedule}
      onClick={(event) => {
        if (event.button || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
        event.preventDefault();
        back(schedule, "schedule");
      }}>К расписанию</Link>} />
    {read.state === "loading" && <Notice>Проверяем состояние привязки…</Notice>}
    {read.state === "error" && <RequestFailure subject="Состояние привязки недоступно" error={read.error} retry={read.retry} />}
    {read.state === "ready" && <div className="telegram-panels">
      <Pairing initial={read.data} refresh={read.retry} changed={() => setDeliveryRevision((value) => value + 1)} />
      {read.data.state !== "unconfigured" && <DeliveryStatus key={deliveryRevision} />}
    </div>}
  </>;
}

type Delivery = {
  state: "queued" | "sent" | "unknown" | "unavailable";
  attempted_at: string | null;
  card: TelegramCard | null;
};
type Status = {
  delivery: Delivery | null;
  last_poll: string | null;
  gap_after: string | null;
  gap_until: string | null;
  source_checked_at: string | null;
  source_status_available: boolean;
};
const deliveryLabel: Record<Delivery["state"], string> = {
  queued: "Ожидает отправки", sent: "Последняя доставка", unknown: "Доставка неизвестна", unavailable: "Доставка остановлена",
};
const utcMoment = new Intl.DateTimeFormat("ru", {
  timeZone: "UTC", day: "numeric", month: "long", hour: "2-digit", minute: "2-digit",
});

function DeliveryStatus() {
  const read = useLoad<Status>("/owner/telegram/delivery-status");
  const status = read.state === "ready" ? read.data : null;
  const delivery = status?.delivery;
  const card = delivery?.card;
  const duration = status?.gap_after ? Math.floor(((status.gap_until ? Date.parse(status.gap_until) : Date.now())
    - Date.parse(status.gap_after)) / 3_600_000) : null;
  const hours = duration === null ? null : new Intl.NumberFormat("ru", {
    style: "unit", unit: "hour", unitDisplay: "long",
  }).format(duration);
  return <section className="telegram-connection" aria-labelledby="delivery-heading">
    <h2 id="delivery-heading">Доставка и чтение</h2>
    {read.state === "loading" && <Notice>Загружаем состояние доставки…</Notice>}
    {read.state === "error" && <RequestFailure subject="Состояние доставки недоступно" error={read.error} retry={read.retry} />}
    {status && <>
      <dl className="telegram-delivery-facts">
        <dt>Карточка в личном чате</dt>
        <dd>{delivery ? deliveryLabel[delivery.state] : "Карточек пока нет"}
          {delivery?.attempted_at && <> · <time dateTime={delivery.attempted_at}>{utcMoment.format(new Date(delivery.attempted_at))} UTC</time></>}</dd>
        <dt>Чтение источников</dt>
        <dd>{!status.source_status_available ? "Состояние чтения недоступно" : status.source_checked_at
          ? <>Последняя проверка · <time dateTime={status.source_checked_at}>{utcMoment.format(new Date(status.source_checked_at))} UTC</time></>
          : "Подтверждённых проверок пока нет"}</dd>
      </dl>
      {hours && <Notice>{status.gap_until ? `Опрос бота прерывался на ${hours}.` : `Бот не получал обновления ${hours}.`}
        {" Часть входящих действий могла не сохраниться."}</Notice>}
      {card && <Link className="source-link" href={locationFor("idea", { id: card.idea_id, version: card.version, from: "telegram" })}>
        Открыть редакцию в Web</Link>}
    </>}
  </section>;
}
