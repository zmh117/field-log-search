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

from . import archive, index, labels, ledger, projects, settings as s, source

mcp = FastMCP(
    "现场证据",
    stateless_http=True,
    json_response=True,
    streamable_http_path="/",
    instructions=(
        "先用 list_import_batches、list_labels 确认范围，调用 get_log_overview 看时间和错误分布。"
        "get_log_anomalies 合并重复报错，aggregate_logs 分组统计，search_logs 定位，get_log_timeline 串联进程，"
        "get_log_context 查看相邻记录，read_log 按版本回读原文。代码查询要求 SVN 修订号。"
        "检索筛选字段 project/shop/tags/batches/process/instance/file/level/tid/source_path。"
        "MES 精确筛选和聚合支持 wo_code（工单号）、task_id、sub_type、actual_position、tag_id、station、lock_station、"
        "var_id、tag_code、rw_error_code、read_error、error_code、err_code、value_state、event、source_line、error_type、log_template。"
        "筛选值传字符串。只匹配记录内明确出现的字段。任务和控件时间线可带 include_related=true 查看同线程后续事件。"
        "车间用 shop，批次编号用 batches，process 列表取任一。tags 列表要求同一次文件交付全部匹配。"
        "如用官方 SearchIndexTool 组合筛选批次与标签，须在同一个 nested 查询下匹配 deliveries.batch 和 deliveries.tags。"
    ),
)
log = logging.getLogger("uvicorn.error")
Filters = dict[str, str | list[str]]


@mcp.tool()
async def search_logs(
    terms: list[str],
    filters: Filters | None = None,
    limit: int = 15,
    after: list | None = None,
    since: str | None = None,
    until: str | None = None,
) -> dict:
    """查字面关键词（任一命中），空数组只筛选。shop 传车间名，tags 传字符串或列表，如 ["环境=生产","基地=深圳"]。
    每条结果展示一份匹配交付的 batch_id 和 tags。next 传给 after 翻页。
    """
    return await asyncio.to_thread(
        index.search, terms, filters, limit, after, since, until
    )


@mcp.tool()
async def list_import_batches(
    project: str = "",
    shop: str = "",
    tags: list[str] | str | None = None,
    before: str = "",
    limit: int = 10,
) -> dict:
    """按上传时间倒序列批次、整批进度和每批最多三组匹配的标签样例。筛选项须同一文件满足。
    next 传给 before。批次历史包含待确认、失败及原文已过期的批次，实时可查数量用 get_log_overview。
    """
    return await asyncio.to_thread(
        ledger.list_batches, project, shop, tags, before, limit
    )


@mcp.tool()
async def get_log_overview(
    filters: Filters | None = None,
    terms: list[str] | None = None,
    since: str | None = None,
    until: str | None = None,
) -> dict:
    """按 search_logs 条件统计可查记录数、正文时间范围、无时间记录、级别和前十进程。
    errors 统计 ERROR、FATAL、CRITICAL。时间范围传带时区的 ISO 8601。不会返回日志正文。
    """
    return await asyncio.to_thread(index.overview, terms or [], filters, since, until)


@mcp.tool()
async def get_log_anomalies(
    filters: Filters | None = None,
    terms: list[str] | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = 20,
    rare_first: bool = False,
) -> dict:
    """按打印位置、级别、模板汇总 ERROR/FATAL/CRITICAL，含样例 evidence（版本/行号）、首末时间。
    同分卷同线程原文行相邻才合为一段。runs 是连续段数，max_run 是最长段记录数。rare_first 优先低频。
    最多返回 25 组，最多分析 20000 条。truncated 时缩小时间或来源范围。业务返回码另用 aggregate_logs。
    """
    return await asyncio.to_thread(
        index.anomalies, terms or [], filters, since, until, limit, rare_first
    )


@mcp.tool()
async def aggregate_logs(
    group_by: str,
    filters: Filters | None = None,
    terms: list[str] | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = 10,
) -> dict:
    """按 search_logs 条件分组，最多 25 组。车间用 shop。支持 project/process/instance/level/tid/file/source_path/batches/tags 或 tag:环境 等标签名。
    也可按 wo_code（工单号）、task_id、actual_position、sub_type、station、source_line 等字段分组。
    error_type 和 log_template 限错误级别。返回码按 rw_error_code、error_code、read_error 分组，value_state 区分 empty/missing/present。
    每组按不同日志记录计数，同一记录可属于多个标签或批次。
    """
    return await asyncio.to_thread(
        index.aggregate, group_by, terms or [], filters, since, until, limit
    )


@mcp.tool()
async def get_log_context(
    version: str, line: int, before: int = 3, after: int = 3
) -> dict:
    """用搜索返回的 version 和 line 查看同一分卷版本的相邻完整记录位置及短预览。前后各最多 10 条。
    focus 表示目标记录，truncated 为真时用 read_log 从该条的 line 继续读原文。
    """
    return await asyncio.to_thread(ledger.context, version, line, before, after)


@mcp.tool()
async def get_log_timeline(
    filters: Filters | None = None,
    terms: list[str] | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = 20,
    after: list | None = None,
    include_related: bool = False,
) -> dict:
    """按正文时间升序串联进程。与 search_logs 共用筛选，process 可传多个进程，排除没有时间的记录。
    since/until 传带时区的 ISO 8601，next 原样传回 after。相同时间只保证稳定顺序。
    可按 wo_code、task_id、actual_position、station、tag_id 等筛选。include_related 返回精简字段，命令请求附带同分卷同线程 30 秒内的相关事件。
    related 是上下文，不计入直接命中数。遇到下一命令、不同对象或返回即停止。每页至多 10 条命中，每条至多 10 组关联事件。
    """
    return await asyncio.to_thread(
        index.search,
        terms or [],
        filters,
        limit,
        after,
        since,
        until,
        timeline=True,
        include_related=include_related,
    )


