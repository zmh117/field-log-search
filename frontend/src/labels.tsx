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

const levels = ["环境", "基地", "车间"];
type LocationPath = [string, string, string];
type Snapshot = { groups: Groups; paths: LocationPath[] };

// A patch may set several levels together, e.g. a directory-wide assignment.
export function mergeFields(fields: Fields, patch: Fields) {
  const next = { ...fields };
  const changed = levels.findIndex(
    (name) =>
      Object.hasOwn(patch, name) &&
      (fields[name] || "").trim() !== patch[name].trim(),
  );
  if (changed >= 0) {
    for (const name of levels.slice(changed + 1)) delete next[name];
  }
  return { ...next, ...patch };
}

export function resetLocation(fields: Fields) {
  const next = { ...fields };
  for (const name of levels) delete next[name];
  return next;
}

export function useCatalog(project?: string) {
  const [snapshot, setSnapshot] = useState<Snapshot & { project?: string }>({
    groups: { 环境: [], 基地: [], 车间: [] },
    paths: [],
  });
  const [error, setError] = useState("");
  const revision = useRef(0);
  const refresh = useCallback(async () => {
    const id = ++revision.current;
    try {
      const next = await api<Snapshot>(
        "label-catalog?project=" + encodeURIComponent(project ?? ""),
      );
      if (id === revision.current) {
        setSnapshot({ ...next, project });
        setError("");
      }
    } catch (e) {
      if (id === revision.current) setError(message(e));
    }
  }, [project]);
  useEffect(() => {
    if (project !== undefined) void refresh();
  }, [project, refresh]);
  const paths =
    project !== undefined && project === snapshot.project ? snapshot.paths : [];
  return { groups: snapshot.groups, paths, project, error, refresh };
}
export type Catalog = ReturnType<typeof useCatalog>;

