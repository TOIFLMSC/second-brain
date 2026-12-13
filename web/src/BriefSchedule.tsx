import { useLayoutEffect, useRef, useState } from "react";
import type { FormEvent, MouseEvent } from "react";
import { ApiError, withQuery } from "./api";
import { Link, locationFor, useNavigation } from "./navigation";
import { Notice, Page, RequestFailure, useLoad, useMutation } from "./state";

const path = "/brief/schedule";
const actions = path + "/actions";

type RunState = "missed" | "quiet" | "gap" | "unavailable" | "unknown" | "sent";
type ScheduleView = {
  state: "off" | "active" | "paused";
  version: number;
  local_time: string;
  timezone: string;
  confirmed_link_id: string | null;
  next_due_at: string | null;
  preview_due_at: string | null;
  pause_reason: "link_changed" | null;
  history_available: boolean;
  last_run: { day: string; due_at: string; state: RunState; coverage_complete: boolean | null } | null;
};
type Change = {
  id: string;
  expected_version: number;
  action: "enable" | "set_time" | "pause" | "resume";
  local_time?: string;
  expected_link_id?: string;
  expected_due_at?: string;
};
type Step = "saved" | "edit" | "preview" | "confirm" | "saving" | "unknown" | "checking" | "retry" | "conflict" | "refresh";

const stateLabel = {
  off: "Рассылка выключена", active: "Рассылка включена", paused: "Рассылка на паузе",
};
const resultLabel = {
  missed: "Проверка пропущена при простое",
  quiet: "Новых сигналов нет. Чтение за день подтверждено",
  gap: "Карточек нет. Покрытие дня не подтверждено полностью",
  unavailable: "Сводка недоступна к отправке",
  unknown: "Telegram не подтвердил доставку. Повторная отправка остановлена",
  sent: "Доставлено",
};

function moment(value: string, zone: string) {
  return new Intl.DateTimeFormat("ru", {
    timeZone: zone, day: "numeric", month: "long", hour: "2-digit", minute: "2-digit",
  }).format(new Date(value));
}

function reportDate(day: string) {
  return new Intl.DateTimeFormat("ru", {
    timeZone: "UTC", day: "numeric", month: "long",
  }).format(new Date(day + "T00:00:00Z"));
}

function Facts({ schedule, time, due }: { schedule: ScheduleView; time: string; due: string | null }) {
  const zone = schedule.timezone === "Europe/Moscow" ? "Москва" : schedule.timezone;
  return <dl className="schedule-facts">
    <dt>Время</dt><dd>{time} · {zone}</dd>
    {schedule.confirmed_link_id && <><dt>Получатель</dt><dd>Привязанный личный чат Telegram</dd></>}
    {due && <><dt>Следующая проверка</dt><dd>
      <time dateTime={due}>{moment(due, schedule.timezone)}</time> · {zone}
    </dd></>}
  </dl>;
}

