import { useEffect, useRef, useState } from "react";
import {
  ArrowUpRight,
  CalendarDays,
  FileText,
  LoaderCircle,
  RotateCcw,
  Search,
  SlidersHorizontal,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import {
  api,
  send,
  message,
  formatTime,
  type Fields,
  type Results,
  type Raw,
  type Cursor,
} from "@/lib/api";
import { useProjects } from "./projects";
import { useCatalog, Combo, FieldsForm, resetLocation } from "./labels";
import { Busy, Title, Warning } from "./shared";

const businessFields = {
  wo_code: "工单号",
  task_id: "任务 ID",
  actual_position: "表单位置",
  station: "工位",
};
const filters = {
  process: "进程",
  instance: "实例",
  batches: "上传批次",
  ...businessFields,
};
type Form = {
  q: string;
  since: string;
  until: string;
  filters: Fields;
  fields: Fields;
};
function start(params = new URLSearchParams()): Form {
  return {
    q: params.get("q") || "",
    since: "",
    until: "",
    filters: Object.fromEntries(
      ["project", ...Object.keys(filters)].map((k) => [k, params.get(k) || ""]),
    ),
    fields: {
      车间: params.get("shop") || "",
      文件标签: params.get("tags") || "",
    },
  };
}
function request(form: Form) {
  const { 车间: shop, 文件标签: tag, ...fields } = form.fields;
  const tags = Object.entries(fields)
    .filter(([, v]) => v.trim())
    .map(([k, v]) => k + "=" + v.trim());
  if (tag?.trim()) tags.push(tag.trim());
  const active: Record<string, string | string[]> = {};
  for (const [k, v] of Object.entries({ ...form.filters, shop }))
    if (v?.trim()) active[k] = v.trim();
  if (tags.length) active.tags = tags;
  return {
    terms: form.q.split(/\r?\n/).filter(Boolean),
    filters: active,
    since: form.since ? new Date(form.since).toISOString() : null,
    until: form.until ? new Date(form.until).toISOString() : null,
  };
}
export function Logs({ params }: { params: URLSearchParams }) {
  const [form, setForm] = useState<Form>(
    () => history.state?.search || start(params),
  );
  const projects = useProjects();
  const [data, setData] = useState<Results>();
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState("");
  const query = useRef(form);
  const catalog = useCatalog(form.filters.project.trim());
  async function run(next: Form, after: unknown[] | null = null) {
    setBusy(true);
    setError("");
    if (!after) {
      query.current = next;
      setData(undefined);
      history.replaceState({ search: next }, "");
    }
    try {
      const result = await send<Results>("search", { ...request(next), after });
      setData((prev) =>
        after && prev
          ? { ...result, hits: [...prev.hits, ...result.hits] }
          : result,
      );
    } catch (e) {
      setError(message(e));
    } finally {
      setBusy(false);
    }
  }
  useEffect(() => {
    void run(query.current);
  }, []);
  return (
    <>
      <Title
        action={
          <Button variant="outline" asChild>
            <a
              target="_blank"
              rel="noreferrer"
              href={
                "/discover?batch_id=" +
                encodeURIComponent(query.current.filters.batches || "")
              }
            >
              打开日志探索
              <ArrowUpRight />
            </a>
          </Button>
        }
      >
        查询日志
      </Title>
      <Card className="form-card">
        <form
          className="space-y-5"
          onSubmit={(e) => {
            e.preventDefault();
            void run(form);
          }}
        >
          <label className="field">
            <span>关键词</span>
            <Textarea
              id="query"
              rows={2}
              placeholder="批次号、错误码或 SQL 片段，每行一个关键词，匹配任一项"
              value={form.q}
              onChange={(e) => setForm({ ...form, q: e.target.value })}
            />
          </label>
          <FieldsForm
            catalog={catalog}
            values={form.fields}
            set={(fields) => setForm({ ...form, fields })}
            prefix="filter-"
            search
            extra={Object.entries(filters).map(([k, label]) => (
              <div className="field" key={k}>
                <label htmlFor={"f-" + k}>{label}</label>
                <Input
                  id={"f-" + k}
                  placeholder="不限"
                  value={form.filters[k] || ""}
                  onChange={(e) =>
                    setForm({
                      ...form,
                      filters: { ...form.filters, [k]: e.target.value },
                    })
                  }
                />
              </div>
            ))}
          >
            <div className="field">
              <label htmlFor="f-project">项目</label>
              <Combo
                id="f-project"
                label="项目"
                placeholder="全部项目"
                values={projects.rows.map((p) => p.name)}
                refresh={projects.refresh}
                value={form.filters.project}
                onChange={(project) =>
                  setForm({
                    ...form,
                    filters: { ...form.filters, project },
                    fields:
                      project === form.filters.project
                        ? form.fields
                        : resetLocation(form.fields),
                  })
                }
              />
            </div>
          </FieldsForm>
          <div className="flex flex-wrap items-end gap-4">
            <label className="field flex-auto">
              <span>
                <CalendarDays className="mr-2 inline size-4 text-muted-foreground" />
                正文起始时间
              </span>
              <Input
                type="datetime-local"
                value={form.since}
                onChange={(e) => setForm({ ...form, since: e.target.value })}
              />
            </label>
            <label className="field flex-auto">
              <span>正文截止时间</span>
              <Input
                type="datetime-local"
                value={form.until}
                onChange={(e) => setForm({ ...form, until: e.target.value })}
              />
            </label>
            <Button
              type="button"
              variant="outline"
              size="lg"
              disabled={busy}
              onClick={() => {
                const empty = start();
                setForm(empty);
                void run(empty);
              }}
            >
              <RotateCcw />
              重置
            </Button>
            <Button type="submit" size="lg" disabled={busy}>
              {busy ? <LoaderCircle className="animate-spin" /> : <Search />}
              查询日志
            </Button>
          </div>
        </form>
      </Card>
      <Warning text={error || projects.error || catalog.error} />
      {busy && !data && <Busy />}
      {data && (
        <Card className="form-card mt-6">
          <h2>
            <SlidersHorizontal />
            查询结果{" "}
            <Badge variant="secondary">{data.total.toLocaleString()} 条</Badge>
          </h2>
          {!data.hits.length && (
            <p className="empty">当前条件没有匹配记录，请调整筛选条件</p>
          )}
          {data.hits.map((h, i) => (
            <article className="min-w-0 space-y-2.5 border-t pt-5" key={i}>
              <div className="flex flex-wrap items-center gap-3 text-sm">
                {h.level && (
                  <Badge
                    className={
                      "status " +
                      (h.level === "ERROR"
                        ? "error"
                        : h.level === "WARN"
                          ? "wait"
                          : "info")
                    }
                  >
                    {h.level}
                  </Badge>
                )}
                <b className="break-all">{h.process}</b>
                <span className="break-all text-muted-foreground">
                  {[h.project, h.shop, h.instance].filter(Boolean).join(" · ")}
                </span>
                <time className="ml-auto text-xs text-muted-foreground">
                  {formatTime(h.event_time)}
                </time>
              </div>
              {(h.wo_code || h.task_id || h.actual_position || h.station || h.sub_type) && (
                <div className="flex flex-wrap gap-x-5 gap-y-1 text-sm">
                  {Object.entries({ ...businessFields, sub_type: "操作" }).map(([key, label]) => {
                    const value = h[key as keyof typeof businessFields | "sub_type"];
                    return value && (
                      <span key={key} className="break-all">
                        <span className="mr-2 text-muted-foreground">{label}</span>
                        {value}
                      </span>
                    );
                  })}
                </div>
              )}
              {!!h.tags?.length && (
                <div className="flex flex-wrap gap-1.5">
                  {h.tags.map((t) => (
                    <Badge
                      variant="secondary"
                      key={t}
                      className="break-all whitespace-normal"
                    >
                      {t}
                    </Badge>
                  ))}
                </div>
              )}
              <pre className="rounded-lg bg-muted p-4">{h.preview}</pre>
              <a
                className="inline-flex items-center gap-1.5 break-all text-sm text-primary hover:underline"
                href={"/?ref=" + encodeURIComponent(h.evidence)}
              >
                <FileText className="size-4" />
                {h.file} · 第 {h.line} 行<ArrowUpRight className="size-4" />
              </a>
            </article>
          ))}
          {data.next && data.hits.length < data.total && (
            <Button
              variant="outline"
              disabled={busy}
              onClick={() => run(query.current, data.next)}
            >
              {busy ? "正在加载…" : "下一页"}
            </Button>
          )}
        </Card>
      )}
    </>
  );
}
export function Evidence({ reference }: { reference: string }) {
  const [version, line] = reference.split("/");
  const [result, setResult] = useState<Raw>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(true);
  async function load(next?: Cursor) {
    setBusy(true);
    setError("");
    try {
      const path =
        "raw/" +
        encodeURIComponent(version) +
        "?line=" +
        (next?.line || Number(line) || 1) +
        (next ? "&offset=" + next.offset : "");
      const r = await api<Raw>(path);
      setResult((prev) =>
        next && prev ? { ...r, text: prev.text + r.text } : r,
      );
    } catch (e) {
      setError(message(e));
    } finally {
      setBusy(false);
    }
  }
  useEffect(() => {
    void load();
  }, []);
  return (
    <>
      <Title back="?page=search">原文证据</Title>
      <Card className="form-card">
        <h2>
          <FileText />
          分卷原文<Badge variant="secondary">第 {Number(line) || 1} 行起</Badge>
        </h2>
        <code className="break-all text-xs text-muted-foreground">
          {version} · {result?.encoding}
        </code>
        {busy && !result && <Busy />}
        {result && <pre className="rounded-lg bg-muted p-5">{result.text}</pre>}
        <Warning text={error} />
        {result?.next && (
          <Button
            variant="outline"
            disabled={busy}
            onClick={() => load(result.next!)}
          >
            继续读取
          </Button>
        )}
      </Card>
    </>
  );
}
