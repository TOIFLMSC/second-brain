import { useEffect, useLayoutEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import { ApiError, dateLabel, withQuery } from "./api";
import { Link, locationFor, useNavigation } from "./navigation";
import { Notice, RequestFailure, useMutation } from "./state";
import { rememberedBatchAnalysis, TelegramBatchAnalysis } from "./TelegramBatchAnalysis";
import { batchCaption, batchClock, BatchBack, BatchComposition, BatchPanel, BatchTimeline, firstLine } from "./TelegramBatchPanel";
import type { BatchRoute } from "./TelegramBatchPanel";
import { BatchReceiptPanel } from "./TelegramBatchReceipt";
import { batchAnalysisLabel, batchListPath, batchSourcePath, messageCount } from "./telegramBatchApi";
import type { BatchCommand, BatchDraft, BatchPreview, BatchReceipt, BatchRedirect, BatchSummary, BatchView } from "./telegramBatchApi";
import { batchOperationKey, sendBatchCommand, useBatchLoad } from "./telegramBatchState";

function versionOf(value: string | null) {
  const parsed = Number(value);
  return Number.isInteger(parsed) && parsed > 0 && parsed <= 2 ** 31 - 1 ? parsed : undefined;
}

function MergeOptions({ batch, submit, cancel, current, home }: {
  batch: BatchView; submit: (other: BatchSummary) => void; cancel: string; current: string | null; home: string;
}) {
  const list = useBatchLoad<BatchSummary[]>(withQuery(batchListPath, { project_id: batch.project_id }));
  const candidates = list.state === "ready" ? list.data.filter((item) => item.source_id === batch.source_id &&
    item.topic_id === batch.topic_id && item.batch_id !== batch.batch_id) : [];
  const [selected, select] = useState(current ?? "");
  const target = candidates.find((item) => item.batch_id === selected);
  const confirm = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (target) submit(target);
  };
  return <BatchPanel heading="Объединить пачки" caption={batchCaption(batch)} home={home} ready={list.state !== "loading"}>
    {list.state === "loading" && <Notice>Загружаем соседние пачки…</Notice>}
    {list.state === "error" && <RequestFailure subject="Соседние пачки не загрузились" error={list.error} retry={list.retry} />}
    {list.state === "ready" && candidates.length === 0 && <p>Других пачек в этой теме пока нет.</p>}
    <form onSubmit={confirm}>
      {candidates.length > 0 && <fieldset className="batch-options"><legend>Выберите пачку из этой темы</legend>
        {candidates.map((item) => <label key={item.batch_id}>
          <input type="radio" name="other" value={item.batch_id} id={`merge-${item.batch_id}`} checked={selected === item.batch_id}
            onChange={() => select(item.batch_id)} />
          <span>{item.title}<span className="meta">{messageCount(item.message_count)} · {dateLabel(item.occurred_at)}</span></span>
        </label>)}
      </fieldset>}
      <div className="actions batch-actions">
        {!!candidates.length && <button className="button primary" id="batch-preview-action" disabled={!target}>Посмотреть состав</button>}
        <BatchBack href={cancel} from="telegram-batch">Отмена</BatchBack>
      </div>
    </form>
  </BatchPanel>;
}

function SplitOptions({ batch, submit, cancel, current }: {
  batch: BatchView; submit: (before: number) => void; cancel: string; current?: number;
}) {
  const [selected, select] = useState(current ?? (batch.split_before.length === 1 ? batch.split_before[0] : null));
  const eligible = batch.messages.filter((message) => batch.split_before.includes(message.message_id));
  const valid = selected !== null && batch.split_before.includes(selected);
  return <form onSubmit={(event) => {
    event.preventDefault();
    if (valid) submit(selected);
  }}>
    <fieldset className="batch-options"><legend>С какого сообщения начать новую пачку?</legend>
      {eligible.map((message) => <label key={message.message_id}>
        <input type="radio" name="before" value={message.message_id} checked={selected === message.message_id}
          id={`split-${message.message_id}`} onChange={() => select(message.message_id)} />
        <span>{firstLine(message)}<span className="meta">{batchClock.format(new Date(message.occurred_at))}</span></span>
      </label>)}
    </fieldset>
    <div className="actions batch-actions">
      <button className="button primary" id="batch-preview-action" disabled={!valid}>Посмотреть состав</button>
      <BatchBack href={cancel} from="telegram-batch">Отмена</BatchBack>
    </div>
  </form>;
}