@mcp.tool()
async def read_log(
    version: str, line: int = 1, count: int = 20, offset: int | None = None
) -> dict:
    """按不变的分卷版本和行号读原文。下一页使用返回的 next。"""
    return await asyncio.to_thread(ledger.read_raw, version, line, count, offset)


@mcp.tool()
def list_projects(include_deleted: bool = False) -> dict:
    """列出项目、固定标识、共享车间和 SVN 代码源。查历史可设 include_deleted=true。"""
    with s.database() as db:
        return projects.catalog(db, include_deleted)


@mcp.tool()
def list_labels(project: str = "", environment: str = "", base: str = "") -> dict:
    """按项目、环境、基地依次缩小候选范围。未指定的上级不限。检索时用 tags 中的 环境=值、基地=值 和 shop。"""
    with s.database() as db:
        return labels.catalog(db, projects.resolve(db, project), environment, base)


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
    configured = False
    dash_retry = clean_at = 0
    while not stop.is_set():
        try:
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
            stop.wait(3)
        stop.wait(0.5)


@asynccontextmanager
async def lifespan(app):
    s.setup()
    # Do not serve partial tag counts or advertise readiness during index recovery.
    await asyncio.to_thread(index.initialize)
    await asyncio.to_thread(ledger.synchronize)
    await asyncio.to_thread(archive.cleanup_inputs, startup=True)
    await asyncio.to_thread(ledger.restore_deliveries)
    await asyncio.to_thread(index.restore_analysis)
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
def project_options(include_deleted: bool = False):
    return list_projects(include_deleted)


class NewProject(BaseModel):
    name: str


class ProjectRef(NewProject):
    project_key: str


class ProjectRename(ProjectRef):
    new_name: str


@app.post("/api/projects")
def create_project(item: NewProject):
    with s.database() as db:
        projects.create(db, item.name)
        return projects.catalog(db, include_deleted=True)


@app.patch("/api/projects")
def rename_project(item: ProjectRename):
    with s.database() as db:
        projects.update(db, item.project_key, item.name, new_name=item.new_name)
        return projects.catalog(db, include_deleted=True)


@app.delete("/api/projects")
def delete_project(item: ProjectRef):
    with s.database() as db:
        projects.update(db, item.project_key, item.name, deleted=True)
        return projects.catalog(db, include_deleted=True)


@app.post("/api/projects/restore")
def restore_project(item: ProjectRef):
    with s.database() as db:
        projects.update(db, item.project_key, item.name, deleted=False)
        return projects.catalog(db, include_deleted=True)


@app.get("/api/labels")
def label_options(project: str = "", environment: str = "", base: str = ""):
    return list_labels(project, environment, base)


@app.get("/api/label-catalog")
def label_catalog(project: str = ""):
    """Fetch one snapshot for all file editors in a batch."""
    with s.database() as db:
        db.execute("BEGIN")
        key = projects.resolve(db, project)
        return {"groups": labels.groups(db), "paths": labels.paths(db, key)}


class LabelEdit(BaseModel):
    name: str
    value: str | None = None
    project: str = ""
    environment: str = ""
    base: str = ""


def edit_label(item, *, remove):
    with s.database() as db:
        db.execute("BEGIN IMMEDIATE")
        project = (
            projects.resolve(db, item.project, active=True) if item.project else ""
        )
        labels.edit(
            db,
            item.name,
            item.value,
            remove=remove,
            project=project,
            environment=item.environment,
            base=item.base,
        )
        return labels.catalog(db, project, item.environment, item.base)


@app.post("/api/labels")
def add_label(item: LabelEdit):
    return edit_label(item, remove=False)


@app.delete("/api/labels")
def remove_label(item: LabelEdit):
    return edit_label(item, remove=True)


@app.post("/api/batches")
def preview(project: str = Form(...), files: list[UploadFile] = File(...)):
    return {"id": archive.preview(files, project)}


@app.get("/api/batches")
def history(before: str = "", limit: int = 50):
    with s.database() as db:
        return ledger.batch_page(db, before, max(1, min(limit, 100)))


@app.get("/api/batches/{bid}")
def batch(bid: str):
    with s.database() as db:
        row = db.execute(
            """SELECT b.id, b.created, b.project project_key, COALESCE(p.name, b.project) project
               FROM batches b LEFT JOIN projects p ON p.project_key=b.project
               WHERE b.id=?""",
            (bid,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "批次不存在")
        reused = db.execute(
            """SELECT count(DISTINCT a.pack_id) FROM files f
               JOIN archive_inputs a ON a.file_id=f.id WHERE f.batch=?""",
            (bid,),
        ).fetchone()[0]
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
        "reused_archives": reused,
        "files": files,
        "summary": dict(Counter(f["kind"] or f["status"] for f in files)),
    }


class Assignment(BaseModel):
    id: str
    shop: str | None = None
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
        project = db.execute(
            "SELECT project FROM batches WHERE id=?", (bid,)
        ).fetchone()
        key = projects.resolve(db, project["project"], active=True)
        groups = {r[0] for r in db.execute("SELECT name FROM label_groups")}
        for item in items:
            shop, tags, fields = labels.prepare(item, groups)
            labels.remember(db, key, fields)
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
    filters: Filters = Field(default_factory=dict)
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
