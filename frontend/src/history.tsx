import { useCallback, useEffect, useState } from "react";
import {
  ArrowRight,
  ChevronRight,
  FolderClosed,
  History,
  Inbox,
  LoaderCircle,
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
import { DeleteBatch } from "./delete-batch";

export function Status({ row }: { row: Summary }) {
  const [type, text] = row.pending
    ? ["wait", "待确认"]
    : row.done + row.failed < row.files
      ? ["info", "导入中"]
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
  projectNames,
  refreshStorage,
}: {
  recent?: boolean;
  projectNames?: Map<string, string>;
  refreshStorage: () => void;
}) {
  const [rows, setRows] = useState<Summary[]>([]);
  const [more, setMore] = useState(false);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(true);
  const [deleted, setDeleted] = useState("");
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
  return (
    <Card className="history-card">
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
      {deleted && (
        <p
          role="status"
          className="bg-emerald-50 px-6 py-3 text-sm text-emerald-800"
        >
          已删除批次 {deleted.slice(0, 12)} 及其独占的日志和索引。
        </p>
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
              <TableRow key={r.id}>
                <TableCell>
                  <span className="project-name">
                    <FolderClosed />
                    {projectNames?.get(r.project_key) ?? r.project}
                  </span>
                  <span className="compact-time">
                    {formatTime(r.created).slice(5)}
                  </span>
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
                  <Status row={r} />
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
                    <DeleteBatch
                      compact
                      batch={{
                        ...r,
                        project: projectNames?.get(r.project_key) ?? r.project,
                      }}
                      count={r.files}
                      disabled={busy || r.done + r.pending + r.failed < r.files}
                      onDeleted={() => {
                        setDeleted(r.id);
                        setRows((prev) =>
                          prev.filter((row) => row.id !== r.id),
                        );
                        if (recent || rows.length === 1) void load();
                        refreshStorage();
                      }}
                    />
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