function optionsFor(catalog: Catalog, fields: Fields, search = false) {
  const options = { ...catalog.groups };
  const values = levels.map(() => new Set<string>());
  for (const path of catalog.paths) {
    for (const [i, name] of levels.entries()) {
      if (path[i]) values[i].add(path[i]);
      const selected = (fields[name] || "").trim();
      if ((!search || selected) && selected !== path[i]) break;
    }
  }
  for (const [i, name] of levels.entries()) {
    if (Object.hasOwn(options, name)) options[name] = Array.from(values[i]);
  }
  const names = [
    ...levels.filter((n) => Object.hasOwn(options, n)),
    ...Object.keys(options).filter((n) => !levels.includes(n)),
  ];
  return names.map((name) => [name, options[name]] as const);
}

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
      {open && !values.length && !value && (
        <div className="choices text-sm text-muted-foreground" role="status">
          <div className="px-2 py-1.5">暂无候选，可直接输入</div>
        </div>
      )}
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
  extra,
}: {
  catalog: Catalog;
  values: Fields;
  set: (fields: Fields) => void;
  search?: boolean;
  prefix?: string;
  children?: React.ReactNode;
  extra?: React.ReactNode;
}) {
  function field(name: string) {
    return Object.hasOwn(values, name) ? values[name] : "";
  }
  function change(name: string, v: string) {
    set(mergeFields(values, { [name]: v }));
  }
  return (
    <div className="field-grid">
      {children}
      {optionsFor(catalog, values, search).map(([name, choices]) => (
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
      {extra}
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
  projectName,
  initial,
  removed,
}: {
  catalog: Catalog;
  projectName?: string;
  initial: Fields;
  removed: (update: (fields: Fields) => Fields) => void;
}) {
  const [branch, setBranch] = useState<Fields>({});
  const options = optionsFor(catalog, branch);
  function selectParent(name: string, value: string) {
    setBranch((prev) => mergeFields(prev, { [name]: value }));
  }
  function path(name: string) {
    return [
      projectName,
      ...levels.slice(0, levels.indexOf(name)).map((k) => branch[k]),
    ]
      .filter(Boolean)
      .join(" / ");
  }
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
      const { name, value } = item;
      const scoped = !!value && levels.includes(name);
      await send(
        "labels",
        scoped
          ? {
              ...item,
              project: catalog.project,
              environment: branch.环境,
              base: branch.基地,
            }
          : item,
        deleting ? "DELETE" : "POST",
      );
      await catalog.refresh();
      if (deleting) {
        const omit = (fields: Fields) => {
          if (value) {
            if ((fields[name] || "").trim() !== value) return fields;
            if (
              scoped &&
              levels
                .slice(0, levels.indexOf(name))
                .some((k) => (fields[k] || "").trim() !== (branch[k] || ""))
            )
              return fields;
          }
          const next = mergeFields(fields, { [name]: "" });
          delete next[name];
          return next;
        };
        removed(omit);
        setBranch(omit);
      } else if (value && (name === "环境" || name === "基地")) {
        selectParent(name, value);
      }
      form?.reset();
    } catch (e) {
      setError(message(e));
      void catalog.refresh();
    } finally {
      setPending(false);
    }
  }
  function add(name?: string) {
    const scoped = !!name && levels.includes(name);
    const disabled = pending || (scoped && !catalog.project);
    const title = name ? "添加" + name + "候选值" : "新标签名";
    return (
      <form
        key={scoped ? path(name) : name}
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
          disabled={disabled}
          name="text"
          maxLength={name ? 80 : 32}
          aria-label={title}
          placeholder={
            scoped
              ? "输入新" + name
              : name
                ? "输入新候选值"
                : "输入标签名，例如产线"
          }
        />
        <Button variant="outline" disabled={disabled}>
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
          const env = initial.环境?.trim() || "";
          const site = initial.基地?.trim() || "";
          setBranch({
            环境: catalog.paths.some(([e]) => e === env) ? env : "",
            基地: catalog.paths.some(([e, b]) => e === env && b === site)
              ? site
              : "",
          });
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
          <DialogTitle className="flex items-center gap-3 pr-6">
            <span className="shrink-0">管理标签</span>
            <span
              className="truncate text-sm font-medium text-primary"
              title={projectName}
            >
              {projectName ? "项目 · " + projectName : "请先选择项目"}
            </span>
          </DialogTitle>
          <DialogDescription className="mt-1 leading-6">
            点选环境后管理基地，点选基地后管理车间。再次点击可取消选择。
          </DialogDescription>
        </DialogHeader>
        {(error || catalog.error) && (
          <div className="px-6">
            <Warning text={error || catalog.error} />
          </div>
        )}
        <div className="divide-y overflow-y-auto border-y bg-muted/30 px-6">
          {options.map(([name, items]) => (
            <div key={name} className="py-3">
              <div className="flex items-center gap-3">
                <strong className="break-all text-sm">{name}</strong>
                <span className="min-w-0 flex-1 break-all text-xs text-muted-foreground">
                  {levels.includes(name) ? path(name) : "所有项目共享"}
                </span>
                {name === "车间" ? (
                  <span className="text-xs text-muted-foreground">
                    上传时选填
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
              <div className="my-2 flex flex-wrap gap-2">
                {items.map((v) => (
                  <span className="chip" key={v}>
                    {name === "环境" || name === "基地" ? (
                      <button
                        type="button"
                        disabled={pending}
                        aria-pressed={branch[name] === v}
                        onClick={() =>
                          selectParent(name, branch[name] === v ? "" : v)
                        }
                      >
                        {branch[name] === v && (
                          <Check className="mr-1 inline size-3.5" />
                        )}
                        {v}
                      </button>
                    ) : (
                      v
                    )}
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
        <div className="flex flex-wrap items-center justify-end gap-4 px-6 pb-4">
          <div className="min-w-56 flex-1">{add()}</div>
          <DialogClose asChild>
            <Button disabled={pending}>完成</Button>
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
              {remove?.value && levels.includes(remove.name)
                ? "将移除「" +
                  path(remove.name) +
                  " / " +
                  remove.value +
                  "」" +
                  (remove.name === "车间" ? "" : "和其下级候选")
                : "将从所有项目移除「" +
                  remove?.name +
                  "」" +
                  (remove?.value
                    ? "中的「" + remove.value + "」"
                    : "和它的全部选项及下级候选")}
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
