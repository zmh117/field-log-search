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
from fastapi import APIRouter, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.routing import APIRoute
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import (
    archive,
    deletion,
    index,
    labels,
    ledger,
    projects,
    reclaim,
    settings as s,
    storage,
)
from .mcp_service import Filters, http_app, list_labels, list_projects, mcp

log = logging.getLogger("uvicorn.error")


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


def prepare_index():
    index.initialize()
    ledger.synchronize()
    ledger.restore_deliveries()
    index.restore_analysis()


def background(stop):
    # Only this worker changes pieces and the index. HTTP requests just persist
    # selections, so a slow import or segment merge cannot block the web UI.
    configured = ready = False
    dash_retry = clean_at = reclaim_at = import_at = 0
    while not stop.is_set():
        try:
            if deletion.resume():
                reclaim_at = 0
                continue
            now = time.monotonic()
            if not ready:
                if (
                    index.client.head("/" + index.INDEX, timeout=5).status_code == 200
                    and index.read_only()
                ):
                    stop.wait(2)
                    continue
                prepare_index()
                ready = True
            if not configured and now >= dash_retry:
                try:
                    dashboards()
                    configured = True
                except httpx.HTTPError:
                    dash_retry = now + 15
            if now >= clean_at:
                clean_at = now + 120
                ledger.cleanup()
            if now >= import_at:
                if ledger.work_one(can_start=storage.can_import):
                    continue
                import_at = now + 1
            if now >= reclaim_at:
                reclaim_at = now + 30
                reclaim.compact_ledger()
                reclaim.run()
        except deletion.BatchBusy:
            stop.wait(3)
        except Exception:
            log.exception("导入服务等待依赖恢复")
            stop.wait(3)
        stop.wait(0.5)


@asynccontextmanager
async def lifespan(app):
    s.setup()
    await asyncio.to_thread(archive.cleanup_inputs, startup=True)
    # The cleanup endpoints must also boot during a flood-stage write block.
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
app.mount("/mcp", http_app)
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


@app.get("/api/storage")
def storage_status():
    return {
        **storage.status(),
        "index_reclaim": reclaim.pending(),
        "usage": storage.project_usage(),
    }


@app.exception_handler(storage.InsufficientSpace)
async def disk_full(_, exc):
    return JSONResponse({"detail": str(exc)}, status_code=507)


@app.exception_handler(storage.StorageUnavailable)
async def disk_unavailable(_, exc):
    log.warning("读取磁盘容量失败 %s", exc.__cause__)
    return JSONResponse({"detail": str(exc)}, status_code=503)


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


class UploadRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def guarded(request):
            # FastAPI spools multipart files before resolving endpoint dependencies.
            await asyncio.to_thread(
                storage.check_upload, request.headers.get("content-length")
            )
            return await handle(request)

        return guarded


uploads = APIRouter(route_class=UploadRoute)


@uploads.post("/api/batches")
def preview(project: str = Form(...), files: list[UploadFile] = File(...)):
    return {"id": archive.preview(files, project)}


@app.get("/api/batches")
def history(before: str = "", limit: int = 50):
    with s.database() as db:
        return ledger.batch_page(db, before, max(1, min(limit, 100)))


class CleanupRequest(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=2000)
    cancel_pending: bool = False


def queue_cleanup(ids, *, file_id=None, cancel_pending=False):
    try:
        deletion.enqueue(ids, file_id=file_id, cancel_pending=cancel_pending)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except deletion.BatchBusy as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"queued": ids}


@app.get("/api/cleanup")
def cleanup_status():
    return deletion.status()


@app.post("/api/cleanup", status_code=202)
def cleanup_selected(req: CleanupRequest):
    return queue_cleanup(req.ids, cancel_pending=req.cancel_pending)


@app.delete("/api/batches/{bid}", status_code=202)
def delete_batch(bid: str, cancel_pending: bool = False):
    return queue_cleanup([bid], cancel_pending=cancel_pending)


@app.delete("/api/batches/{bid}/files/{fid}", status_code=202)
def delete_file(bid: str, fid: str, cancel_pending: bool = False):
    return queue_cleanup([bid], file_id=fid, cancel_pending=cancel_pending)


@app.get("/api/batches/{bid}")
def batch(bid: str):
    with s.database() as db:
        db.execute("BEGIN")
        row = db.execute(
            """SELECT b.id, b.created, b.project project_key, COALESCE(p.name, b.project) project,
               b.id IN (SELECT batch FROM cleanup_batches) deleting,
               b.id IN (SELECT batch FROM batch_deletions) deleting_all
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
                """SELECT *, id IN (SELECT file_id FROM file_deletions) deleting
                   FROM files WHERE batch=? ORDER BY rowid""",
                (bid,),
            )
        ]
    for f in files:
        f["tags"] = json.loads(f["tags"])
    return {
        **dict(row),
        "cleanup_phase": deletion.phase if row["deleting"] else None,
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


@uploads.post("/api/batches/{bid}/confirm")
def confirm(bid: str, items: list[Assignment]):
    with s.database() as db:
        db.execute("BEGIN IMMEDIATE")
        expected = {
            r[0]
            for r in db.execute(
                """SELECT id FROM files WHERE batch=? AND status='preview'
                   AND batch NOT IN (SELECT batch FROM cleanup_batches)""",
                (bid,),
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


@uploads.post("/api/batches/{bid}/retry")
def retry(bid: str, file_id: str | None = None):
    with s.database() as db:
        count = db.execute(
            """UPDATE files SET status='queued',error='' WHERE batch=? AND status='failed'
               AND batch NOT IN (SELECT batch FROM cleanup_batches)
               AND (? IS NULL OR id=?)""",
            (bid, file_id, file_id),
        ).rowcount
    return {"queued": count}


app.include_router(uploads)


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
