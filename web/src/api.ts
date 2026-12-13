export type Status = "pending" | "processing" | "prepared" | "failed" | "reference_only"
  | "unchanged" | "needs_decision" | "decided" | "archived" | "insufficient";

export const statusLabel: Record<Status, string> = {
  pending: "Ожидает обработки", processing: "Идёт подготовка", prepared: "Материал подготовлен",
  failed: "Обработка не завершилась", reference_only: "Только ссылка",
  unchanged: "Материал уже известен", needs_decision: "Нужно решение",
  decided: "Решение сохранено", archived: "Проект в архиве",
  insufficient: "Недостаточно данных",
};

export interface InboxItem {
  id: string;
  kind: "idea" | "capture";
  project_id: string | null;
  proposal_version: number | null;
  status: Status;
  revision_id: string;
  title: string | null;
  origin: string | null;
  occurred_at: string;
  observed_at: string;
}

export interface InboxPage {
  items: InboxItem[];
  next_cursor: string | null;
}

export interface CaptureDetail extends InboxItem {
  note: string | null;
  photo_ocr?: { text: string; needs_review: boolean }[] | null;
  photo_project_name?: string | null;
}

export interface Idea {
  idea_id: string;
  proposal_id: string;
  version: number;
  current_version: number;
  decision_id: string | null;
  title: string;
  summary: string;
  next_step: string;
  missing_evidence: string | null;
  project_id: string;
  project_revision: number;
  project_name: string;
  project_question: string;
  project_archived: boolean;
  source_id: string;
  revision_id: string;
  published_at: string;
  evidence_occurred_at: string;
  evidence_observed_at: string;
  synthetic: boolean;
}

export interface Project {
  id: string;
  name: string;
  question: string;
  goal: string | null;
  constraints: string[];
  confirmed_revision: number | null;
  draft_dirty: boolean;
  archived_at: string | null;
}

export interface Decision {
  id: string;
  idea_id: string | null;
  proposal_id: string | null;
  version: number | null;
  decided_at: string;
  evidence_status: "available" | "unavailable";
  title: string | null;
  reason: string | null;
  return_condition: string | null;
  project_name: string | null;
}

export interface TelegramCard {
  idea_id: string;
  version: number;
  title: string;
  decision_id: string | null;
}

export interface Session {
  csrf_token: string;
}

export class ApiError extends Error {
  constructor(readonly status: number, readonly detail: unknown) {
    super(`HTTP ${status}`);
  }

  get code(): string | null {
    if (this.detail && typeof this.detail === "object" && "code" in this.detail) {
      return typeof this.detail.code === "string" ? this.detail.code : null;
    }
    return null;
  }

  get currentVersion(): number | null {
    if (this.detail && typeof this.detail === "object" && "current_version" in this.detail) {
      return typeof this.detail.current_version === "number" ? this.detail.current_version : null;
    }
    return null;
  }
}

export function withQuery(path: string, values: Record<string, string | number | undefined | null>) {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(values)) {
    if (value !== null && value !== undefined && value !== "") query.set(key, String(value));
  }
  return query.size ? `${path}?${query}` : path;
}

export async function request<T>(
  path: string, options: {
    method?: string; body?: unknown; csrf?: string; signal?: AbortSignal; keepalive?: boolean;
    onHeaders?: (headers: Headers) => void;
  } = {},
): Promise<T> {
  const { method, body, csrf, signal, keepalive } = options;
  const headers = new Headers();
  if (csrf) headers.set("X-CSRF-Token", csrf);
  if (body !== undefined) headers.set("Content-Type", "application/json");
  const response = await fetch(path, {
    method, headers, signal, keepalive, credentials: "same-origin", cache: "no-store",
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) {
    const error = await response.json().catch(() => undefined);
    throw new ApiError(response.status, error?.detail);
  }
  options.onHeaders?.(response.headers);
  return response.status === 204 ? undefined as T : response.json() as Promise<T>;
}

export function dateLabel(value: string) {
  return new Intl.DateTimeFormat("ru", {
    timeZone: "UTC", day: "numeric", month: "long", year: "numeric",
  }).format(new Date(value));
}
