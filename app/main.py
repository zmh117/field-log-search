import asyncio
import json
import logging
import os
import threading
import time
from collections import Counter
from contextlib import asynccontextmanager
from urllib.parse import quote

import httpx
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, Field

from . import archive, index, labels, ledger, settings as s, source

mcp = FastMCP(
    "现场证据",
    stateless_http=True,
    json_response=True,
    streamable_http_path="/",
    instructions="先用 search_logs 获取短片段；read_log 按指定分卷版本回读原文。代码查询要求 SVN 修订号。",
)
log = logging.getLogger("uvicorn.error")


@mcp.tool()
async def search_logs(
    terms: list[str],
    filters: dict[str, str | list[str]] | None = None,
    limit: int = 15,
    after: list | None = None,
    since: str | None = None,
    until: str | None = None,
) -> dict:
    """查字面关键词（任一命中）。筛选字段有 project/shop/tags/batches/process/instance/file/level。
    shop 传车间名，tags 可传单个标签或全部须匹配的列表，如 ["环境=生产", "基地=深圳"]。
    """
    return await asyncio.to_thread(
        index.search, terms, filters, limit, after, since, until
    )


@mcp.tool()
async def read_log(
    version: str, line: int = 1, count: int = 20, offset: int | None = None
) -> dict:
    """按不变的分卷版本和行号读原文。下一页使用返回的 next。"""
    return await asyncio.to_thread(ledger.read_raw, version, line, count, offset)


@mcp.tool()
def list_projects() -> dict:
    """列出项目、共享车间候选及可选 SVN 代码源名称。"""
    with s.database() as db:
        shops = [
            row[0]
            for row in db.execute(
                "SELECT value FROM label_choices WHERE name=? ORDER BY value",
                (labels.SHOP,),
            )
        ]
    return {
        name: {"workshops": shops, "sources": list(v.get("sources", {}))}
        for name, v in s.projects().items()
    }


@mcp.tool()
def list_labels() -> dict:
    """列出当前共享标签和候选值。历史日志仍可按已删除的值查询。"""
    with s.database() as db:
        return labels.catalog(db)


@mcp.tool()
async def search_code(
    project: str,
    revision: str,
    term: str,
    source_name: str = "",
    directory: str = ".",
    extension: str = "",
    regex: bool = False,
    builds: bool = False,
    names_only: bool = False,
) -> dict:
    """在指定 SVN 修订中搜代码；names_only=true 按文件路径片段查找候选。"""
    return await asyncio.to_thread(
        source.search_code,
        project,
        revision,
        term,
        source_name,
        directory,
        extension,
        regex,
        builds,
        names_only,
    )


@mcp.tool()
async def read_code(
    project: str,
    revision: str,
    path: str,
    source_name: str = "",
    line: int = 1,
    count: int = 30,
    offset: int = 0,
) -> dict:
    """读取特定 SVN 修订和路径的源码片段。"""
    return await asyncio.to_thread(
        source.read_code, project, revision, path, source_name, line, count, offset
    )


def dashboards():
    base = os.environ.get("DASH_URL")
    if not base:
        return
    url = base + "/api/saved_objects/index-pattern/field-logs"
    response = httpx.get(url, timeout=6)
    if response.status_code == 200:
        return
    fmt = {
        "evidence": {
            "id": "url",
            "params": {
                "urlTemplate": "/?ref={{rawValue}}",
                "labelTemplate": "查看原文",
            },
        }
    }
    attrs = {"title": index.ALIAS, "fieldFormatMap": json.dumps(fmt)}
    res = httpx.post(
        url, headers={"osd-xsrf": "setup"}, json={"attributes": attrs}, timeout=10
    )
    if res.status_code != 409:
        res.raise_for_status()


def background(stop):
    ready = False
    configured = False
    dash_retry = clean_at = 0
    while not stop.is_set():
        try:
            if not ready:
                index.initialize()
                ready = True
            if not configured and time.monotonic() >= dash_retry:
                try:
                    dashboards()
                    configured = True
                except httpx.HTTPError:
                    dash_retry = time.monotonic() + 15
            if time.monotonic() >= clean_at:
                ledger.cleanup()
                clean_at = time.monotonic() + 120
            if ledger.work_one():
                continue
        except Exception:
            log.exception("导入服务等待依赖恢复")
            ready = False
            stop.wait(3)
        stop.wait(0.5)


@asynccontextmanager
async def lifespan(app):
    s.setup()
    stop = threading.Event()
    worker = threading.Thread(target=background, args=(stop,), daemon=True)
    worker.start()
    async with mcp.session_manager.run():
        try:
            yield
        finally:
            stop.set()
            await asyncio.to_thread(worker.join, 10)


app = FastAPI(title="现场日志", lifespan=lifespan)
app.mount("/mcp", mcp.streamable_http_app())
UI = s.ROOT / "frontend" / "dist"
app.mount("/static", StaticFiles(directory=UI, check_dir=False), name="static")


@app.exception_handler(ValueError)
async def invalid(_, exc):
    return JSONResponse({"detail": str(exc)}, status_code=400)


@app.exception_handler(LookupError)
async def gone(_, exc):
    return JSONResponse({"detail": str(exc)}, status_code=410)


