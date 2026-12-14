import { useCallback, useEffect, useRef, useState } from "react";
import { FolderCog, Pencil, Plus, RotateCcw, Trash2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { api, message, send } from "@/lib/api";
import { Warning } from "./shared";

type Project = { name: string; project_key: string; deleted: boolean };
type Options = Record<string, Omit<Project, "name">>;

export function useProjects() {
  const [rows, setRows] = useState<Project[]>([]);
  const [selected, select] = useState<string>();
  const [error, setError] = useState("");
  const revision = useRef(0);
  const replace = useCallback((data: Options, pick?: string) => {
    revision.current++;
    const next = Object.entries(data).map(([name, p]) => ({ ...p, name }));
    setRows(next);
    setError("");
    select((old) => {
      if (pick) return pick;
      if (old === undefined)
        return next.find((p) => !p.deleted)?.project_key ?? "";
      // Never switch a pending upload to another project when its selection disappears.
      return next.some((p) => !p.deleted && p.project_key === old) ? old : "";
    });
  }, []);
  const refresh = useCallback(async () => {
    const id = ++revision.current;
    try {
      const data = await api<Options>("projects?include_deleted=true");
      if (id === revision.current) replace(data);
    } catch (e) {
      if (id === revision.current) setError(message(e));
    }
  }, [replace]);
  useEffect(() => {
    void refresh();
  }, [refresh]);
  return { rows, selected: selected ?? "", select, error, refresh, replace };
}

export function ManageProjects({
  projects,
  disabled,
}: {
  projects: ReturnType<typeof useProjects>;
  disabled: boolean;
}) {
  const [draft, setEditing] = useState<Project>();
  const [removing, setRemoving] = useState<Project>();
  const [error, setError] = useState("");
  const [pending, setPending] = useState(false);
  const live = projects.rows.filter((p) => !p.deleted);
  const deleted = projects.rows.filter((p) => p.deleted);
  const editing = live.find(
    (p) => p.project_key === draft?.project_key && p.name === draft.name,
  );

  async function save(
    action: "create" | "rename" | "remove" | "restore",
    item: { name: string; project_key?: string; new_name?: string },
    form?: HTMLFormElement,
  ) {
    setError("");
    setPending(true);
    try {
      const data = await send<Options>(
        action === "restore" ? "projects/restore" : "projects",
        {
          name: item.name,
          project_key: item.project_key,
          new_name: item.new_name,
        },
        action === "remove" ? "DELETE" : action === "rename" ? "PATCH" : "POST",
      );
      projects.replace(
        data,
        action === "create"
          ? item.name
          : action === "restore"
            ? item.project_key
            : undefined,
      );
      setEditing(undefined);
      form?.reset();
    } catch (e) {
      setError(message(e));
      void projects.refresh();
    } finally {
      setPending(false);
    }
  }
  function editor(p?: Project) {
    return (
      <form
        className="flex items-center gap-2"
        onSubmit={(e) => {
          e.preventDefault();
          const form = e.currentTarget;
          const name = String(new FormData(form).get("name") || "").trim();
          if (p) void save("rename", { ...p, new_name: name });
          else void save("create", { name }, form);
        }}
      >
        <Input
          name="name"
          required
          autoFocus={!!p}
          maxLength={80}
          aria-label={p ? "编辑项目名称" : "新项目名称"}
          placeholder="输入项目名称"
          defaultValue={p?.name}
          disabled={pending || (!p && !!editing)}
        />
        {p && (
          <Button
            type="button"
            size="sm"
            variant="ghost"
            disabled={pending}
            onClick={() => {
              setEditing(undefined);
              setError("");
            }}
          >
            取消
          </Button>
        )}
        <Button disabled={pending || (!p && !!editing)}>
          {p ? (
            "保存"
          ) : (
            <>
              <Plus />
              新建项目
            </>
          )}
        </Button>
      </form>
    );
  }
  function row(p: Project) {
    return (
      <div key={p.project_key} className="py-3">
        {editing?.project_key === p.project_key ? (
          editor(editing)
        ) : (
          <div className="flex items-center gap-2">
            <div className="min-w-0 flex-1 break-all text-sm font-medium">
              {p.name}
              {p.name !== p.project_key && (
                <div className="mt-1 text-xs font-normal text-muted-foreground">
                  固定标识 · {p.project_key}
                </div>
              )}
            </div>
            {p.deleted ? (
              <Button
                size="sm"
                variant="outline"
                disabled={pending || !!editing}
                aria-label={"恢复项目" + p.name}
                onClick={() => void save("restore", p)}
              >
                <RotateCcw />
                恢复
              </Button>
            ) : (
              <>
                <Button
                  size="sm"
                  variant="ghost"
                  disabled={pending || !!editing}
                  aria-label={"编辑项目" + p.name}
                  onClick={() => {
                    setEditing(p);
                    setError("");
                  }}
                >
                  <Pencil />
                  编辑
                </Button>
                <Button
                  size="sm"
                  variant="ghost"
                  disabled={pending || !!editing}
                  className="text-muted-foreground hover:text-destructive"
                  aria-label={"删除项目" + p.name}
                  onClick={() => setRemoving(p)}
                >
                  <Trash2 />
                  删除
                </Button>
              </>
            )}
          </div>
        )}
      </div>
    );
  }
  return (
    <Dialog
      onOpenChange={(open) => {
        if (open) {
          setEditing(undefined);
          setError("");
          void projects.refresh();
        }
      }}
    >
      <DialogTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="manage"
          disabled={disabled}
        >
          <FolderCog />
          管理项目
        </Button>
      </DialogTrigger>
      <DialogContent className="flex max-h-[90dvh] flex-col gap-4 overflow-hidden p-0 sm:max-w-[552px]">
        <DialogHeader className="px-6 pt-6 text-left">
          <DialogTitle>管理项目</DialogTitle>
          <DialogDescription className="mt-1 leading-6">
            所有同事共享项目。改名后历史记录同步显示新名称，删除后仍可查询历史日志。
          </DialogDescription>
        </DialogHeader>
        <div className="px-6">
          {editor()}
          <Warning text={error || projects.error} />
        </div>
        <div className="overflow-y-auto border-y bg-muted/30 px-6">
          <div className="divide-y">{live.map(row)}</div>
          {!live.length && (
            <p className="py-5 text-center text-sm text-muted-foreground">
              暂无可用项目，请新建或恢复项目
            </p>
          )}
          {deleted.length > 0 && (
            <details className="border-t py-3">
              <summary className="cursor-pointer text-sm text-muted-foreground">
                已删除（{deleted.length}）
              </summary>
              <div className="divide-y">{deleted.map(row)}</div>
            </details>
          )}
        </div>
        <div className="flex items-center justify-between gap-4 px-6 pb-4">
          <span className="truncate text-xs text-muted-foreground">
            {projects.selected &&
              "已选项目 · " +
                live.find((p) => p.project_key === projects.selected)?.name}
          </span>
          <DialogClose asChild>
            <Button disabled={pending || !!editing}>完成</Button>
          </DialogClose>
        </div>
      </DialogContent>
      <AlertDialog
        open={!!removing}
        onOpenChange={(open) => {
          if (!open) setRemoving(undefined);
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>删除项目？</AlertDialogTitle>
            <AlertDialogDescription className="break-all">
              所有同事将无法向「{removing?.name}
              」上传或确认导入。历史日志和标签保留，可在「已删除」中恢复项目。
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>取消</AlertDialogCancel>
            <AlertDialogAction
              variant="destructive"
              onClick={() => {
                if (removing) void save("remove", removing);
              }}
            >
              确认删除
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </Dialog>
  );
}
