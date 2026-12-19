import { useCallback, useEffect, useRef, useState } from "react";
import { HardDrive, RefreshCw, Trash2, TriangleAlert } from "lucide-react";
import { Button } from "@/components/ui/button";
import { api, ApiError, fileSize, message } from "@/lib/api";

type Capacity = {
  level: "normal" | "warning" | "blocked";
  disk: string;
  used_percent: number;
  available_bytes: number;
  stop_percent: number;
  index_read_only: boolean;
  index_missing: boolean;
  ledger_unavailable?: boolean;
  mount_error?: string;
  host_directory?: string;
  usage: {
    raw: number;
    staged: number;
    index: number | null;
    ledger: number;
    svn: number;
    reserve: number;
  } | null;
  index_reclaim: "pending" | "needs_space" | null;
};

export function useStorage() {
  const [state, setState] = useState<Capacity | null>();
  const [checking, setChecking] = useState(false);
  const request = useRef(0);
  const refresh = useCallback(async () => {
    const id = ++request.current;
    setChecking(true);
    try {
      const data = await api<Capacity>("storage", { cache: "no-store" });
      if (id === request.current) setState(data);
      return data;
    } catch {
      if (id === request.current) setState(null);
    } finally {
      if (id === request.current) setChecking(false);
    }
  }, []);
  useEffect(() => {
    void refresh();
    window.addEventListener("focus", refresh);
    return () => window.removeEventListener("focus", refresh);
  }, [refresh]);
  useEffect(() => {
    const timer = setInterval(
      refresh,
      !state || state.index_reclaim || state.level === "blocked" ? 5000 : 30000,
    );
    return () => clearInterval(timer);
  }, [refresh, state?.index_reclaim, state?.level]);
  async function submissionError(error: unknown) {
    if (error instanceof ApiError && error.status === 507) {
      const current = await refresh();
      // The live banner owns the paused state. A batch that is too large
      // for the remaining space still needs its own error while uploads are open.
      if (current?.level === "blocked") {
        window.scrollTo(0, 0);
        return "";
      }
    }
    return message(error);
  }
  return {
    state,
    checking,
    refresh,
    submissionError,
    paused: !state || state.level === "blocked",
  };
}

export type StorageStatus = ReturnType<typeof useStorage>;

export function StorageNotice({
  storage: { state, checking, refresh, paused },
  history,
}: {
  storage: StorageStatus;
  history: boolean;
}) {
  if (state === undefined) return null;
  const usage = state && (
    <span className="tabular-nums">
      {state.disk}总用量 <b>{state.used_percent}%</b>，可用{" "}
      {fileSize(state.available_bytes)}（含其他服务占用）
    </span>
  );
  const breakdown = state && (
    <div className="flex w-full flex-wrap gap-x-4 gap-y-1 text-sm tabular-nums">
      {state.usage && (
        <>
          <b>本项目</b>
          <span>日志原文 {fileSize(state.usage.raw)}</span>
          <span>上传暂存 {fileSize(state.usage.staged)}</span>
          <span>
            日志索引{" "}
            {state.usage.index === null
              ? "暂不可用"
              : fileSize(state.usage.index)}
          </span>
          <span>导入账本 {fileSize(state.usage.ledger)}</span>
          <span>SVN 缓存 {fileSize(state.usage.svn)}</span>
          <span>应急预留 {fileSize(state.usage.reserve)}</span>
        </>
      )}
      {state.host_directory && (
        <span className="w-full break-all">
          宿主机文件清单 <code>{state.host_directory}/清单.tsv</code>
          {!state.mount_error && "。直接删除同一路径的文件会影响所有共用批次。"}
        </span>
      )}
    </div>
  );
  const reclaim = state?.index_reclaim && (
    <span role="status" className="block text-sm">
      {state.index_reclaim === "needs_space"
        ? "回收索引空间需要更多临时空间。请先释放磁盘空间，后台会自动重试。"
        : "索引空间回收任务已排队，后台将在导入空闲时处理。"}
    </span>
  );
  if (state?.level === "normal")
    return history || reclaim ? (
      <div className="mb-4 flex flex-wrap items-center gap-2 text-sm text-muted-foreground">
        <HardDrive className="size-4" />
        {usage}
        <Button size="sm" variant="ghost" onClick={refresh} disabled={checking}>
          <RefreshCw className={checking ? "animate-spin" : ""} />
          刷新容量
        </Button>
        {breakdown}
        {reclaim}
      </div>
    ) : null;
  return (
    <section
      className={"storage-notice " + (paused ? "blocked" : "warning")}
      role={paused ? "alert" : "status"}
    >
      <TriangleAlert aria-hidden="true" className="size-6" />
      <div className="min-w-0 flex-1">
        <h2>
          {!state
            ? "无法获取磁盘容量，已暂停上传"
            : state.mount_error
              ? state.mount_error
              : state.ledger_unavailable
                ? "磁盘已满，导入账本暂不可用"
                : state.index_missing
                  ? "等待日志索引重建，已暂停上传和导入"
                  : state.index_read_only
                    ? "索引暂时只读，已暂停上传和导入"
                    : paused
                      ? "磁盘空间不足，已暂停上传和导入"
                      : "磁盘空间即将不足"}
        </h2>
        <p className="mt-1 text-sm leading-6">
          {usage}
          {!state
            ? "可尝试清理日志。请检查服务连接并刷新容量。"
            : state.mount_error
              ? "。暂停导入和清理，请恢复原日志目录及 .field-log-id 文件。"
              : state.ledger_unavailable
                ? "。请先在宿主机释放空间，恢复后会自动重试。"
                : state.index_missing
                  ? "。仍可清理文件，后台会自动重试创建索引。"
                  : state.index_read_only
                    ? "。仍可删除文件，索引恢复写入后会自动完成清理。"
                    : paused
                      ? `。仍可删除文件或整批日志，用量低于 ${state.stop_percent}% 后自动恢复导入。`
                      : `。达到 ${state.stop_percent}% 时将暂停上传和导入，可删除文件或整批日志。`}
        </p>
        {breakdown}
        {reclaim}
      </div>
      <div className="flex items-center gap-2">
        <Button size="sm" variant="ghost" onClick={refresh} disabled={checking}>
          <RefreshCw className={checking ? "animate-spin" : ""} />
          刷新容量
        </Button>
        {!history && (
          <Button asChild size="sm" className="cleanup-link">
            <a href="?page=history">
              <Trash2 />
              清理日志
            </a>
          </Button>
        )}
      </div>
    </section>
  );
}