function BatchDetail({ path, query, route, home }: { path: string; query: URLSearchParams; route: BatchRoute; home: string }) {
  const { go, restoring } = useNavigation();
  const step = query.get("step");
  const version = query.get("version");
  const result = useBatchLoad<BatchView | BatchRedirect>(withQuery(path, { version }));
  const focusAction = useRef(query.get("focus") === "analysis");
  useLayoutEffect(() => {
    if (!focusAction.current || result.state !== "ready") return;
    focusAction.current = false;
    if (!restoring) document.getElementById("batch-analysis-action")?.focus();
  }, [result.state, restoring]);
  if (result.state === "loading") return <BatchPanel heading="Пачка Telegram" home={home} ready={false}><Notice>Загружаем состав…</Notice></BatchPanel>;
  if (result.state === "error") return <BatchPanel heading="Пачка Telegram" home={home}>
    <RequestFailure subject="Состав не загрузился" error={result.error} retry={result.retry} />
    <div className="actions batch-actions"><BatchBack href={home} from="inbox">К списку находок</BatchBack></div>
  </BatchPanel>;
  const batch = result.data;
  if ("merged_into" in batch) return <BatchPanel heading="Пачка объединена" home={home}>
    <div className="actions batch-actions"><Link className="link-button primary" href={route({ id: batch.merged_into })}>Открыть объединённую пачку</Link>
      <Link className="source-link" href={route({ step: "history" })}>История состава</Link></div>
  </BatchPanel>;
  if (step === "split" || step === "merge") {
    const cancel = route();
    const heading = step === "split" ? "Разделить пачку" : "Объединить пачки";
    if (!batch.current) return <BatchPanel heading={heading} caption={batchCaption(batch)} home={home}>
      <Notice action={<Link className="source-link" href={route()}>Открыть текущий состав</Link>}>Есть более новая редакция пачки.</Notice>
    </BatchPanel>;
    if (step === "merge") return <MergeOptions batch={batch} cancel={cancel} current={query.get("other")} home={home} submit={(other) => {
        const values = { version: batch.version, other: other.batch_id, otherVersion: other.version };
        go(route({ step: "merge", ...values }), true);
        go(route({ step: "merge-preview", ...values }));
    }} />;
    return <BatchPanel heading={heading} caption={batchCaption(batch)} home={home}>
      {batch.split_before.length ? <SplitOptions batch={batch} cancel={cancel} current={versionOf(query.get("before"))} submit={(before) => {
        const values = { version: batch.version, before };
        go(route({ step: "split", ...values }), true);
        go(route({ step: "split-preview", ...values }));
      }} /> : <Notice action={<BatchBack href={cancel} from="telegram-batch">К составу</BatchBack>}>
        В этой пачке нет границы между независимыми сообщениями.
      </Notice>}
    </BatchPanel>;
  }
  const analysisState = batch.analysis_state === "not_started" ? rememberedBatchAnalysis(path, batch.version) : batch.analysis_state;
  const readyAnalysis = analysisState === "ready";
  const newAnalysis = analysisState === "not_started" || analysisState === "unconfigured";
  return <BatchPanel heading={batch.title} caption={batchCaption(batch)} home={home}>
    <p className="meta">{batch.current ? <><span>Редакция {batch.version}</span> · {batchAnalysisLabel[analysisState]}</>
      : `Редакция ${batch.version} · Предыдущий состав`}</p>
    <div className="actions batch-actions">
      {(batch.current || readyAnalysis) && <Link className={newAnalysis ? "link-button primary" : "source-link"} id="batch-analysis-action"
        href={route({ step: readyAnalysis ? "analysis" : newAnalysis ? "analysis-confirm" : "analysis-status", version: batch.version })}>
        {readyAnalysis ? "Открыть разбор" : newAnalysis ? "Разобрать пачку" : "Состояние разбора"}</Link>}
      {batch.current && batch.split_before.length > 0 && <Link className="source-link" id="batch-split-action"
        href={route({ step: "split", version: batch.version })}>Разделить пачку</Link>}
      {batch.current && <Link className="source-link" id="batch-merge-action" href={route({ step: "merge", version: batch.version })}>Объединить с другой</Link>}
      {!batch.current && <Link className="source-link" href={route()}>Открыть текущий состав</Link>}
      {batch.version > 1 || !batch.current ? <Link className="source-link" href={route({ step: "history" })}>История состава</Link> : null}
    </div>
    <BatchComposition batch={batch} />
  </BatchPanel>;
}

