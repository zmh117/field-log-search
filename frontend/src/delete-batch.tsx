import { useState } from "react";
import { LoaderCircle, Trash2 } from "lucide-react";
import {
  AlertDialog,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
  AlertDialogTrigger,
} from "@/components/ui/alert-dialog";
import { Button } from "@/components/ui/button";
import { api, formatTime, message, type Batch } from "@/lib/api";
import { Warning } from "./shared";

export function DeleteBatch({
  batch,
  count,
  disabled,
  onDeleted,
  compact = false,
}: {
  batch: Batch;
  count: number;
  disabled: boolean;
  onDeleted: () => void;
  compact?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function remove() {
    setBusy(true);
    setError("");
    try {
      await api("batches/" + encodeURIComponent(batch.id), {
        method: "DELETE",
      });
      setOpen(false);
      onDeleted();
    } catch (e) {
      setError(message(e));
    } finally {
      setBusy(false);
    }
  }
  return (
    <AlertDialog
      open={open}
      onOpenChange={(value) => {
        if (busy) return;
        setError("");
        setOpen(value);
      }}
    >
      <AlertDialogTrigger asChild>
        <Button
          variant={compact ? "ghost" : "outline"}
          size={compact ? "sm" : "default"}
          className="text-red-700 hover:bg-red-50 hover:text-red-800"
          disabled={disabled}
          aria-label={`删除日志，${batch.project}，批次 ${batch.id.slice(0, 12)}`}
          title={disabled ? "请等待导入结束后再删除" : "删除本批日志"}
        >
          <Trash2 />
          <span className={compact ? "max-sm:sr-only" : ""}>
            {compact ? "删除" : "删除日志"}
          </span>
        </Button>
      </AlertDialogTrigger>
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>永久删除本批日志？</AlertDialogTitle>
          <AlertDialogDescription className="break-all text-left leading-6">
            「{batch.project}」于 {formatTime(batch.created)} 上传的 {count}{" "}
            个文件
            <br />
            批次编号 <code className="text-xs">{batch.id}</code>
          </AlertDialogDescription>
        </AlertDialogHeader>
        <p className="rounded-lg bg-red-50 p-3 text-sm leading-6 text-red-900">
          本批导入记录、暂存文件及仅本批使用的原文和索引将被删除。其他批次共用的内容会保留。此操作影响所有同事，无法撤销。
        </p>
        <Warning text={error} />
        <AlertDialogFooter>
          <AlertDialogCancel disabled={busy}>取消</AlertDialogCancel>
          <Button
            variant="destructive"
            disabled={busy || disabled}
            onClick={remove}
          >
            {busy && <LoaderCircle className="animate-spin" />}
            {busy ? "正在删除…" : "确认删除"}
          </Button>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  );
}
