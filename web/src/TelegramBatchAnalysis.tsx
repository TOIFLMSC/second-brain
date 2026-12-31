import { useEffect, useLayoutEffect, useRef, useState } from "react";
import type { ReactNode } from "react";
import { ApiError, withQuery } from "./api";
import { Link, useNavigation } from "./navigation";
import { Notice, RequestFailure, useMutation } from "./state";
import { TelegramBatchHandoff } from "./TelegramBatchHandoff";
import { BatchBack, BatchPanel, BatchTimeline, batchCaption, firstLine } from "./TelegramBatchPanel";
import type { BatchRoute } from "./TelegramBatchPanel";
import type { BatchAnalysisResult, BatchAnalysisStatus, BatchRedirect, BatchView } from "./telegramBatchApi";
import { refreshBatchAnalysis, useBatchLoad } from "./telegramBatchState";

const analysisPollMs = 2500;
const sending = new Set<string>();

function submissionMarker(path: string, version: number) {
  return `second-brain:analysis:${path}:${version}`;
}

function submissionState(key: string) {
  if (sending.has(key)) return "sending";
  try { return sessionStorage.getItem(key); }
  catch { return null; }
}

export function rememberedBatchAnalysis(path: string, version: number) {
  const state = submissionState(submissionMarker(path, version));
  return state === "sending" ? "running" : state === "pending" ? "unknown" : state === "blocked" ? "retryable" : "not_started";
}

function mark(key: string, state: "pending" | "blocked" | null) {
  try {
    if (state) sessionStorage.setItem(key, state);
    else sessionStorage.removeItem(key);
  } catch { /* The active request still has an in-memory marker. */ }
}

function analysisMatches(batch: BatchView, analysis: BatchAnalysisResult) {
  return analysis.version === batch.version && analysis.batch_id === batch.batch_id && analysis.source_id === batch.source_id
    && analysis.project_id === batch.project_id;
}

function quoteLinks(batch: BatchView, analysis: BatchAnalysisResult, route: BatchRoute) {
  return analysis.finding.evidence.map((quote, index) => {
    const message = batch.messages.find((entry) => entry.message_id === quote.message_id && entry.revision_id === quote.revision_id);
    return message && <li key={`${quote.revision_id}-${quote.start}-${quote.end}`}>
      <blockquote>{quote.quote}</blockquote>
      <Link className="source-link" id={`batch-citation-${index + 1}`} href={route({
        step: "analysis-quote", version: analysis.version, quote: index + 1, revision: quote.revision_id,
      })}>{firstLine(message)}</Link>
    </li>;
  });
}