function BatchHistory({ path, route, home }: { path: string; route: BatchRoute; home: string }) {
  const result = useBatchLoad<BatchSummary[]>(`${path}/history`);
  return <BatchPanel heading="История состава" home={home} ready={result.state !== "loading"}>
    {result.state === "loading" && <Notice>Загружаем редакции…</Notice>}
    {result.state === "error" && <RequestFailure subject="История не загрузилась" error={result.error} retry={result.retry} />}
    {result.state === "ready" && (result.data.length === 0 ? <p>Доступных редакций пока нет.</p> :
      <ol className="items batch-history">{result.data.map((batch) => <li key={`${batch.batch_id}-${batch.version}`}>
        <Link className="source-link" id={`batch-history-${batch.batch_id}-${batch.version}`}
          href={route({ id: batch.batch_id, version: batch.version })}>{batch.title} · редакция {batch.version}</Link>
        <p className="meta">{messageCount(batch.message_count)} · {dateLabel(batch.occurred_at)}</p>
        {batch.analysis_state === "ready" && <Link className="source-link" id={`batch-analysis-history-${batch.batch_id}-${batch.version}`}
          href={route({ id: batch.batch_id, version: batch.version, step: "analysis" })}>Разбор редакции {batch.version}</Link>}
      </li>)}</ol>)}
    <div className="actions batch-actions"><BatchBack href={route()} from="telegram-batch">К составу</BatchBack></div>
  </BatchPanel>;
}

function PreviewPanel({ source, draft, route, home }: { source: string; draft: BatchDraft; route: BatchRoute; home: string }) {
  const { go } = useNavigation();
  const mutate = useMutation();
  const saving = useRef(false);
  const base = batchSourcePath(source);
  const result = useBatchLoad<BatchPreview>(`${base}/preview`, JSON.stringify(draft));
  const split = draft.action === "split";
  const heading = split ? "Проверить разделение" : "Проверить объединение";
  const back = route(split ? { step: "split", version: draft.batch.version, before: draft.before_message_id }
    : { step: "merge", version: draft.batch.version, other: draft.other.batch_id, otherVersion: draft.other.version });
  if (result.state === "error" && result.error instanceof ApiError && result.error.status === 409) {
    return <BatchPanel heading="Состав изменился" home={home}>
      <Notice action={<Link className="source-link" href={route()}>Открыть актуальный состав</Link>}>
        Сверьте сообщения и повторите выбор.
      </Notice>
    </BatchPanel>;
  }
  const preview = result.state === "ready" ? result.data : null;
  const summary = preview && { ...preview.first, message_count: preview.first.message_count +
    ("message_count" in preview.second ? preview.second.message_count : 0) };
  function save() {
    if (!preview || saving.current) return;
    saving.current = true;
    const command: BatchCommand = { id: crypto.randomUUID(), draft, fingerprint: preview.fingerprint };
    const key = batchOperationKey(source, draft.batch.batch_id, command.id);
    void sendBatchCommand(key, command, () => mutate<BatchReceipt>(`${base}/operations`, command));
    go(route({ step: "receipt", receipt: command.id }));
  }
  return <BatchPanel heading={heading} caption={summary ? batchCaption(summary) : undefined} home={home} ready={result.state !== "loading"}>
    {result.state === "loading" && <Notice>Проверяем состав…</Notice>}
    {result.state === "error" && <RequestFailure subject="Предпросмотр недоступен" error={result.error} retry={result.retry} />}
    {preview && <div className={`batch-comparison${split ? " two" : ""}`}>
      <section><h3>{split ? "Останется в пачке" : "Общая пачка"} · {messageCount(preview.first.message_count)}</h3>
        <BatchTimeline rows={preview.first.messages} context={preview.first.messages} prefix="before" />
      </section>
      {"messages" in preview.second && <section><h3>Новая пачка · {messageCount(preview.second.message_count)}</h3>
        <BatchTimeline rows={preview.second.messages} context={preview.second.messages} prefix="after" />
      </section>}
    </div>}
    <div className="actions batch-actions">
      {preview && <button className="button primary" onClick={save}>{split ? "Разделить пачку" : "Объединить пачки"}</button>}
      <BatchBack href={back} from="telegram-batch">Назад к выбору</BatchBack>
    </div>
  </BatchPanel>;
}

