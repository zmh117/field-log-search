export type Groups = Record<string, string[]>;
export type Fields = Record<string, string>;
export type Batch = {
  id: string;
  deleting: boolean;
  deleting_all: boolean;
  project: string;
  project_key: string;
  created: number;
};
export type Summary = Batch & {
  files: number;
  done: number;
  pending: number;
  failed: number;
};
export type LogFile = {
  id: string;
  deleting: boolean;
  path: string;
  instance: string;
  size: number;
  shop: string;
  tags: string[];
  note: string;
  error: string;
  kind: string;
  status: "preview" | "queued" | "publishing" | "done" | "failed" | "rejected";
};
export type Detail = Batch & {
  files: LogFile[];
  reused_archives: number;
  cleanup_phase: string | null;
};
export type Hit = {
  wo_code?: string;
  task_id?: string;
  actual_position?: string;
  station?: string;
  sub_type?: string;
  level: string;
  process: string;
  instance: string;
  project: string;
  shop: string;
  tags: string[];
  event_time: string | null;
  preview: string;
  evidence: string;
  file: string;
  line: number;
};
export type Results = { total: number; hits: Hit[]; next: unknown[] | null };
export type Cursor = { line: number; offset: number };
export type Raw = { text: string; next: Cursor | null; encoding: string };

export function message(e: unknown) {
  return e instanceof Error ? e.message : "请求失败，请稍后重试";
}
export class ApiError extends Error {
  constructor(
    public status: number,
    detail: string,
  ) {
    super(detail);
  }
}
export async function api<T>(path: string, init?: RequestInit): Promise<T> {
  const r = await fetch("/api/" + path, init);
  if (!r.ok) {
    const body = await r.json().catch(() => null);
    throw new ApiError(
      r.status,
      typeof body?.detail === "string"
        ? body.detail
        : r.status === 413
          ? "上传文件超过大小限制"
          : "请求失败，请检查输入或稍后重试（" + r.status + "）",
    );
  }
  return r.json();
}
export function send<T>(path: string, body: unknown, method = "POST") {
  return api<T>(path, {
    method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}
export function formatTime(value: number | string | null) {
  if (!value) return "时间未知";
  const d = new Date(typeof value === "number" ? value * 1000 : value);
  return d.toLocaleString("sv-SE", {
    timeZone: "Asia/Shanghai",
    hour12: false,
  });
}
export function fileSize(size: number) {
  if (size < 1024) return size + " B";
  if (size < 1024 * 1024) return (size / 1024).toFixed(1) + " KB";
  if (size >= 1024 ** 3) return (size / 1024 ** 3).toFixed(1) + " GiB";
  return (size / 1024 / 1024).toFixed(1) + " MB";
}
