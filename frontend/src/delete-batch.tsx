import { useState } from "react";
import { LoaderCircle } from "lucide-react";
import {
  AlertDialog,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Button } from "@/components/ui/button";
import {
  api,
  formatTime,
  message,
  send,
  type Batch,
  type LogFile,
} from "@/lib/api";
import { Warning } from "./shared";

export function cleanupText(phase?: string | null) {
  switch (phase) {
    case "files":
      return "正在清理暂存文件和独占原文";
    case "index":
      return "正在删除日志索引";
    case "shared":
      return "正在更新共用日志的批次和标签";
    case "ledger":
      return "正在清理导入记录";
    case "blocked":
      return "索引暂时只读，后台会在恢复写入后继续清理。仍可删除其他文件。";
    case "retry":
      return "清理暂时中断，后台会自动重试";
    default:
      return "已排队，当前写入结束后开始清理";
  }
}

type Target = Batch & { files: number };

export function DeleteDialog({
  batches,
  file,
  onClose,
  onQueued,
}: {
  batches: Target[];
  file?: LogFile;
  onClose: () => void;
  onQueued: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const first = batches[0];
  const single = batches.length === 1;
  const count = batches.reduce((sum, b) => sum + b.files, 0);
  async function remove() {
    setBusy(true);
    setError("");
    try {
      if (single) {
        const path =
          "batches/" +
          encodeURIComponent(first.id) +
          (file ? "/files/" + encodeURIComponent(file.id) : "");
        await api(path + "?cancel_pending=true", { method: "DELETE" });
      } else {
        await send("cleanup", {
          ids: batches.map((b) => b.id),
          cancel_pending: true,
        });
      }
      onQueued();
    } catch (e) {
      setError(message(e));
      setBusy(false);
    }
  }
  return (
    <AlertDialog
      open
      onOpenChange={(open) => {
        if (!open && !busy) onClose();
      }}
    >
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>
            {file
              ? "永久删除这个文件？"
              : single
                ? "永久删除本批日志？"
                : "永久删除所选 " + batches.length + " 个批次？"}
          </AlertDialogTitle>
          <AlertDialogDescription className="break-all text-left leading-6">
            {file ? file.path : "共 " + count.toLocaleString() + " 个文件"}
          </AlertDialogDescription>
        </AlertDialogHeader>
        <div className="max-h-[30vh] space-y-2 overflow-auto text-sm">
          {batches.map((b) => (
            <div key={b.id}>
              {b.project} · {formatTime(b.created)}
              {!single && " · " + b.files + " 个文件"}
              <code className="block break-all text-xs text-muted-foreground">
                {b.id}
              </code>
            </div>
          ))}
        </div>
        <p className="rounded-lg bg-red-50 p-3 text-sm leading-6 text-red-900">
          将取消所选文件的排队导入，删除暂存文件、独占的原文和索引。其他文件仍使用的内容会保留。此操作影响所有同事，无法撤销。
        </p>
        <Warning text={error} />
        <AlertDialogFooter>
          <AlertDialogCancel disabled={busy}>取消</AlertDialogCancel>
          <Button variant="destructive" disabled={busy} onClick={remove}>
            {busy && <LoaderCircle className="animate-spin" />}
            {busy ? "正在提交…" : "确认删除"}
          </Button>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  );
}