export function TelegramBatchAnalysis({ path, version, step, query, route, home }: {
  path: string; version: number; step: string; query: URLSearchParams; route: BatchRoute; home: string;
}) {
  const { go, restoring } = useNavigation();
  const mutate = useMutation();
  const target = `${path}/analysis`;
  const key = submissionMarker(path, version);
  const status = useBatchLoad<BatchAnalysisStatus>(withQuery(`${target}/status`, { version }), undefined, analysisPollMs);
  const composition = useBatchLoad<BatchView | BatchRedirect>(withQuery(path, { version }));
  const batch = composition.state === "ready" && !("merged_into" in composition.data) ? composition.data : null;
  const state = status.state === "ready" ? status.data.state : null;
  const saved = status.state === "ready" ? status.data.result : null;
  const analysis = saved && batch && analysisMatches(batch, saved) ? saved : null;
  const quoteIndex = Number(query.get("quote")) - 1;
  const selected = step === "analysis-quote" && Number.isSafeInteger(quoteIndex) ? analysis?.finding.evidence[quoteIndex] : null;
  const message = selected && selected.revision_id === query.get("revision")
    ? batch?.messages.find((entry) => entry.message_id === selected.message_id && entry.revision_id === selected.revision_id) : null;
  const messageId = message?.message_id;
  const handoff = step === "handoff";
  const handoffFocused = useRef(false);
  const manualCheck = useRef(false);
  const requestedStatus = useRef<BatchAnalysisStatus | null>(null);
  const [checked, setChecked] = useState(false);
  const openedQuote = useRef<number | undefined>(undefined);
  const lastState = useRef(state);

  useEffect(() => {
    if (state && !["not_started", "unconfigured"].includes(state) && lastState.current !== state) refreshBatchAnalysis();
    lastState.current = state;
  }, [state]);

  useEffect(() => {
    if ((!sending.has(key) && state && !["running", "not_started", "unconfigured"].includes(state))
      || (status.state === "error" && status.error instanceof ApiError && [401, 403, 404].includes(status.error.status))) mark(key, null);
  }, [key, state, status.state === "error" ? status.error : null, status.state === "ready" ? status.data : null]);

  useEffect(() => {
    if (status.state === "ready" && requestedStatus.current && requestedStatus.current !== status.data) {
      requestedStatus.current = null;
      setChecked(true);
    }
  }, [status.state === "ready" ? status.data : null]);

  useLayoutEffect(() => {
    if (messageId === undefined || openedQuote.current === messageId) return;
    openedQuote.current = messageId;
    const element = document.getElementById(`batch-cited-${messageId}`);
    const details = element?.querySelector("details");
    if (details) details.open = true;
    if (!restoring) element?.focus();
  }, [messageId, restoring]);

  useLayoutEffect(() => {
    if (!analysis || !manualCheck.current || document.activeElement !== document.body) return;
    manualCheck.current = false;
    document.getElementById("detail-title")?.focus();
  }, [analysis]);

  useLayoutEffect(() => {
    if (step === "analysis" && analysis && query.get("focus") === "handoff" && !restoring && !handoffFocused.current) {
      handoffFocused.current = true;
      document.getElementById("batch-handoff-open")?.focus({ preventScroll: true });
    }
  }, [analysis, query, restoring, step]);

  function start() {
    if (sending.has(key) || (state !== "retryable" && (state !== "not_started" || submissionState(key) === "pending"))) return;
    mark(key, "pending");
    sending.add(key);
    void mutate<{ state: string }>(target, { version }).catch((error: unknown) => {
      if (error instanceof ApiError && error.code === "analysis_not_started") mark(key, "blocked");
      else if (error instanceof ApiError && [401, 403, 404].includes(error.status)) mark(key, null);
    }).finally(() => {
      sending.delete(key);
      refreshBatchAnalysis();
    });
    go(route({ step: "analysis-status", version }));
  }

  const compositionHref = route({ version: batch?.current ? undefined : version, focus: "analysis" });
  const toComposition = <Link className="source-link" id="batch-analysis-return" href={compositionHref}>К составу пачки</Link>;
  const toCurrent = <Link className="source-link" href={route()}>Открыть актуальный состав</Link>;
  const actions = (other?: ReactNode) => <div className="actions batch-actions">{other}{toComposition}</div>;
  const retryState = () => {
    manualCheck.current = true;
    if (status.state === "ready") requestedStatus.current = status.data;
    refreshBatchAnalysis();
  };

  if (status.state === "error" || composition.state === "error") {
    const failure = status.state === "error" ? status : composition.state === "error" ? composition : null;
    const denied = failure?.error instanceof ApiError && [401, 403, 404].includes(failure.error.status);
    const heading = handoff ? denied ? "Задание недоступно" : "Задание не загрузилось"
      : denied || !batch ? "Пачка недоступна" : "Состояние разбора недоступно";
    return <BatchPanel heading={heading} home={home}>
      {failure && <RequestFailure subject="Состояние разбора недоступно" error={failure.error} retry={failure.retry} />}
      {denied || !batch ? <BatchBack href={home} from="inbox">К списку находок</BatchBack> : toComposition}
    </BatchPanel>;
  }
  if (status.state === "loading" || composition.state === "loading") {
    return <BatchPanel heading={handoff ? "Задание для Codex" : "Разбор пачки"} home={home} ready={false}>
      <Notice>{handoff ? "Готовим предпросмотр…" : "Проверяем состояние разбора…"}</Notice>
    </BatchPanel>;
  }
  if (!batch) return <BatchPanel heading={handoff ? "Задание недоступно" : "Пачка недоступна"} home={home}>{toCurrent}</BatchPanel>;

  const caption = batchCaption(batch);
  const versionAndProject = `Редакция ${version} · ${batch.project_name}`;
  if (handoff) {
    if (!analysis || !batch.current || !analysis.current) return <BatchPanel heading="Задание недоступно для этой редакции" home={home}>
      {toCurrent}
    </BatchPanel>;
    if (analysis.finding.missing_evidence) return <BatchPanel heading="Для задания не хватает основания" home={home}>
      <p>Откройте разбор, чтобы проверить, каких сведений не хватает.</p>
      <BatchBack href={route({ step: "analysis", version })} from="telegram-batch">К разбору</BatchBack>
    </BatchPanel>;
    return <TelegramBatchHandoff path={path} batch={batch} analysis={analysis} route={route} home={home} />;
  }
  if (step === "analysis-quote") return message && analysis ? <BatchPanel heading="Сообщение из разбора" caption={caption} home={home}>
    <p className="meta">{versionAndProject}</p>
    <BatchTimeline rows={[message]} context={[message]} prefix="cited" />
    <div className="actions batch-actions"><BatchBack href={route({ step: "analysis", version })} from="telegram-batch">К разбору</BatchBack>{toComposition}</div>
  </BatchPanel> : <BatchPanel heading="Сообщение недоступно" home={home}>{toComposition}</BatchPanel>;

  if (analysis) {
    const finding = analysis.finding;
    return <BatchPanel heading="Разбор пачки" caption={caption} home={home}>
      <p className="meta">Редакция {version}{!batch.current && " · Предыдущий разбор"} · {batch.project_name}</p>
      <section className="case-block"><h3>{finding.title}</h3>
        <dl className="batch-analysis-details">
          <dt>Что проверить</dt><dd>{finding.check}</dd>
          <dt>Возможная польза</dt><dd>{finding.benefit}</dd>
          <dt>Возражение</dt><dd>{finding.counterargument}</dd>
          <dt>Что уточнить</dt><dd>{finding.uncertainty}</dd>
          {finding.missing_evidence && <><dt>Чего не хватает</dt><dd>{finding.missing_evidence}</dd></>}
        </dl></section>
      {batch.current && analysis.current && !finding.missing_evidence && <div className="actions batch-actions">
        <Link className="link-button primary" id="batch-handoff-open" href={route({ step: "handoff", version })}>
          Подготовить задание</Link>
      </div>}
      <section className="case-block"><h3>Цитаты из этой редакции</h3>
        <ol className="batch-citations">{quoteLinks(batch, analysis, route)}</ol></section>
      <div className="actions batch-actions">{batch.current ? toComposition : toCurrent}</div>
    </BatchPanel>;
  }

  const localState = submissionState(key);
  const rejectedBeforeStart = state === "not_started" && localState === "blocked";
  const stalled = state === "unknown" || (state === "not_started" && localState === "pending");
  const waiting = state === "running" || (state === "not_started" && sending.has(key));
  const scopeText = <p className="meta">{batch.title} · {versionAndProject}</p>;
  if (waiting || stalled) return <BatchPanel heading={waiting ? "Разбор выполняется" : "Отправка пока не подтверждена"} caption={caption} home={home}>
    {scopeText}
    <p className="lede" role="status">{waiting ? "Здесь появится результат. Состояние сохранится после обновления страницы."
      : checked ? "Подтверждения пока нет. Состояние этой попытки можно проверить позже."
        : "Связь прервалась. Проверьте состояние этой попытки."}</p>
    {actions(<button className="button secondary" onClick={retryState}>Проверить состояние</button>)}
  </BatchPanel>;

  if (step === "analysis-confirm" && batch.current && (state === "not_started" || state === "retryable")) {
    return <BatchPanel heading="Разобрать пачку" caption={caption} home={home}>
      {scopeText}<p className="lede">В OpenAI отправится текст из этой редакции для сопоставления с проектом. Ссылки и распознанные ключи будут скрыты.</p>
      <div className="actions batch-actions"><button className="button primary" onClick={start}>Отправить на разбор</button>
        <BatchBack href={compositionHref} from="telegram-batch">Отмена</BatchBack></div>
    </BatchPanel>;
  }
  if (!batch.current || state === "stale") return <BatchPanel heading="Состав изменился" home={home}>
    <Notice action={toCurrent}>Откройте актуальную редакцию и сверьте сообщения.</Notice>
  </BatchPanel>;
  if (state === "unconfigured") return <BatchPanel heading="Разбор ещё не подключён" home={home}>
    <p className="lede">Для отправки текста этой темы в OpenAI нужна локальная настройка пилота.</p>{actions()}
  </BatchPanel>;
  if (state === "empty") return <BatchPanel heading="Разбор завершён без предложений" home={home}>
    <p className="lede">В редакции {version} модель не нашла предложения по проекту «{batch.project_name}».</p>{actions()}
  </BatchPanel>;
  if (state === "retryable" || rejectedBeforeStart) return <BatchPanel heading="Отправку можно повторить" home={home}>
    <p className="lede">{rejectedBeforeStart ? "Запуск остановлен до отправки. Проверьте локальный допуск и настройку пилота."
      : "Текст ещё не отправлен. Можно запустить разбор этой редакции снова."}</p>
    {actions(<Link className="link-button primary" href={route({ step: "analysis-confirm", version })}>Проверить перед повтором</Link>)}
  </BatchPanel>;
  return <BatchPanel heading={state === "not_started" ? "Разбор ещё не запущен" : "Разбор недоступен"} home={home}>{actions()}</BatchPanel>;
}