export function TelegramBatch({ query }: { query: URLSearchParams }) {
  const { back } = useNavigation();
  const source = query.get("source") ?? "", id = query.get("id") ?? "", project = query.get("project");
  const step = query.get("step"), receipt = query.get("receipt");
  const home = locationFor("inbox", { project });
  const route: BatchRoute = (values) => locationFor("telegram-batch", { source, id, project, ...values });
  const path = `${batchSourcePath(source)}/${encodeURIComponent(id)}`;
  const previewing = step === "split-preview" || step === "merge-preview";
  const cancel = step === "handoff" ? route({ step: "analysis", version: query.get("version"), focus: "handoff" })
    : previewing ? route({ step: step === "split-preview" ? "split" : "merge", version: query.get("version"),
      before: query.get("before"), other: query.get("other"), otherVersion: query.get("otherVersion") }) : route();
  useEffect(() => {
    const key = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented || document.querySelector("dialog[open]")) return;
      event.preventDefault();
      if (step) back(cancel, "telegram-batch");
      else back(home, "inbox");
    };
    window.addEventListener("keydown", key);
    return () => window.removeEventListener("keydown", key);
  }, [back, cancel, home, step]);
  if (!source || !id) return <BatchPanel heading="Пачка недоступна" home={home}><Link href={home}>К списку находок</Link></BatchPanel>;
  if (step && ["analysis", "analysis-confirm", "analysis-status", "analysis-quote", "handoff"].includes(step)) {
    const version = versionOf(query.get("version"));
    if (version) return <TelegramBatchAnalysis key={`${path}:${version}`} path={path} version={version} step={step} query={query} route={route} home={home} />;
    return <BatchPanel heading="Разбор недоступен" home={home}><Link href={route()}>Открыть актуальный состав</Link></BatchPanel>;
  }
  if (step === "history") return <BatchHistory path={path} route={route} home={home} />;
  if (step === "receipt" && receipt) return <BatchReceiptPanel source={source} batch={id} id={receipt} route={route} home={home} />;
  if (previewing) {
    const version = versionOf(query.get("version")), before = versionOf(query.get("before"));
    const other = query.get("other"), otherVersion = versionOf(query.get("otherVersion"));
    const address = version ? { batch_id: id, version } : null;
    let draft: BatchDraft | null = null;
    if (address && step === "split-preview" && before) draft = { action: "split", batch: address, before_message_id: before };
    if (address && step === "merge-preview" && other && otherVersion) draft = { action: "merge", batch: address, other: { batch_id: other, version: otherVersion } };
    if (draft) return <PreviewPanel source={source} draft={draft} route={route} home={home} />;
    return <BatchPanel heading="Предпросмотр недоступен" home={home}><Link href={route()}>Открыть актуальный состав</Link></BatchPanel>;
  }
  return <BatchDetail key={`${path}:${query.get("version")}`} path={path} query={query} route={route} home={home} />;
}

export function InboxBatchPreview({ batch, project }: { batch: BatchSummary; project: string | null }) {
  const route: BatchRoute = (values) => locationFor("telegram-batch", { source: batch.source_id, id: batch.batch_id, project, ...values });
  const path = `${batchSourcePath(batch.source_id)}/${encodeURIComponent(batch.batch_id)}`;
  return <BatchDetail key={path} path={path} query={new URLSearchParams()} route={route} home={locationFor("inbox", { project })} />;
}
