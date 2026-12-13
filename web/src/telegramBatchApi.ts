export interface BatchAddress {
  batch_id: string;
  version: number;
}

export type BatchAnalysisState = "unconfigured" | "not_started" | "running" | "unknown" | "retryable"
  | "discarded" | "stale" | "empty" | "ready";

export interface BatchSummary extends BatchAddress {
  source_id: string;
  source_name: string;
  topic_id: number;
  project_id: string;
  project_name: string;
  analysis_state: BatchAnalysisState;
  title: string;
  occurred_at: string;
  message_count: number;
}

export interface BatchMessage {
  message_id: number;
  revision_id: string;
  series_id: number;
  occurred_at: string;
  intent: "publication" | "selection" | "comment";
  reply_to_message_id: number | null;
  grouped_id: string | null;
  origin: string;
  text: string;
}

export interface BatchView extends BatchSummary {
  messages: BatchMessage[];
  split_before: number[];
  current: boolean;
}

export interface BatchRedirect extends BatchAddress {
  merged_into: string;
}

export type BatchDraft = { action: "split"; batch: BatchAddress; before_message_id: number }
  | { action: "merge"; batch: BatchAddress; other: BatchAddress };

export interface BatchPreview {
  first: BatchView;
  second: BatchView | BatchRedirect;
  fingerprint: string;
}

export interface BatchCommand {
  id: string;
  draft: BatchDraft;
  fingerprint: string;
}

export interface BatchReceipt {
  id: string;
  action: BatchDraft["action"];
  first: BatchAddress;
  second: BatchAddress;
  created_at: string;
}

export interface BatchQuote {
  message_id: number;
  revision_id: string;
  origin: string;
  start: number;
  end: number;
  quote: string;
}

export interface BatchAnalysisResult extends BatchAddress {
  id: string;
  source_id: string;
  current: boolean;
  project_id: string;
  project_revision: number;
  created_at: string;
  finding: {
    title: string;
    benefit: string;
    counterargument: string;
    check: string;
    uncertainty: string;
    missing_evidence: string | null;
    evidence: BatchQuote[];
  };
}

export interface BatchAnalysisStatus {
  state: BatchAnalysisState;
  result: BatchAnalysisResult | null;
}

export const batchAnalysisLabel: Record<BatchAnalysisState, string> = {
  unconfigured: "Разбор ещё не подключён", not_started: "Нужен разбор", running: "Идёт разбор",
  unknown: "Отправка не подтверждена", retryable: "Доступен повтор", discarded: "Разбор недоступен",
  stale: "Есть новый состав", empty: "Разбор без предложений", ready: "Разбор готов",
};

const count = new Intl.PluralRules("ru");
const messageNoun: Record<string, string> = { one: "сообщение", few: "сообщения", many: "сообщений" };

export function messageCount(total: number) {
  return `${total} ${messageNoun[count.select(total)] ?? "сообщения"}`;
}

export const batchListPath = "/telegram-batches";
export const batchSourcePath = (source: string) => `${batchListPath}/${encodeURIComponent(source)}`;
