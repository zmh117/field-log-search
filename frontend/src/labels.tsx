import { useCallback, useEffect, useId, useRef, useState } from "react";
import {
  Check,
  ChevronDown,
  Plus,
  SlidersHorizontal,
  Tag,
  Trash2,
  X,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
  DialogClose,
} from "@/components/ui/dialog";
import {
  AlertDialog,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogTitle,
  AlertDialogHeader,
  AlertDialogFooter,
  AlertDialogAction,
  AlertDialogCancel,
} from "@/components/ui/alert-dialog";
import { api, send, message, type Fields, type Groups } from "@/lib/api";
import { Warning } from "./shared";

export function useCatalog() {
  const [groups, setGroups] = useState<Groups>({ 车间: [] });
  const [error, setError] = useState("");
  const revision = useRef(0);
  const refresh = useCallback(async () => {
    const id = ++revision.current;
    try {
      const next = await api<Groups>("labels");
      if (id === revision.current) {
        setGroups(next);
        setError("");
      }
    } catch (e) {
      if (id === revision.current) setError(message(e));
    }
  }, []);
  useEffect(() => {
    void refresh();
  }, [refresh]);
  function replace(next: Groups) {
    revision.current++;
    setGroups(next);
    setError("");
  }
  return { groups, error, refresh, replace };
}
export type Catalog = ReturnType<typeof useCatalog>;
export function Combo({
  label,
  values,
  value,
  onChange,
  refresh,
  placeholder = "选择或输入",
  id,
  maxLength = 80,
}: {
  label: string;
  values: string[];
  value: string;
  onChange: (v: string) => void;
  refresh?: () => void;
  placeholder?: string;
  id?: string;
  maxLength?: number;
}) {
  const list = useId();
  const input = useRef<HTMLInputElement>(null);
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(-1);
  const [filter, setFilter] = useState(false);
  const options = filter
    ? values.filter((x) => x.toLowerCase().includes(value.trim().toLowerCase()))
    : values;
  const expanded = open && options.length > 0;
  function show() {
    refresh?.();
    setFilter(false);
    setActive(-1);
    setOpen(true);
  }
  function choose(text: string) {
    onChange(text);
    setOpen(false);
  }
  function move(i: number) {
    setActive(i);
    document.getElementById(list + i)?.scrollIntoView({ block: "nearest" });
  }
  return (
    <div className="combo">
      <Input
        ref={input}
        id={id}
        autoComplete="off"
        className="pr-9"
        role="combobox"
        aria-label={label}
        aria-expanded={expanded}
        aria-controls={expanded ? list : undefined}
        aria-autocomplete="list"
        aria-activedescendant={
          expanded && active >= 0 ? list + active : undefined
        }
        value={value}
        maxLength={maxLength}
        placeholder={placeholder}
        onChange={(e) => {
          onChange(e.target.value);
          setFilter(true);
          setOpen(true);
          setActive(-1);
        }}
        onFocus={show}
        onClick={() => {
          if (!open) show();
        }}
        onBlur={() => setOpen(false)}
        onKeyDown={(e) => {
          if (e.nativeEvent.isComposing) return;
          if (e.key === "Escape" && open) {
            e.preventDefault();
            setOpen(false);
          }
          if (e.key === "Enter" && expanded && options[active] != null) {
            e.preventDefault();
            choose(options[active]);
          }
          if (e.key === "ArrowDown" || e.key === "ArrowUp") {
            e.preventDefault();
            if (!open) show();
            else if (options.length)
              move(
                e.key === "ArrowDown"
                  ? (active + 1) % options.length
                  : active <= 0
                    ? options.length - 1
                    : active - 1,
              );
          }
        }}
      />
      <button
        className="chevron"
        type="button"
        tabIndex={-1}
        aria-label={"展开" + label + "选项"}
        onMouseDown={(e) => e.preventDefault()}
        onClick={() => {
          if (expanded) setOpen(false);
          else if (document.activeElement === input.current) show();
          else input.current?.focus();
        }}
      >
        <ChevronDown className="size-4" />
      </button>
      {expanded && (
        <div className="choices" id={list} role="listbox" aria-label={label}>
          {options.map((v, i) => (
            <div
              key={v}
              id={list + i}
              role="option"
              aria-selected={v === value}
              data-active={active === i}
              onMouseDown={(e) => e.preventDefault()}
              onClick={() => choose(v)}
            >
              {v}
              {value === v && <Check className="size-4" />}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
export function FieldsForm({
  catalog,
  values,
  set,
  search = false,
  prefix = "",
  children,
}: {
  catalog: Catalog;
  values: Fields;
  set: (fields: Fields) => void;
  search?: boolean;
  prefix?: string;
  children?: React.ReactNode;
}) {
  function field(name: string) {
    return Object.hasOwn(values, name) ? values[name] : "";
  }
  function change(name: string, v: string) {
    set({ ...values, [name]: v });
  }
  return (
    <div className="field-grid">
      {children}
      {Object.entries(catalog.groups).map(([name, choices]) => (
        <div className="field" key={name}>
          <label htmlFor={prefix + name}>{name}</label>
          <Combo
            id={prefix + name}
            label={name}
            values={choices}
            value={field(name)}
            onChange={(v) => change(name, v)}
            maxLength={name === "车间" ? 80 : 79 - Array.from(name).length}
            refresh={catalog.refresh}
            placeholder={search ? "不限" : "选择或输入" + name}
          />
        </div>
      ))}
      <div className="field free-tags">
        <label htmlFor={prefix + "tags"}>{search ? "标签" : "文件标签"}</label>
        <div className="relative">
          <Tag className="input-icon" />
          <Input
            id={prefix + "tags"}
            className="pl-9"
            placeholder={search ? "文件标签或 名称=值" : "多个标签用逗号分隔"}
            value={field("文件标签")}
            onChange={(e) => change("文件标签", e.target.value)}
          />
        </div>
      </div>
    </div>
  );
}
export function ManageLabels({
  catalog,
  removed,
}: {
  catalog: Catalog;
  removed: (name: string) => void;
}) {
  const [error, setError] = useState("");
  const [pending, setPending] = useState(false);
  const [remove, setRemove] = useState<{ name: string; value?: string }>();
  async function edit(
    item: { name: string; value?: string },
    deleting = false,
    form?: HTMLFormElement,
  ) {
    setError("");
    setPending(true);
    try {
      const next = await send<Groups>(
        "labels",
        item,
        deleting ? "DELETE" : "POST",
      );
      catalog.replace(next);
      if (deleting && !item.value) removed(item.name);
      form?.reset();
    } catch (e) {
      setError(message(e));
    } finally {
      setPending(false);
    }
  }
  function add(name?: string) {
    const title = name ? "添加" + name + "候选值" : "新标签名";
    return (
      <form
        className="flex items-center gap-2"
        onSubmit={(e) => {
          e.preventDefault();
          const form = e.currentTarget;
          const text = String(new FormData(form).get("text") || "").trim();
          void edit(name ? { name, value: text } : { name: text }, false, form);
        }}
      >
        <Input
          required
          name="text"
          maxLength={name ? 80 : 32}
          aria-label={title}
          placeholder={name ? "输入新候选值" : "输入标签名，例如产线"}
        />
        <Button variant={name ? "outline" : "default"} disabled={pending}>
          <Plus />
          {name ? "添加选项" : "添加标签"}
        </Button>
      </form>
    );
  }
  return (
    <Dialog
      onOpenChange={(open) => {
        if (open) {
          setError("");
          void catalog.refresh();
        }
      }}
    >
      <DialogTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="sm"
          data-manage=""
          className="manage"
        >
          <SlidersHorizontal />
          管理标签
        </Button>
      </DialogTrigger>
      <DialogContent className="max-h-[90dvh] gap-4 overflow-hidden p-0 sm:max-w-[552px] flex flex-col">
        <DialogHeader className="px-6 pt-6 text-left">
          <DialogTitle>管理标签</DialogTitle>
          <DialogDescription className="mt-1 leading-6">
            团队共享标签和选项。删除后，已导入的日志仍可按原值查询。
          </DialogDescription>
        </DialogHeader>
        <div className="px-6">
          {add()}
          <Warning text={error || catalog.error} />
        </div>
        <div className="divide-y overflow-y-auto border-y bg-muted/30 px-6">
          {Object.entries(catalog.groups).map(([name, items]) => (
            <div key={name} className="py-4">
              <div className="flex items-center justify-between gap-2">
                <strong className="break-all text-sm">{name}</strong>
                {name === "车间" ? (
                  <span className="text-xs text-muted-foreground">
                    归属必填
                  </span>
                ) : (
                  <Button
                    disabled={pending}
                    size="sm"
                    variant="ghost"
                    className="text-muted-foreground hover:text-destructive"
                    aria-label={"删除标签" + name}
                    onClick={() => setRemove({ name })}
                  >
                    <Trash2 />
                    删除标签
                  </Button>
                )}
              </div>
              <div className="my-2.5 flex flex-wrap gap-2">
                {items.map((v) => (
                  <span className="chip" key={v}>
                    {v}
                    <button
                      disabled={pending}
                      aria-label={"删除" + name + "候选值" + v}
                      onClick={() => setRemove({ name, value: v })}
                    >
                      <X className="size-3.5" />
                    </button>
                  </span>
                ))}
                {!items.length && (
                  <span className="text-xs text-muted-foreground">
                    确认导入时会自动记住新值
                  </span>
                )}
              </div>
              {add(name)}
            </div>
          ))}
        </div>
        <div className="flex justify-end px-6 pb-4">
          <DialogClose asChild>
            <Button>完成</Button>
          </DialogClose>
        </div>
      </DialogContent>
      <AlertDialog
        open={!!remove}
        onOpenChange={(v) => {
          if (!v) setRemove(undefined);
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>
              删除{remove?.value ? "候选值" : "标签"}？
            </AlertDialogTitle>
            <AlertDialogDescription className="break-all">
              将为所有同事移除「{remove?.name}」
              {remove?.value
                ? "中的「" + remove.value + "」"
                : "和它的全部选项"}
              。已导入的日志不受影响。
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>取消</AlertDialogCancel>
            <AlertDialogAction
              variant="destructive"
              onClick={() => {
                if (remove) void edit(remove, true);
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
