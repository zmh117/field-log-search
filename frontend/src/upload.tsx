import { useEffect, useRef, useState } from "react";
import {
  ArrowRight,
  CirclePause,
  FileArchive,
  FileText,
  Files,
  Info,
  LoaderCircle,
  Plus,
  Tags,
  X,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { api, fileSize, type Fields } from "@/lib/api";
import { FieldsForm, ManageLabels, resetLocation, useCatalog } from "./labels";
import { ManageProjects, useProjects } from "./projects";
import { HistoryList } from "./history";
import { Warning, Steps, Title } from "./shared";
import type { StorageStatus } from "./storage";
import art from "./upload.svg";

type Props = {
  preview: (id: string, fields: Fields) => void;
  storage: StorageStatus;
};
export function Upload({ preview, storage }: Props) {
  const projects = useProjects();
  const active = projects.rows.filter((p) => !p.deleted);
  const project = projects.selected;
  const [fields, setFields] = useState<Fields>({});
  const [files, setFiles] = useState<File[]>([]);
  const [drag, setDrag] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const input = useRef<HTMLInputElement>(null);
  const catalog = useCatalog(project || undefined);
  const paused = storage.paused && storage.state !== undefined;
  useEffect(() => {
    setFields(resetLocation);
  }, [project]);
  function add(files: FileList | null) {
    if (!files?.length || busy || paused) return;
    setError("");
    setFiles((old) => [...old, ...Array.from(files)]);
  }
  async function submit() {
    if (storage.paused || busy) return;
    if (!files.length) {
      input.current?.click();
      return;
    }
    setBusy(true);
    setError("");
    const form = new FormData();
    form.append("project", project);
    files.forEach((file) => form.append("files", file));
    try {
      const batch = await api<{ id: string }>("batches", {
        method: "POST",
        body: form,
      });
      preview(batch.id, fields);
    } catch (e) {
      setError(await storage.submissionError(e));
      setBusy(false);
    }
  }
  return (
    <>
      <Title action={<Steps step={0} />}>上传日志</Title>
      <Card className="upload-card">
        <div className="upload-columns">
          <section className="file-panel">
            <div className="section-line">
              <h2>
                <Files />
                日志文件
              </h2>
              {files.length > 0 && (
                <Button
                  variant="ghost"
                  size="sm"
                  className="text-primary"
                  disabled={busy || paused}
                  onClick={() => input.current?.click()}
                >
                  <Plus />
                  继续添加
                </Button>
              )}
            </div>
            <div
              className="file-area"
              data-drag={drag && !paused}
              onDragOver={(e) => {
                e.preventDefault();
                setDrag(true);
              }}
              onDragLeave={(e) => {
                if (!e.currentTarget.contains(e.relatedTarget as Node))
                  setDrag(false);
              }}
              onDrop={(e) => {
                e.preventDefault();
                setDrag(false);
                add(e.dataTransfer.files);
              }}
            >
              <input
                ref={input}
                type="file"
                id="files"
                hidden
                disabled={busy || paused}
                multiple
                accept=".log,.zip,.tar,.tar.gz,.tgz"
                onChange={(e) => {
                  add(e.target.files);
                  e.target.value = "";
                }}
              />
              {!files.length ? (
                <button
                  className="drop-zone"
                  type="button"
                  disabled={busy || paused}
                  onClick={() => input.current?.click()}
                >
                  {paused ? (
                    <>
                      <CirclePause className="mb-3 size-12 text-destructive" />
                      <strong className="text-destructive">已暂停上传</strong>
                      <small>磁盘容量检查通过后可继续选择文件</small>
                    </>
                  ) : (
                    <>
                      <img src={art} width="155" height="105" alt="" />
                      <strong>
                        拖拽文件到此处，或<span>点击选择</span>
                      </strong>
                      <small>支持 .log、.zip、.tar、.tar.gz、.tgz</small>
                      <small>可多选，自动解压嵌套压缩包</small>
                    </>
                  )}
                </button>
              ) : (
                <div className="selected-files">
                  {files.map((file, i) => (
                    <div className="file-row" key={i}>
                      {/\.log$/i.test(file.name) ? (
                        <FileText />
                      ) : (
                        <FileArchive />
                      )}
                      <div className="min-w-0 flex-1">
                        <div className="truncate font-medium" title={file.name}>
                          {file.name}
                        </div>
                        <div className="mt-1 text-xs text-muted-foreground">
                          {fileSize(file.size)}
                        </div>
                      </div>
                      <Button
                        variant="ghost"
                        size="icon-sm"
                        aria-label={"移除" + file.name}
                        disabled={busy}
                        onClick={() =>
                          setFiles(files.filter((_, index) => index !== i))
                        }
                      >
                        <X />
                      </Button>
                    </div>
                  ))}
                </div>
              )}
            </div>
            {files.length > 0 && (
              <div className="mt-1 flex items-center justify-between text-xs text-muted-foreground">
                共 {files.length} 个文件 ·{" "}
                {fileSize(files.reduce((n, f) => n + f.size, 0))}
                <Button
                  variant="ghost"
                  size="sm"
                  disabled={busy}
                  onClick={() => setFiles([])}
                >
                  清空
                </Button>
              </div>
            )}
          </section>
          <section>
            <div className="section-line flex-wrap">
              <h2>
                <Tags />
                归属与标签
              </h2>
              <div className="ml-auto flex items-center gap-3 max-[440px]:[&_svg]:hidden">
                <ManageProjects projects={projects} disabled={busy} />
                <ManageLabels
                  key={project}
                  catalog={catalog}
                  projectName={
                    active.find((p) => p.project_key === project)?.name
                  }
                  initial={fields}
                  removed={setFields}
                />
              </div>
            </div>
            <FieldsForm
              catalog={catalog}
              prefix="upload-"
              values={fields}
              set={setFields}
            >
              <div className="field">
                <label htmlFor="project">
                  项目 <span className="text-destructive">*</span>
                </label>
                <Select
                  value={project}
                  onValueChange={projects.select}
                  onOpenChange={(open) => {
                    if (open) void projects.refresh();
                  }}
                  disabled={busy}
                >
                  <SelectTrigger
                    id="project"
                    aria-label="项目"
                    className="w-full"
                  >
                    <SelectValue
                      placeholder={active.length ? "选择项目" : "请先新建项目"}
                    />
                  </SelectTrigger>
                  <SelectContent>
                    {active.map((p) => (
                      <SelectItem key={p.project_key} value={p.project_key}>
                        {p.name}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
            </FieldsForm>
          </section>
        </div>
        <Warning text={error || projects.error || catalog.error} />
        <div className="upload-footer">
          <p>
            <Info />
            {paused
              ? "上传暂停期间仍可查询和删除日志"
              : "只需选择项目，其他信息均可留空"}
          </p>
          <Button
            id="preview-btn"
            size="lg"
            className="action"
            onClick={submit}
            disabled={busy || !project || storage.paused}
          >
            {busy ? (
              <>
                <LoaderCircle className="animate-spin" />
                正在上传并解包…
              </>
            ) : paused ? (
              <>
                <CirclePause />
                已暂停上传
              </>
            ) : (
              <>
                上传并预览
                <ArrowRight />
              </>
            )}
          </Button>
        </div>
      </Card>
      <HistoryList
        paused={storage.paused}
        recent
        refreshStorage={storage.refresh}
        projectNames={
          new Map(projects.rows.map((p) => [p.project_key, p.name]))
        }
      />
    </>
  );
}
