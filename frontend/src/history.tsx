import { useCallback, useEffect, useState } from "react";
import {
  ArrowRight,
  ChevronRight,
  FolderClosed,
  History,
  Inbox,
  LoaderCircle,
  Trash2,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import {
  Table,
  TableHeader,
  TableRow,
  TableHead,
  TableCell,
  TableBody,
} from "@/components/ui/table";
import { api, formatTime, message, type Summary } from "@/lib/api";
import { Busy, CopyId, Warning } from "./shared";
import { cleanupText, DeleteDialog } from "./delete-batch";

function Status({ row, paused }: { row: Summary; paused: boolean }) {
  const [type, text] = row.deleting
    ? ["wait", "清理中"]
    : row.pending
      ? ["wait", "待确认"]
      : row.done + row.failed < row.files
        ? ["info", paused ? "导入已暂停" : "导入中"]
        : row.failed
          ? ["error", row.done ? "部分失败" : "失败"]
          : ["ok", "已完成"];
  return (
    <Badge className={"status " + type}>
      <i />
      {text}
    </Badge>
  );
}
export function HistoryList({
  recent = false,
  paused,
  projectNames,
  refreshStorage,
}: {
  recent?: boolean;
  paused: boolean;
  projectNames?: Map<string, string>;
  refreshStorage: () => void;
}) {
  const [rows, setRows] = useState<Summary[]>([]);
  const [more, setMore] = useState(false);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(true);
  const [selected, setSelected] = useState<string[]>([]);
  const [confirm, setConfirm] = useState<Summary[]>([]);
  const [phase, setPhase] = useState("");
  const [finished, setFinished] = useState(false);
  const available = rows.filter((r) => !r.deleting_all);
  const chosen = available.filter((r) => selected.includes(r.id));
  const pending = rows.filter((r) => r.deleting);

  const load = useCallback(
    async (before = "") => {
      setBusy(true);
      setError("");
      try {
        const data = await api<Summary[]>(
          "batches?limit=" +
            (recent ? 4 : 51) +
            "&before=" +
            encodeURIComponent(before),
        );
        setMore(!recent && data.length > 50);
        setRows((prev) => [...(before ? prev : []), ...data.slice(0, 50)]);
      } catch (e) {
        setError(message(e));
      } finally {
        setBusy(false);
      }
    },
    [recent],
  );
  useEffect(() => {
    void load();
  }, [load]);
  useEffect(() => {
    const ids = rows.filter((r) => r.deleting).map((r) => r.id);
    if (!ids.length) return;
    let stopped = false;
    let timer: number;
    async function poll() {
      try {
        const progress = await api<{ batches: string[]; phase: string }>(
          "cleanup",
          { cache: "no-store" },
        );
        if (stopped) return;
        setPhase(progress.phase);
        if (ids.some((id) => !progress.batches.includes(id))) {
          setFinished(true);
          refreshStorage();
          await load();
        }
      } catch {
        if (!stopped) setPhase("retry");
      }
      if (!stopped) timer = window.setTimeout(poll, 1800);
    }
    void poll();
    return () => {
      stopped = true;
      clearTimeout(timer);
    };
  }, [rows, load, refreshStorage]);
  return (
    <Card className="history-card">
      {confirm.length > 0 && (
        <DeleteDialog
          batches={confirm}
          onClose={() => setConfirm([])}
          onQueued={() => {
            const ids = new Set(confirm.map((b) => b.id));
            setRows((prev) =>
              prev.map((r) =>
                ids.has(r.id)
                  ? { ...r, deleting: true, deleting_all: true }
                  : r,
              ),
            );
            setConfirm([]);
            setSelected((prev) => prev.filter((id) => !ids.has(id)));
            setPhase("queued");
            setFinished(false);
            refreshStorage();
          }}
        />
      )}
      {recent && (
        <div className="section-line">
          <h2>
            <History />
            最近导入
          </h2>
          <Button asChild variant="ghost" size="sm" className="text-primary">
            <a href="?page=history">
              查看全部
              <ArrowRight />
            </a>
          </Button>
        </div>
      )}
      {error && (
        <div className="px-6">
          <Warning text={error} />
        </div>
      )}
      {!recent && rows.length > 0 && (
        <div className="section-line flex-wrap gap-2">
          <label className="flex cursor-pointer items-center gap-2 text-sm">
            <input
              type="checkbox"
              className="size-4 accent-primary"
              checked={
                available.length > 0 && chosen.length === available.length
              }
              disabled={!available.length}
              onChange={(e) =>
                setSelected(e.target.checked ? available.map((r) => r.id) : [])
              }
            />
            全选已加载批次
          </label>
          <Button
            size="sm"
            variant="outline"
            className="text-red-700 hover:bg-red-50"
            disabled={!chosen.length}
            onClick={() => setConfirm(chosen)}
          >
            <Trash2 />
            删除所选{chosen.length > 0 && "（" + chosen.length + "）"}
          </Button>
        </div>
      )}
      {pending.length > 0 ? (
        <p
          role="status"
          className="flex items-center gap-2 bg-amber-50 px-6 py-3 text-sm text-amber-900"
        >
          <LoaderCircle className="size-4 shrink-0 animate-spin" />
          {pending.length} 批正在清理 · {cleanupText(phase)}
        </p>
      ) : (
        finished && (
          <p
            role="status"
            className="bg-emerald-50 px-6 py-3 text-sm text-emerald-800"
          >
            所选日志和独占索引已清理。
          </p>
        )
      )}
      {!rows.length ? (
        busy ? (
          <Busy />
        ) : (
          <div className="empty">
            <Inbox />
            暂无导入记录
          </div>
        )
      ) : (
        <Table className="batches">
          <TableHeader>
            <TableRow>
              <TableHead>项目</TableHead>
              <TableHead>批次编号</TableHead>
              <TableHead>文件数</TableHead>
              <TableHead>导入时间</TableHead>
              <TableHead>状态</TableHead>
              <TableHead>操作</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {rows.map((r) => (
              <TableRow
                key={r.id}
                data-state={selected.includes(r.id) ? "selected" : undefined}
              >
                <TableCell>
                  <div className="flex items-center gap-2">
                    {!recent && (
                      <input
                        type="checkbox"
                        aria-label={"选择批次 " + r.id}
                        className="size-4 shrink-0 accent-primary"
                        checked={selected.includes(r.id)}
                        disabled={!!r.deleting_all}
                        onChange={(e) =>
                          setSelected(
                            e.target.checked
                              ? [...selected, r.id]
                              : selected.filter((id) => id !== r.id),
                          )
                        }
                      />
                    )}
                    <div>
                      <span className="project-name">
                        {recent && <FolderClosed />}
                        {projectNames?.get(r.project_key) ?? r.project}
                      </span>
                      <span className="compact-time">
                        {formatTime(r.created).slice(5)}
                      </span>
                    </div>
                  </div>
                </TableCell>
                <TableCell>
                  <CopyId value={r.id} />
                </TableCell>
                <TableCell>
                  {r.done > 0 && r.done < r.files ? r.done + " / " : ""}
                  {r.files.toLocaleString()}
                </TableCell>
                <TableCell className="timestamp">
                  {formatTime(r.created)}
                </TableCell>
                <TableCell>
                  <Status row={r} paused={paused} />
                </TableCell>
                <TableCell>
                  <div className="flex items-center justify-end gap-2 max-sm:gap-0">
                    <a
                      href={"?page=detail&batch=" + r.id}
                      className="detail-link"
                    >
                      查看详情
                      <ChevronRight />
                    </a>
                    <Button
                      variant="ghost"
                      size="sm"
                      className="text-red-700 hover:bg-red-50 hover:text-red-800"
                      disabled={!!r.deleting_all}
                      aria-label={
                        "删除日志，" + r.project + "，批次 " + r.id.slice(0, 12)
                      }
                      onClick={() =>
                        setConfirm([
                          {
                            ...r,
                            project:
                              projectNames?.get(r.project_key) ?? r.project,
                          },
                        ])
                      }
                    >
                      <Trash2 />
                      <span className="max-sm:sr-only">删除</span>
                    </Button>
                  </div>
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      )}
      {more && (
        <Button
          variant="outline"
          className="mx-auto my-4"
          disabled={busy}
          onClick={() => load(rows.at(-1)?.id)}
        >
          {busy && <LoaderCircle className="animate-spin" />}加载更早的批次
        </Button>
      )}
    </Card>
  );
}
