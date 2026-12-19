import { useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import {
  ArrowUpRight,
  CircleHelp,
  Compass,
  History,
  Search,
  UploadCloud,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover";
import { api } from "@/lib/api";
import { Upload } from "./upload";
import { HistoryList } from "./history";
import { BatchPage } from "./batch";
import { Logs, Evidence } from "./search";
import { Title } from "./shared";
import { StorageNotice, useStorage } from "./storage";
import logo from "./logo.svg";
import "./style.css";

const nav = [
  { page: "upload", label: "上传日志", icon: UploadCloud },
  { page: "history", label: "导入记录", icon: History },
  { page: "search", label: "查询日志", icon: Search },
];
function Header({ page }: { page: string }) {
  const [health, setHealth] = useState<boolean>();
  useEffect(() => {
    const check = () =>
      api("health")
        .then(() => setHealth(true))
        .catch(() => setHealth(false));
    void check();
    const timer = setInterval(check, 30000);
    return () => clearInterval(timer);
  }, []);
  return (
    <header className="topbar">
      <div className="wrap top-inner">
        <a className="brand" href="/">
          <img src={logo} alt="" width="34" height="34" />
          现场日志工作台
        </a>
        <nav aria-label="主导航">
          {nav.map(({ page: id, label, icon: Icon }) => (
            <a
              key={id}
              href={id === "upload" ? "/" : "?page=" + id}
              aria-current={id === page ? "page" : undefined}
            >
              <Icon />
              {label}
            </a>
          ))}
          <a href="/discover" target="_blank" rel="noreferrer">
            <Compass />
            日志探索
            <ArrowUpRight className="external" />
          </a>
        </nav>
        <div className="service">
          <span className="health" data-online={health}>
            <i />
            {health === undefined
              ? "检查连接"
              : health
                ? "检索服务在线"
                : "账本或检索异常"}
          </span>
          <Popover>
            <PopoverTrigger asChild>
              <Button size="icon-sm" variant="ghost" aria-label="使用帮助">
                <CircleHelp className="size-[18px]" />
              </Button>
            </PopoverTrigger>
            <PopoverContent align="end" className="w-80 text-sm leading-6">
              <h2>使用帮助</h2>
              <p>选择项目和文件后，可在预览中为不同目录或单个文件指定车间。</p>
              <p>
                在上传页管理团队共享的项目和标签。删除项目或标签后，历史日志仍可查询。
              </p>
              <p>
                从导入记录打开批次即可查询本批日志，点击查询结果的行号可查看原文。
              </p>
            </PopoverContent>
          </Popover>
        </div>
      </div>
    </header>
  );
}
function App() {
  const storage = useStorage();
  const url = new URLSearchParams(location.search);
  const [batch, setBatch] = useState<string>(history.state?.draft?.batch || "");
  const page = url.has("ref") ? "raw" : url.get("page") || "upload";
  const view = batch ? "detail" : page;
  useEffect(() => {
    const back = () => setBatch(history.state?.draft?.batch || "");
    window.addEventListener("popstate", back);
    return () => window.removeEventListener("popstate", back);
  }, []);
  return (
    <>
      <Header
        page={
          view === "raw"
            ? "search"
            : view === "detail"
              ? batch
                ? "upload"
                : "history"
              : view
        }
      />
      <main className="wrap">
        <StorageNotice storage={storage} history={view === "history"} />
        {view === "history" ? (
          <>
            <Title>导入记录</Title>
            <HistoryList paused={storage.paused} refreshStorage={storage.refresh} />
          </>
        ) : view === "detail" ? (
          <BatchPage
            storage={storage}
            key={batch || url.get("batch")}
            id={batch || url.get("batch") || ""}
            initial={history.state?.draft?.fields || {}}
          />
        ) : view === "search" ? (
          <Logs params={url} />
        ) : view === "raw" ? (
          <Evidence reference={url.get("ref") || ""} />
        ) : (
          <Upload
            storage={storage}
            preview={(id, fields) => {
              history.pushState(
                { draft: { batch: id, fields } },
                "",
                "?page=detail&batch=" + id,
              );
              setBatch(id);
              window.scrollTo(0, 0);
            }}
          />
        )}
      </main>
    </>
  );
}
createRoot(document.getElementById("root")!).render(<App />);
