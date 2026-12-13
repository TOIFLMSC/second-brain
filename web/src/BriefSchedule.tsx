import { useEffect, useLayoutEffect, useRef, useState } from "react";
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
  next_report_day: string | null;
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
type ImportanceWindow = { due_at: string; version: number; state: "pending" | RunState; important: boolean | null };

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

function windowKey(schedule: ScheduleView) {
  return `${schedule.version}/${schedule.next_report_day}/${schedule.next_due_at}`;
}

function UpcomingImportance({ day, due, schedule, focusOnLoad, onSchedule }: {
  day: string; due: string; schedule: ScheduleView; focusOnLoad: boolean;
  onSchedule: (current: ScheduleView, takeFocus: boolean) => void;
}) {
  const endpoint = `/brief/comparisons/${encodeURIComponent(day)}/window`;
  const read = useLoad<ImportanceWindow | null>(endpoint);
  const mutate = useMutation();
  const [checked, setChecked] = useState<ImportanceWindow | null>();
  const [issue, setIssue] = useState<"unconfirmed" | "stale" | "load" | null>(null);
  const [operation, setOperation] = useState<"save" | "check" | null>(null);
  const [elapsed, setElapsed] = useState(false);
  const choices = useRef<HTMLDivElement>(null);
  const firstChoice = useRef<HTMLButtonElement>(null);
  const recovery = useRef<HTMLButtonElement>(null);
  const target = useRef<"initial" | "choice" | "recovery" | null>(focusOnLoad ? "initial" : null);
  const mounted = useRef(false);
  const deadline = Date.parse(due);
  const window = checked !== undefined ? checked : read.state === "ready" ? read.data : null;
  const matches = (value: ImportanceWindow | null) => value !== null
    && value.version === schedule.version && Date.parse(value.due_at) === deadline;

  useLayoutEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  useEffect(() => {
    const expire = () => {
      if (Date.now() < deadline) return;
      if (choices.current?.contains(document.activeElement)) target.current = "recovery";
      setElapsed(true);
    };
    const timer = globalThis.setTimeout(expire, Math.max(0, deadline - Date.now()));
    globalThis.addEventListener("focus", expire);
    return () => { globalThis.clearTimeout(timer); globalThis.removeEventListener("focus", expire); };
  }, [deadline]);

  useLayoutEffect(() => {
    const node = target.current === "choice" ? firstChoice.current
      : target.current === "recovery" ? recovery.current
      : target.current === "initial" ? firstChoice.current ?? recovery.current : null;
    if (node) { target.current = null; node.focus(); }
  });

  const hasWindow = matches(window);
  const loadError = issue === "load" || (checked === undefined && read.state === "error");
  const stale = issue === "stale" || (!hasWindow && (checked !== undefined || read.state === "ready"));
  const expired = elapsed || Date.now() >= deadline || (hasWindow && window?.state !== "pending");
  const showChoices = !issue && !loadError && !stale && !expired && hasWindow;
  const refresh = issue !== "unconfirmed" && (stale || expired);
  const showRecovery = !showChoices && (refresh || loadError || issue === "unconfirmed");

  const mark = async (important: boolean) => {
    if (operation || !showChoices || window?.important === important || Date.now() >= deadline) return;
    setOperation("save");
    try {
      const current = await mutate<ImportanceWindow>(endpoint, { important, version: schedule.version, due_at: due });
      if (matches(current) && current.important === important) setChecked(current);
      else {
        if (choices.current?.contains(document.activeElement)) target.current = "recovery";
        setIssue("stale");
      }
    } catch (error) {
      if (choices.current?.contains(document.activeElement)) target.current = "recovery";
      setIssue(error instanceof ApiError && error.status === 409 ? "stale" : "unconfirmed");
    } finally { setOperation(null); }
  };

  const recheck = async () => {
    if (operation) return;
    setOperation("check");
    try {
      if (refresh) {
        const current = await mutate<ScheduleView>(path, undefined, "GET");
        if (!mounted.current) return;
        if (current.state !== "active" || windowKey(current) !== windowKey(schedule)) {
          onSchedule(current, recovery.current === document.activeElement);
          return;
        }
      }
      const current = await mutate<ImportanceWindow | null>(endpoint, undefined, "GET");
      if (recovery.current === document.activeElement && matches(current) && !expired) target.current = "choice";
      setChecked(current);
      setIssue(null);
    } catch { setIssue(refresh ? "stale" : issue === "unconfirmed" ? "unconfirmed" : "load"); }
    finally { setOperation(null); }
  };

  const marked = hasWindow && window ? window.important : null;
  const markLabel = marked === null ? "Не отмечена." : marked ? "Отмечена как важная." : "Отмечена как неважная.";
  const status = operation === "save" ? "Сохраняем отметку…" : operation === "check" ? "Проверяем отметку…"
    : issue === "unconfirmed" ? "Сохранение не подтверждено. Проверьте отметку."
    : stale ? "Окно рассылки изменилось. Обновите расписание."
    : expired ? (marked === null ? "" : `${markLabel} `) + "Срок отметки прошёл. Обновите расписание."
    : loadError ? "Отметка недоступна." : showChoices ? markLabel : "Загружаем отметку…";
  const zone = schedule.timezone === "Europe/Moscow" ? "Москва" : schedule.timezone;

  return <section className="upcoming-importance" aria-labelledby="upcoming-importance-title">
    <h3 id="upcoming-importance-title">Важность ближайшего обзора</h3>
    <p id="upcoming-importance-date">За {reportDate(day)} · рассылка <time dateTime={due}>{moment(due, schedule.timezone)}</time> · {zone}</p>
    <p className="meta" role="status">{status}</p>
    {showChoices && <div className="actions" ref={choices}>
      <button type="button" ref={firstChoice} className="button secondary" aria-pressed={marked === true}
        aria-disabled={operation !== null} aria-describedby="upcoming-importance-date" onClick={() => void mark(true)}>Важно</button>
      <button type="button" className="button secondary" aria-pressed={marked === false}
        aria-disabled={operation !== null} aria-describedby="upcoming-importance-date" onClick={() => void mark(false)}>Неважно</button>
    </div>}
    {showRecovery && <div className="actions"><button type="button" className="button secondary" ref={recovery}
      aria-disabled={operation !== null} onClick={() => void recheck()}>{refresh ? "Обновить расписание" : "Проверить отметку"}</button></div>}
  </section>;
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
  const [focusWindow, setFocusWindow] = useState<string | null>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const edit = useRef<HTMLButtonElement>(null);
  const connect = useRef<HTMLAnchorElement>(null);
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
    else if (target === "edit") (edit.current ?? connect.current ?? heading.current)?.focus();
    else if (target) heading.current?.focus();
  });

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
          : <Link className="link-button primary" ref={connect} href={pairing}>К привязке Telegram</Link>}
        {schedule.state === "active" && <button className="button secondary" onClick={() => void save({
          id: crypto.randomUUID(), action: "pause", expected_version: schedule.version,
        })}>Поставить на паузу</button>}
      </div>
      {schedule.state === "active" && schedule.next_due_at && schedule.next_report_day &&
        <UpcomingImportance key={windowKey(schedule)} day={schedule.next_report_day} due={schedule.next_due_at}
          schedule={schedule} focusOnLoad={focusWindow === windowKey(schedule)} onSchedule={(current, takeFocus) => {
            setSchedule(current);
            setFocusWindow(takeFocus ? windowKey(current) : null);
            if (takeFocus && current.state !== "active") show("saved", "Расписание обновлено.", "edit");
          }} />}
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
