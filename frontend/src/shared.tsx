import { useEffect, useState, type ReactNode } from "react";
import {
  ArrowLeft,
  Check,
  CircleAlert,
  Copy,
  LoaderCircle,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

export function Warning({ text }: { text: string }) {
  return text ? (
    <div
      className="my-3 flex items-center gap-2 rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-800 break-all"
      role="alert"
    >
      <CircleAlert className="size-4 shrink-0" />
      {text}
    </div>
  ) : null;
}
export function Busy() {
  return (
    <div
      className="flex items-center justify-center gap-2 py-12 text-sm text-muted-foreground"
      role="status"
    >
      <LoaderCircle className="size-4 animate-spin" />
      正在加载…
    </div>
  );
}
export function CopyId({ value }: { value: string }) {
  const [copied, setCopied] = useState(false);
  useEffect(() => {
    if (!copied) return;
    const timer = setTimeout(() => setCopied(false), 1800);
    return () => clearTimeout(timer);
  }, [copied]);
  async function copy() {
    try {
      await navigator.clipboard.writeText(value);
    } catch {
      // Company LAN deployments may use HTTP, where Clipboard API is unavailable.
      const temp = document.createElement("textarea");
      temp.value = value;
      document.body.append(temp);
      temp.select();
      const ok = document.execCommand("copy");
      temp.remove();
      if (!ok) {
        window.prompt("请复制批次编号", value);
        return;
      }
    }
    setCopied(true);
  }
  return (
    <span
      className="inline-flex items-center gap-1 text-muted-foreground"
      title={value}
    >
      <code className="text-[13px]">{value.slice(0, 12)}</code>
      <Button
        type="button"
        onClick={copy}
        size="icon-xs"
        variant="ghost"
        aria-label={copied ? "已复制" : "复制完整批次编号"}
      >
        {copied ? <Check className="text-emerald-600" /> : <Copy />}
      </Button>
    </span>
  );
}
export function Title({
  children,
  action,
  back,
}: {
  children: ReactNode;
  action?: ReactNode;
  back?: string;
}) {
  return (
    <div className="page-title">
      <h1>
        {back && (
          <Button variant="outline" size="icon-sm" asChild>
            <a href={back} aria-label="返回">
              <ArrowLeft />
            </a>
          </Button>
        )}
        {children}
      </h1>
      {action}
    </div>
  );
}
export function Steps({ step }: { step: number }) {
  return (
    <ol aria-label="导入步骤" className="steps">
      {["上传文件", "预览确认", "导入结果"].map((t, i) => (
        <li
          key={t}
          aria-current={i === step ? "step" : undefined}
          className={cn(i <= step && "reached")}
        >
          <span>{i < step ? <Check className="size-3.5" /> : i + 1}</span>
          {t}
        </li>
      ))}
    </ol>
  );
}