@app.exception_handler(httpx.HTTPError)
async def dependency(_, exc):
    log.warning("OpenSearch 请求失败 %s", type(exc).__name__)
    return JSONResponse({"detail": "检索服务暂时不可用或查询参数无效"}, status_code=503)


@app.get("/")
def home():
    return FileResponse(UI / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/api/health")
def health():
    index.request("GET", "/_cluster/health")
    return {"status": "ok"}


@app.get("/api/projects")
def projects():
    return list_projects()


@app.get("/api/labels")
def label_options():
    return list_labels()


class LabelEdit(BaseModel):
    name: str
    value: str | None = None


@app.post("/api/labels")
def add_label(item: LabelEdit):
    with s.database() as db:
        labels.edit(db, item.name, item.value, remove=False)
        return labels.catalog(db)


@app.delete("/api/labels")
def remove_label(item: LabelEdit):
    with s.database() as db:
        labels.edit(db, item.name, item.value, remove=True)
        return labels.catalog(db)


@app.post("/api/batches")
def preview(project: str = Form(...), files: list[UploadFile] = File(...)):
    return {"id": archive.preview(files, project)}


@app.get("/api/batches")
def history(before: str = "", limit: int = 50):
    # Page before joining files. A concurrent upload cannot shift older pages.
    where = ""
    args = []
    if before:
        where = "WHERE (created, id) < (SELECT created, id FROM batches WHERE id=?)"
        args.append(before)
    args.append(max(1, min(limit, 100)))
    with s.database() as db:
        rows = db.execute(
            f"""
          SELECT b.*, count(f.id) files, SUM(f.status='done') done,
                 SUM(f.status IN ('failed','rejected')) failed,
                 SUM(f.status='preview') pending
          FROM (SELECT * FROM batches {where} ORDER BY created DESC, id DESC LIMIT ?) b
          LEFT JOIN files f ON f.batch=b.id
          GROUP BY b.id ORDER BY b.created DESC, b.id DESC""",
            args,
        )
        return [dict(r) for r in rows]


@app.get("/api/batches/{bid}")
def batch(bid: str):
    with s.database() as db:
        row = db.execute("SELECT * FROM batches WHERE id=?", (bid,)).fetchone()
        if not row:
            raise HTTPException(404, "批次不存在")
        files = [
            dict(f)
            for f in db.execute(
                "SELECT * FROM files WHERE batch=? ORDER BY rowid", (bid,)
            )
        ]
    for f in files:
        f["tags"] = json.loads(f["tags"])
    return {
        **dict(row),
        "files": files,
        "summary": dict(Counter(f["kind"] or f["status"] for f in files)),
    }


class Assignment(BaseModel):
    id: str
    shop: str
    labels: dict[str, str] = Field(default_factory=dict, max_length=25)
    tags: list[str] = Field(default_factory=list, max_length=25)
    source_hint: str = Field(default="", max_length=250)


@app.post("/api/batches/{bid}/confirm")
def confirm(bid: str, items: list[Assignment]):
    with s.database() as db:
        db.execute("BEGIN IMMEDIATE")
        expected = {
            r[0]
            for r in db.execute(
                "SELECT id FROM files WHERE batch=? AND status='preview'", (bid,)
            )
        }
        if (
            not expected
            or {i.id for i in items} != expected
            or len(items) != len(expected)
        ):
            raise ValueError("预览内容已变化，请刷新批次")
        groups = {r[0] for r in db.execute("SELECT name FROM label_groups")}
        choices = set()
        for item in items:
            shop, tags, pairs = labels.prepare(item, groups)
            choices.update(pairs)
            db.execute(
                """UPDATE files SET shop=?,tags=?,source_hint=?,status='queued'
                 WHERE id=? AND batch=? AND status='preview'""",
                (
                    shop,
                    json.dumps(tags, ensure_ascii=False),
                    item.source_hint.strip(),
                    item.id,
                    bid,
                ),
            )
        labels.remember(db, choices)
    return {"queued": len(items)}


@app.post("/api/batches/{bid}/retry")
def retry(bid: str, file_id: str | None = None):
    with s.database() as db:
        count = db.execute(
            """UPDATE files SET status='queued',error='' WHERE batch=? AND status='failed'
               AND (? IS NULL OR id=?)""",
            (bid, file_id, file_id),
        ).rowcount
    return {"queued": count}


class Query(BaseModel):
    terms: list[str] = Field(default_factory=list)
    filters: dict[str, str | list[str]] = Field(default_factory=dict)
    limit: int = 20
    after: list | None = None
    since: str | None = None
    until: str | None = None


@app.post("/api/search")
def search(q: Query):
    return index.search(**q.model_dump())


@app.get("/api/raw/{version}")
def raw(version: str, line: int = 1, count: int = 30, offset: int | None = None):
    return ledger.read_raw(version, line, count, offset)


@app.get("/discover")
def discover(batch_id: str = ""):
    if batch_id and (
        len(batch_id) != 32 or not all(c in "0123456789abcdef" for c in batch_id)
    ):
        raise ValueError("批次标识无效")
    query = f'batches:"{batch_id}"' if batch_id else ""
    state = (
        "(columns:!(event_time,shop,file,preview,evidence),index:field-logs,query:(language:kuery,query:'"
        + query
        + "'))"
    )
    return RedirectResponse("/dashboards/app/discover#/?_a=" + quote(state, safe=""))