export function BriefSchedule({ query }: { query: URLSearchParams }) {
  const { back } = useNavigation();
  const day = query.get("day");
  const project = query.get("project");
  const today = locationFor("today", { day, project });
  const pairing = locationFor("telegram", { from: "schedule", day, project });
  const read = useLoad<ScheduleView>(path);

  const returnToBrief = (event: MouseEvent<HTMLAnchorElement>) => {
    if (event.button || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    event.preventDefault();
    back(today, "today");
  };

  return <section className="schedule-screen" aria-labelledby="page-title">
    <Link className="source-link schedule-return" href={today} onClick={returnToBrief}>К обзору</Link>
    <Page title="Ежедневный обзор" />
    {read.state === "loading" && <Notice>Загружаем расписание…</Notice>}
    {read.state === "error" && <RequestFailure subject="Расписание недоступно" error={read.error} retry={read.retry} />}
    {read.state === "ready" && <SchedulePanel initial={read.data} pairing={pairing} />}
  </section>;
}

function SchedulePanel({ initial, pairing }: { initial: ScheduleView; pairing: string }) {
  const mutate = useMutation();
  const [schedule, setSchedule] = useState(initial);
  const [step, setStep] = useState<Step>("saved");
  const [time, setTime] = useState(initial.local_time);
  const [change, setChange] = useState<Change | null>(null);
  const [due, setDue] = useState<string | null>(null);
  const [message, setMessage] = useState("");
  const heading = useRef<HTMLHeadingElement>(null);
  const edit = useRef<HTMLButtonElement>(null);
  const input = useRef<HTMLInputElement>(null);
  const focus = useRef<"heading" | "input" | "edit" | null>(null);

  function show(next: Step, message = "", target: typeof focus.current = "heading") {
    setMessage(message);
    focus.current = target;
    setStep(next);
  }

  useLayoutEffect(() => {
    const target = focus.current;
    focus.current = null;
    if (target === "input") input.current?.focus();
    else if (target === "edit" && edit.current) edit.current.focus();
    else if (target) heading.current?.focus();
  }, [step, message]);

  const preview = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (step !== "edit") return;
    show("preview", "Уточняем следующую проверку.");
    try {
      const current = await mutate<ScheduleView>(withQuery(path, { preview_time: time }), undefined, "GET");
      if (current.version !== schedule.version || current.confirmed_link_id !== schedule.confirmed_link_id) {
        setSchedule(current);
        show("conflict", "Расписание или личная привязка изменились. Проверьте текущие настройки.");
        return;
      }
      const action = current.state === "off" ? "enable" : current.state === "paused" ? "resume" : "set_time";
      setChange({
        id: crypto.randomUUID(), action, expected_version: current.version, local_time: time,
        expected_due_at: current.preview_due_at ?? undefined,
        ...(action === "set_time" ? {} : { expected_link_id: current.confirmed_link_id ?? undefined }),
      });
      setDue(current.preview_due_at);
      show("confirm");
    } catch {
      show("edit", "Предпросмотр недоступен. Проверьте соединение и повторите.", "input");
    }
  };

  const currentSettings = async (announcement: string) => {
    const current = await mutate<ScheduleView>(path, undefined, "GET");
    setSchedule(current);
    setChange(null);
    show("saved", announcement);
  };

  const save = async (command: Change) => {
    setChange(command);
    show("saving", "Сохраняем расписание.");
    try {
      await mutate(actions, command);
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) {
        show("conflict", "Расписание или личная привязка изменились. Проверьте текущее состояние.");
        return;
      }
      if (error instanceof ApiError && error.status === 422 && command.local_time) {
        show("edit", "Время не принято. Проверьте его и повторите.", "input");
        return;
      }
      show("unknown", "Сохранение не подтверждено.");
      return;
    }
    try {
      await currentSettings("Расписание сохранено.");
    } catch {
      show("refresh", "Текущее состояние пока недоступно.");
    }
  };

  const verify = async () => {
    show("checking", "Проверяем состояние.");
    try {
      if (step === "conflict") {
        const current = await mutate<ScheduleView>(path, undefined, "GET");
        setSchedule(current);
        setChange(null);
        if (change?.action !== "pause" && current.confirmed_link_id) show("edit", "Проверьте время и получателя.", "input");
        else show("saved", "Расписание обновлено.");
        return;
      }
      if (step === "refresh" || !change) {
        await currentSettings("Расписание обновлено.");
        return;
      }
      try {
        await mutate(actions + "/" + change.id, undefined, "GET");
      } catch (error) {
        if (!(error instanceof ApiError && error.status === 404)) throw error;
        show("retry", "Квитанция пока не найдена. Повтор использует то же подтверждение.");
        return;
      }
      await currentSettings("Расписание подтверждено.");
    } catch {
      show(step === "conflict" || step === "refresh" ? step : "unknown", "Проверка пока недоступна.");
    }
  };

  const title = {
    saved: schedule.pause_reason ? "Нужно подтвердить новый чат" : stateLabel[schedule.state],
    edit: "Время ежедневной проверки", preview: "Уточняем время проверки",
    confirm: "Проверьте расписание", saving: "Сохраняем расписание",
    unknown: "Сохранение не подтверждено", checking: "Проверяем расписание",
    retry: "Квитанция не найдена", conflict: "Проверьте текущее расписание", refresh: "Расписание сохранено",
  }[step];
  const last = schedule.last_run;

  return <section className="stack schedule-panel" data-page-ready aria-labelledby="schedule-state"
    onKeyDown={(event) => {
      if (event.key !== "Escape") return;
      if (step === "confirm") {
        event.preventDefault();
        show("edit", "", "input");
      } else if (step === "edit" || step === "retry") {
        event.preventDefault();
        show("saved", "", "edit");
      }
    }}>
    <p className="sr-only" role="status">{message}</p>
    <h2 id="schedule-state" ref={heading} tabIndex={-1}>{title}</h2>
    {step === "saved" && <>
      <Facts schedule={schedule} time={schedule.local_time} due={schedule.next_due_at} />
      {schedule.pause_reason && <p>Подтвердите личную привязку и отдельно возобновите рассылку.</p>}
      {!schedule.history_available && <p>История запусков сейчас недоступна.</p>}
      {last && <p><strong>Последняя попытка · {reportDate(last.day)}</strong><br />
        {last.state === "sent" && !last.coverage_complete ? "Доставлено с отметкой о пробеле" : resultLabel[last.state]}.</p>}
      <div className="actions">
        {schedule.confirmed_link_id ? <button className="button primary" ref={edit} onClick={() => {
          setTime(schedule.local_time);
          show("edit", "", "input");
        }}>{schedule.state === "active" ? "Изменить время" : schedule.state === "paused" ? "Возобновить" : "Настроить"}</button>
          : <Link className="link-button primary" href={pairing}>К привязке Telegram</Link>}
        {schedule.state === "active" && <button className="button secondary" onClick={() => void save({
          id: crypto.randomUUID(), action: "pause", expected_version: schedule.version,
        })}>Поставить на паузу</button>}
      </div>
    </>}
    {step === "edit" && <form className="form" onSubmit={(event) => void preview(event)}>
      <div className="field"><label htmlFor="digest-time">Время в Москве</label>
        <input id="digest-time" type="time" required value={time} ref={input}
          onChange={(event) => setTime(event.currentTarget.value)} />
      </div>
      <p className="meta">Все активные проекты за предыдущий календарный день.</p>
      {message && <p className="notice">{message}</p>}
      <div className="actions">
        <button className="button primary" type="submit">Проверить настройку</button>
        <button className="button secondary" type="button" onClick={() => show("saved", "", "edit")}>Отмена</button>
      </div>
    </form>}
    {step === "confirm" && change && <>
      <Facts schedule={schedule} time={time} due={due} />
      <p>Все активные проекты за предыдущий календарный день. Если карточек нет, сообщение не приходит.</p>
      <div className="actions">
        <button className="button primary" onClick={() => void save(change)}>
          {change.action === "enable" ? "Включить рассылку" : change.action === "resume" ? "Возобновить рассылку" : "Сохранить время"}
        </button>
        <button className="button secondary" onClick={() => show("edit", "", "input")}>Изменить время</button>
        <button className="button secondary" onClick={() => show("saved", "", "edit")}>Отмена</button>
      </div>
    </>}
    {(step === "saving" || step === "checking" || step === "preview") && <p>{message}</p>}
    {(step === "unknown" || step === "retry" || step === "conflict" || step === "refresh") && <>
      <p className="notice">{message}</p>
      <p>Последнее подтверждённое состояние · {stateLabel[schedule.state].toLowerCase()}.</p>
      <div className="actions">
        {step === "retry" && change && <button className="button primary" onClick={() => void save(change)}>Повторить сохранение</button>}
        <button className={"button " + (step === "retry" ? "secondary" : "primary")} onClick={() => void verify()}>
          Проверить состояние
        </button>
        {step === "retry" && <button className="button secondary" onClick={() => show("saved", "", "edit")}>Отмена</button>}
      </div>
    </>}
  </section>;
}
