import { useCallback, useEffect, useState } from "react";
import {
  Check,
  ChevronRight,
  FileText,
  FolderTree,
  LoaderCircle,
  RefreshCw,
  Search,
  Tags,
  Trash2,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Progress } from "@/components/ui/progress";
import {
  api,
  ApiError,
  send,
  message,
  fileSize,
  formatTime,
  type Detail,
  type LogFile,
  type Fields,
} from "@/lib/api";
import { FieldsForm, ManageLabels, mergeFields, useCatalog } from "./labels";
import { Busy, CopyId, Steps, Title, Warning } from "./shared";
import { cleanupText, DeleteDialog } from "./delete-batch";
import type { StorageStatus } from "./storage";

const state = {
  done: "完成",
  preview: "待确认",
  failed: "失败",
  rejected: "无法解包",
  queued: "正在导入",
  publishing: "正在发布索引",
};
function filled(fields: Fields): Fields {
  return Object.fromEntries(
    Object.entries(fields)
      .map(([k, v]) => [k, v.trim()])
      .filter(([, v]) => v),
  );
}
function summarize(fields: Fields) {
  const { 环境, 基地, 车间: shop, 文件标签: tags, ...labels } = filled(fields);
  return (
    [
      环境,
      基地,
      shop,
      ...Object.entries(labels).map(([k, v]) => k + "=" + v),
      tags,
    ]
      .filter(Boolean)
      .join(" · ") || "设置车间和标签（可选）"
  );
}
function assignment(f: LogFile, fields: Fields, source: string) {
  const { 车间: shop, 文件标签: free, ...labels } = filled(fields);
  const tags = Array.from(
    new Set(
      (free || "")
        .split(/[,，]/)
        .map((t) => t.trim())
        .filter(Boolean),
    ),
  );
  if (
    tags.length + Object.keys(labels).length > 25 ||
    tags.some((t) => Array.from(t).length > 80)
  )
    throw Error(f.path + " 每份文件最多 25 个标签，每个最多 80 字");
  return { id: f.id, shop, tags, labels, source_hint: source || "" };
}
function FileEditor({
  file,
  fields,
  set,
  catalog,
  source,
  setSource,
  single,
}: {
  file: LogFile;
  fields: Fields;
  set: (v: Fields) => void;
  catalog: ReturnType<typeof useCatalog>;
  source: string;
  setSource: (v: string) => void;
  single: boolean;
}) {
  const [open, setOpen] = useState(single);
  return (
    <details
      open={open}
      data-file={file.id}
      onToggle={(e) => setOpen(e.currentTarget.open)}
    >
      <summary className="break-all">{summarize(fields)}</summary>
      {open && (
        <FieldsForm
          values={fields}
          catalog={catalog}
          prefix={file.id + "-"}
          set={set}
          extra={
            <label className="field">
              <span>来源标识（可选）</span>
              <Input
                maxLength={250}
                placeholder="未知命名文件跨批复用"
                value={source}
                onChange={(e) => setSource(e.target.value)}
              />
            </label>
          }
        />
      )}
    </details>
  );
}
export function BatchPage({
  id,
  initial,
  storage,
}: {
  id: string;
  initial: Fields;
  storage: StorageStatus;
}) {
  const [batch, setBatch] = useState<Detail>();
  const catalog = useCatalog(batch?.project_key);
  const [error, setError] = useState("");
  const [updates, setUpdates] = useState<Record<string, Fields>>({});
  const [defaults, setDefaults] = useState(initial);
  const [sources, setSources] = useState<Fields>({});
  const [bulk, setBulk] = useState<Fields>({});
  const [dir, setDir] = useState("");
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [reload, setReload] = useState(0);
  const [removing, setRemoving] = useState<LogFile | "all">();
  const [cleaning, setCleaning] = useState(false);
  const refreshStorage = storage.refresh;
  useEffect(() => {
    let cancelled = false,
      timer: number;
    async function poll() {
      try {
        const b = await api<Detail>("batches/" + encodeURIComponent(id));
        if (cancelled) return;
        setBatch(b);
        setError("");
        setBusy(false);
        if (cleaning && !b.deleting) {
          setCleaning(false);
          void refreshStorage();
        }
        if (
          b.deleting ||
          b.files.some((f) => ["queued", "publishing"].includes(f.status))
        )
          timer = window.setTimeout(poll, 1400);
      } catch (e) {
        if (!cancelled) {
          setError(message(e));
          if (e instanceof ApiError && e.status === 404) {
            if (cleaning) location.replace("?page=history");
            setBatch(undefined);
            return;
          }
          timer = window.setTimeout(poll, 4000);
        }
      }
    }
    void poll();
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [id, reload, cleaning, refreshStorage]);
  const drop = useCallback((omit: (fields: Fields) => Fields) => {
    setBulk(omit);
    setDefaults(omit);
    setUpdates((prev) =>
      Object.fromEntries(
        Object.entries(prev).map(([key, v]) => [key, omit(v)]),
      ),
    );
  }, []);
  if (!batch) return error ? <Warning text={error} /> : <Busy />;
  const files = batch.files;
  const pending = files.filter((f) => f.status === "preview");
  const failures = files.filter((f) => f.status === "failed");
  const finished = files.filter((f) =>
    ["done", "failed", "rejected"].includes(f.status),
  );
  const running = !pending.length && finished.length < files.length;
  const hasErrors = finished.some((f) => f.status !== "done");
  function apply() {
    const path = dir.trim().replace(/\/+$/, "");
    const patch = filled(bulk);
    if (!Object.keys(patch).length) {
      setNote("请先填写要批量更新的字段。");
      return;
    }
    const matches = pending.filter(
      (f) => !path || f.path.startsWith(path + "/"),
    );
    if (!matches.length) {
      setNote("没有匹配文件，请检查包内目录。");
      return;
    }
    const next = { ...updates };
    for (const f of matches)
      next[f.id] = mergeFields(updates[f.id] || defaults, patch);
    setUpdates(next);
    setNote("已应用到 " + matches.length + " 个文件。");
    setBulk({});
    setError("");
  }
  async function submit(retry = false, fileId = "") {
    if (busy || storage.paused || batch?.deleting) return;
    try {
      setBusy(true);
      if (retry)
        await send(
          "batches/" + id + "/retry" + (fileId ? "?file_id=" + fileId : ""),
          {},
        );
      else {
        if (Object.keys(filled(bulk)).length)
          throw Error("请先应用批量设置，或清空未应用的字段。");
        const data = pending.map((f) =>
          assignment(f, updates[f.id] || defaults, sources[f.id]),
        );
        await send("batches/" + id + "/confirm", data);
      }
      setReload((n) => n + 1);
    } catch (e) {
      setError(await storage.submissionError(e));
      setBusy(false);
    }
    window.scrollTo(0, 0);
  }
  return (
    <div>
      {removing && (
        <DeleteDialog
          batches={[{ ...batch, files: files.length }]}
          file={removing === "all" ? undefined : removing}
          onClose={() => setRemoving(undefined)}
          onQueued={() => {
            if (removing === "all" || files.length === 1) {
              location.replace("?page=history");
              return;
            }
            setRemoving(undefined);
            setCleaning(true);
            setReload((n) => n + 1);
            void refreshStorage();
          }}
        />
      )}
      <Title
        back="?page=history"
        action={<Steps step={pending.length || running ? 1 : 2} />}
      >
        {batch.deleting
          ? "正在清理"
          : pending.length
            ? "预览确认"
            : running
              ? storage.paused
                ? "导入已暂停"
                : "正在导入"
              : "导入结果"}
      </Title>
      <Card className="form-card">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h2>
              <FolderTree />
              {batch.project}
            </h2>
            <div className="mt-2 flex flex-wrap items-center gap-x-4 text-sm text-muted-foreground">
              <CopyId value={batch.id} />
              {formatTime(batch.created)}
              <span>共 {files.length} 个文件</span>
              {batch.reused_archives > 0 && (
                <span>预览复用了 {batch.reused_archives} 个压缩包的清单</span>
              )}
            </div>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <Button
              variant="outline"
              className="text-red-700 hover:bg-red-50"
              disabled={!!batch.deleting_all}
              onClick={() => setRemoving("all")}
            >
              <Trash2 />
              {batch.deleting_all
                ? "清理中"
                : running
                  ? "取消导入并删除整批"
                  : "删除整批"}
            </Button>
            {pending.length ? (
              <ManageLabels
                catalog={catalog}
                projectName={batch.project}
                initial={defaults}
                removed={drop}
              />
            ) : (
              <Button asChild>
                <a href={"?page=search&batches=" + id}>
                  <Search />
                  查看本批日志
                  <ChevronRight />
                </a>
              </Button>
            )}
          </div>
        </div>
        {!!pending.length && (
          <p className="text-sm text-muted-foreground">
            可直接确认导入，也可按目录或逐个文件设置车间和标签。
          </p>
        )}
        <Warning text={error || catalog.error} />
        {!!batch.deleting && (
          <p
            role="status"
            className="rounded-lg bg-amber-50 p-3 text-sm text-amber-900"
          >
            {cleanupText(batch.cleanup_phase)}
          </p>
        )}
        {pending.length > 1 && (
          <div className="space-y-4 rounded-xl border bg-muted/60 p-4">
            <h2>
              <Tags />
              批量设置
            </h2>
            <FieldsForm
              values={bulk}
              set={setBulk}
              catalog={catalog}
              prefix="bulk-"
            />
            <div className="flex items-center gap-3">
              <Input
                id="dir"
                aria-label="目录范围"
                value={dir}
                onChange={(e) => setDir(e.target.value)}
                placeholder="填写包内目录，留空应用到整批"
              />
              <Button id="bulk-set" onClick={apply} variant="outline">
                应用到文件
              </Button>
            </div>
            <p role="status" className="text-xs text-muted-foreground">
              {note || "修改环境或基地会清空未重新指定的下级，可逐个文件调整。"}
            </p>
          </div>
        )}
        {!pending.length && (
          <div className="space-y-2">
            <div className="flex flex-wrap items-center gap-2 text-sm">
              <span>
                {finished.length} / {files.length} 已处理
              </span>
              {Object.entries(batchSummary(files)).map(([key, n]) => (
                <Badge variant="secondary" key={key}>
                  {key} {n}
                </Badge>
              ))}
            </div>
            {running && (
              <Progress
                aria-label="导入进度"
                value={(100 * finished.length) / files.length}
              />
            )}
          </div>
        )}
        <div className="divide-y border-y">
          {files.map((f) => (
            <div key={f.id} className="py-3 text-sm">
              <div className="flex flex-wrap items-center gap-2">
                <FileText className="size-4 text-muted-foreground" />
                <b className="min-w-32 flex-1 break-all font-medium">
                  {f.path}
                </b>
                <span className="text-xs text-muted-foreground">
                  {fileSize(f.size)}
                </span>
                <Badge
                  className={
                    "status " +
                    (f.status === "done"
                      ? "ok"
                      : f.status === "preview"
                        ? "wait"
                        : f.status === "failed" || f.status === "rejected"
                          ? "error"
                          : "info")
                  }
                >
                  {batch.deleting_all || f.deleting
                    ? "清理中"
                    : f.status === "queued" && (storage.paused || f.error)
                      ? "已暂停"
                      : f.kind || state[f.status]}
                </Badge>
                <Button
                  size="sm"
                  variant="ghost"
                  className="text-red-700 hover:bg-red-50"
                  disabled={!!(batch.deleting_all || f.deleting)}
                  aria-label={"删除文件 " + f.path}
                  onClick={() => setRemoving(f)}
                >
                  <Trash2 />
                  删除文件
                </Button>
              </div>
              {(f.instance || f.shop || f.tags.length > 0) && (
                <p className="mt-2 break-all text-muted-foreground">
                  {[f.instance && `实例 ${f.instance}`, f.shop, ...f.tags]
                    .filter(Boolean)
                    .join(" · ")}
                </p>
              )}
              {(f.error || f.note) && (
                <p className="mt-2 break-all text-amber-800">
                  {f.error || f.note}
                </p>
              )}
              {f.status === "failed" && (
                <Button
                  size="sm"
                  className="mt-2"
                  variant="outline"
                  disabled={busy || storage.paused || !!batch.deleting}
                  onClick={() => submit(true, f.id)}
                >
                  重试此文件
                </Button>
              )}
              {f.status === "preview" && (
                <FileEditor
                  file={f}
                  single={pending.length === 1}
                  fields={updates[f.id] || defaults}
                  set={(v) => setUpdates((prev) => ({ ...prev, [f.id]: v }))}
                  catalog={catalog}
                  source={sources[f.id] || ""}
                  setSource={(v) =>
                    setSources((prev) => ({ ...prev, [f.id]: v }))
                  }
                />
              )}
            </div>
          ))}
        </div>
        <div className="flex flex-wrap items-center justify-end gap-3">
          {hasErrors && (
            <span className="mr-auto text-sm text-muted-foreground">
              请核对失败原因，无法解包的文件需重新上传。
            </span>
          )}
          {!!pending.length && (
            <Button
              className="action"
              id="confirm"
              size="lg"
              disabled={busy || storage.paused || !!batch.deleting}
              onClick={() => submit()}
            >
              {busy ? <LoaderCircle className="animate-spin" /> : <Check />}
              {storage.paused ? "已暂停导入" : "确认导入"}
            </Button>
          )}
          {!!failures.length && (
            <Button
              variant="outline"
              disabled={busy || storage.paused || !!batch.deleting}
              onClick={() => submit(true)}
            >
              <RefreshCw />
              重试失败项
            </Button>
          )}
          {!pending.length && !running && (
            <Button asChild variant="outline">
              <a href="/">继续上传</a>
            </Button>
          )}
        </div>
      </Card>
    </div>
  );
}
function batchSummary(files: LogFile[]) {
  const totals: Record<string, number> = {};
  files.forEach((f) => {
    const k = f.kind || state[f.status];
    totals[k] = (totals[k] || 0) + 1;
  });
  return totals;
}
