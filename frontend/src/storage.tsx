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
    const timer = setInterval(refresh, 30000);
    window.addEventListener("focus", refresh);
    return () => {
      clearInterval(timer);
      window.removeEventListener("focus", refresh);
    };
  }, [refresh]);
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
      {state.disk}已用 <b>{state.used_percent}%</b>，可用{" "}
      {fileSize(state.available_bytes)}
    </span>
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
            : paused
              ? "磁盘空间不足，已暂停上传"
              : "磁盘空间即将不足"}
        </h2>
        <p className="mt-1 text-sm leading-6">
          {usage}
          {!state
            ? "请检查服务连接并刷新容量。"
            : paused
              ? `。请清理旧日志，用量低于 ${state.stop_percent}% 后自动恢复上传和确认导入。`
              : `。达到 ${state.stop_percent}% 时将暂停上传和确认导入，请及时清理旧日志。`}
        </p>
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
