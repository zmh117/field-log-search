import hashlib
import json
import re
import shutil
import stat
import tarfile
import tempfile
import zipfile
import zlib
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from functools import partial
from pathlib import PurePosixPath

from pydantic import BaseModel, ByteSize, NonNegativeInt, PositiveInt

from . import log_files, log_names, projects, settings as s, storage


ARCHIVES = (".zip", ".tar", ".tar.gz", ".tgz")
TIME_IN_PATH = re.compile(
    r"(?<![0-9])(?:[01][0-9]|2[0-3]):[0-5][0-9](?::[0-5][0-9])?(?![0-9])"
)


class BatchLimit(ValueError):
    """A shared batch budget has been exhausted, including all nested archives."""


def check_expansion(size):
    if size > s.MAX_EXPANDED:
        limit = ByteSize(s.MAX_EXPANDED).human_readable(separator=" ")
        raise BatchLimit(f"归档累计展开大小超过批次限制（{limit}），请拆包后分批上传")


def safe_name(name):
    name = name.replace("\\", "/")
    path = PurePosixPath(name)
    # Ignore colons inside clock times only for validation. Keep the original
    # timestamp for display and source matching, and reject drive/stream syntax.
    if (
        path.is_absolute()
        or ".." in path.parts
        or "\x00" in name
        or (":" in name and ":" in TIME_IN_PATH.sub("", name))
    ):
        raise ValueError(f"归档含越界路径或非法文件名 {name[:200]!r}")
    return str(path)


def members(name, stream):
    """Yield each safe relative name, declared size and opener while its archive is open."""
    if name.lower().endswith(".zip"):
        with zipfile.ZipFile(stream) as archive:
            if len(archive.infolist()) > s.MAX_FILES:
                raise BatchLimit("批次包含过多条目")
            for item in archive.infolist():
                mode = stat.S_IFMT(item.external_attr >> 16)
                if mode not in (0, stat.S_IFREG, stat.S_IFDIR):
                    raise ValueError(f"归档包含链接或特殊文件 {item.filename[:200]!r}")
                opener = (
                    None
                    if item.is_dir() or mode == stat.S_IFDIR
                    else partial(archive.open, item)
                )
                # ZipInfo.filename may already have been truncated at a NUL.
                yield safe_name(item.orig_filename), item.file_size, opener
    else:
        with tarfile.open(fileobj=stream, mode="r|*") as archive:
            for item in archive:
                if not (item.isfile() or item.isdir()):
                    raise ValueError(f"归档包含链接或特殊文件 {item.name[:200]!r}")
                opener = partial(archive.extractfile, item) if item.isfile() else None
                yield safe_name(item.name), item.size, opener


# Bump when the reader's interpretation or path/type checks change.
RULES = 2
ARCHIVE_ERRORS = (
    ValueError,
    OSError,
    EOFError,
    zipfile.BadZipFile,
    tarfile.TarError,
    zlib.error,
    RuntimeError,
)


@dataclass
class Entry:
    path: str
    size: int = 0
    digest: str = ""
    error: str = ""
    id: str = field(default_factory=s.uid)
    instance: str = ""


class Manifest(BaseModel):
    # Relative to this archive. Repeated names are distinct positions.
    logs: list[tuple[str, NonNegativeInt, str]]
    entries: PositiveInt
    declared: NonNegativeInt
    expanded: NonNegativeInt
    largest: NonNegativeInt
    levels: PositiveInt


def checksum(key, payload):
    return hashlib.sha256((json.dumps(key) + payload).encode()).hexdigest()


def load_manifest(db, key):
    row = db.execute(
        """SELECT payload,checksum FROM archive_manifests
           WHERE project=? AND format=? AND size=? AND digest=? AND rules=? AND created>=?""",
        (*key, s.now().timestamp() - s.KEEP * 86400),
    ).fetchone()
    if not row:
        return None
    payload, expected = row
    if not isinstance(payload, str) or checksum(key, payload) != expected:
        return None
    try:
        m = Manifest.model_validate_json(payload, strict=True)
        if not m.logs or len(m.logs) > m.entries or m.expanded > m.declared:
            return None
        if sum(length for _, length, _ in m.logs) > m.expanded:
            return None
        for path, length, sha in m.logs:
            if (
                safe_name(path) != path
                or not path.lower().endswith(".log")
                or length > m.largest
                or not re.fullmatch("[0-9a-f]{64}", sha)
            ):
                return None
        return m
    except ValueError:
        return None


def store_manifests(db, candidates, created):
    db.executemany(
        """INSERT OR REPLACE INTO archive_manifests
           (project,format,size,digest,rules,payload,checksum,created)
           VALUES(?,?,?,?,?,?,?,?)""",
        (
            (*key, payload, checksum(key, payload), created)
            for key, payload in candidates
        ),
    )


class Scan:
    """A shared budget and rollback boundary for one batch of uploads."""

    def __init__(self, db, project, *, wanted=None):
        self.db = db
        self.project = project
        self.incoming = log_files.root() / "incoming"
        self.entries = self.declared = self.expanded = 0
        self.rows = []
        self.staged = []
        self.candidates = []
        self.inputs = []
        # During import, replay the pack without caching. Only stage missing inputs.
        self.wanted = wanted

    def reserve(self, size):
        self.entries += 1
        self.declared += size
        if self.entries > s.MAX_FILES:
            raise BatchLimit("批次包含过多条目")
        check_expansion(self.declared)
        if size < 0 or size > s.MAX_FILE:
            raise ValueError("归档内文件大小超过限制")

    def copy(self, source, target, expected):
        h = hashlib.sha256()
        size = 0
        while block := source.read(262144):
            size += len(block)
            self.expanded += len(block)
            check_expansion(self.expanded)
            if size > s.MAX_FILE:
                raise ValueError("文件展开大小超过限制")
            h.update(block)
            if target is not None:
                target.write(block)
        if size != expected:
            raise ValueError("归档成员长度与声明不一致")
        return h.hexdigest()

    @contextmanager
    def output(self, name, size):
        path = self.incoming / name
        with storage.reserve(self.incoming, size), path.open("xb") as stream:
            self.staged.append(path)
            yield stream

    def discard(self, rows=0, staged=0, candidates=0, inputs=0):
        for path in self.staged[staged:]:
            path.unlink(missing_ok=True)
        del self.staged[staged:]
        del self.rows[rows:]
        del self.candidates[candidates:]
        del self.inputs[inputs:]

    def reuse(self, name, stream, depth, prefix, key):
        m = load_manifest(self.db, key)
        # If any limit could be crossed, replay the usual per-member checks
        # without charging anything yet. This preserves local rejection scope.
        if (
            not m
            or depth + m.levels - 1 > s.MAX_ARCHIVE_DEPTH
            or m.largest > s.MAX_FILE
            or self.entries + m.entries > s.MAX_FILES
            or self.declared + m.declared > s.MAX_EXPANDED
            or self.expanded + m.expanded > s.MAX_EXPANDED
        ):
            return None
        pack_id = s.uid()
        with self.output(pack_id + ".pack", key[2]) as out:
            shutil.copyfileobj(stream, out, 262144)
        self.entries += m.entries
        self.declared += m.declared
        self.expanded += m.expanded
        for pos, (local, length, sha) in enumerate(m.logs):
            row = Entry(prefix + local, length, sha)
            self.rows.append(row)
            self.inputs.append((row.id, pack_id, name, depth, key[3], pos, sha))
        return m

    def unpack(self, name, stream, depth, size, digest):
        prefix = "" if depth == 1 else name + "/"
        fmt = "zip" if name.lower().endswith(".zip") else "tar"
        key = (self.project, fmt, size, digest, RULES)
        if self.wanted is None:
            cached = self.reuse(name, stream, depth, prefix, key)
            if cached:
                return cached
        start = len(self.rows)
        entries, declared, expanded = self.entries, self.declared, self.expanded
        largest, levels = 0, 1
        for local, length, opener in members(name, stream):
            self.reserve(length)
            largest = max(largest, length)
            if opener and local.lower().endswith((".log", *ARCHIVES)):
                child = self.collect(prefix + local, opener, depth + 1, length)
                if child:
                    largest = max(largest, child.largest)
                    levels = max(levels, 1 + child.levels)

        rows = self.rows[start:]
        if not rows:
            raise ValueError("文件内没有 .log")
        if self.wanted is not None or any(r.error for r in rows):
            return None
        manifest = Manifest(
            logs=[(r.path[len(prefix) :], r.size, r.digest) for r in rows],
            entries=self.entries - entries,
            declared=self.declared - declared,
            expanded=self.expanded - expanded,
            largest=largest,
            levels=levels,
        )
        self.candidates.append((key, manifest.model_dump_json()))
        return manifest

    def collect(self, name, opener, depth, size):
        checkpoint = (
            len(self.rows),
            len(self.staged),
            len(self.candidates),
            len(self.inputs),
        )
        try:
            with opener() as stream:
                if name.lower().endswith(".log"):
                    if depth == 1:
                        self.reserve(size)
                    row = Entry(name, size)
                    save = self.wanted is None or len(self.rows) in self.wanted
                    with self.output(row.id, size) if save else nullcontext() as out:
                        row.digest = self.copy(stream, out, size)
                    self.rows.append(row)
                    return None
                if not name.lower().endswith(ARCHIVES):
                    raise ValueError("支持 .log、.zip、.tar、.tar.gz、.tgz")
                if depth > s.MAX_ARCHIVE_DEPTH:
                    raise ValueError(f"压缩包嵌套超过 {s.MAX_ARCHIVE_DEPTH} 层")
                if depth == 1:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                    stream.seek(0)
                    return self.unpack(name, stream, depth, size, digest)
                # TAR members cannot seek. Nested ZIPs need random access.
                with tempfile.TemporaryFile(dir=self.incoming) as inner:
                    with storage.reserve(self.incoming, size):
                        digest = self.copy(stream, inner, size)
                        inner.flush()
                    inner.seek(0)
                    return self.unpack(name, inner, depth, size, digest)
        except ARCHIVE_ERRORS as exc:
            if s.disk_full(exc):
                raise storage.InsufficientSpace(
                    "暂存空间不足，已取消本次上传，请先清理日志。"
                ) from exc
            if self.wanted is not None or (isinstance(exc, BatchLimit) and depth > 1):
                raise
            self.discard(*checkpoint)
            self.rows.append(Entry(name, error=str(exc) or "归档无法读取"))


def preview(files, project):
    batch = s.uid()
    created = s.now().timestamp()
    received = 0
    with s.database() as db:
        project = projects.resolve(db, project, active=True)
        scan = Scan(db, project)
        try:
            for upload in files:
                name = safe_name(upload.filename or "")
                stream = upload.file
                upload_size = stream.seek(0, 2)
                received += upload_size
                stream.seek(0)
                if received > s.MAX_UPLOAD:
                    limit = ByteSize(s.MAX_UPLOAD).human_readable(separator=" ")
                    raise ValueError(f"上传大小超过批次限制（{limit}），请分批上传")
                start = len(scan.rows)
                scan.collect(name, partial(nullcontext, stream), 1, upload_size)
                log_names.assign_instances(scan.rows[start:])
            db.execute("BEGIN IMMEDIATE")
            projects.resolve(db, project, active=True)
            db.execute("INSERT INTO batches VALUES(?,?,?)", (batch, project, created))
            db.executemany(
                """INSERT INTO files(id,batch,path,status,error,size,created,instance)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (
                    (
                        r.id,
                        batch,
                        r.path,
                        "rejected" if r.error else "preview",
                        r.error,
                        r.size,
                        created,
                        r.instance,
                    )
                    for r in scan.rows
                ),
            )
            store_manifests(db, scan.candidates, created)
            db.executemany(
                """INSERT INTO archive_inputs
                   (file_id,pack_id,name,depth,pack_digest,position,log_digest)
                   VALUES(?,?,?,?,?,?,?)""",
                scan.inputs,
            )
            db.commit()
        except BaseException:
            scan.discard()
            raise
    return batch


def materialize(rows, wanted):
    """Verify the original pack and the saved positions of all retained files."""
    pack = rows[0]
    scan = Scan(None, pack["project"], wanted=wanted)
    source = log_files.path("incoming", pack["pack_id"] + ".pack")
    try:
        with source.open("rb") as stream:
            size = stream.seek(0, 2)
            if pack["depth"] > 1:
                # The parent charged this inner pack as an expanded member.
                scan.reserve(size)
            elif size > s.MAX_UPLOAD:
                raise ValueError("暂存包超过当前大小限制")
            if pack["depth"] > s.MAX_ARCHIVE_DEPTH:
                raise ValueError("暂存包超过当前嵌套深度")
            stream.seek(0)
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
            if digest != pack["pack_digest"]:
                raise ValueError("暂存包校验失败")
            stream.seek(0)
            scan.unpack(pack["name"], stream, pack["depth"], size, digest)
        # Single-file cleanup can leave gaps in the original archive positions.
        for item in rows:
            i = item["position"]
            if not 0 <= i < len(scan.rows):
                raise ValueError("暂存包内容与预览不一致")
            r = scan.rows[i]
            if (r.path, r.size, r.digest) != (
                item["path"],
                item["size"],
                item["log_digest"],
            ):
                raise ValueError("暂存包内容与预览不一致")
        for item in rows:
            i = item["position"]
            if i in wanted:
                (scan.incoming / scan.rows[i].id).replace(scan.incoming / item["id"])
    except FileNotFoundError as exc:
        raise ValueError("暂存包缺失，请重新上传") from exc
    except ARCHIVE_ERRORS as exc:
        if s.disk_full(exc):
            raise storage.InsufficientSpace("暂存空间不足，已暂停解压。") from exc
        raise ValueError(f"无法提取暂存包，请重试或重新上传。{exc}") from exc
    finally:
        scan.discard()


def release_pack(db, pack_id, *, startup=False):
    # NULL means that the upload may not yet have committed its preview.
    pending = db.execute(
        """SELECT max(f.status NOT IN ('done','rejected'))
           FROM archive_inputs a JOIN files f ON a.file_id=f.id WHERE a.pack_id=?""",
        (pack_id,),
    ).fetchone()[0]
    if pending == 0 or (startup and pending is None):
        log_files.path("incoming", pack_id + ".pack").unlink(missing_ok=True)


def cleanup_inputs(*, startup=False):
    """Only the startup pass, before accepting uploads, can remove orphan inputs."""
    with s.database() as db:
        for path in log_files.entries("incoming"):
            if re.fullmatch(r"[0-9a-f]{32}\.pack", path.name):
                release_pack(db, path.stem, startup=startup)
                continue
            row = db.execute(
                "SELECT status FROM files WHERE id=?", (path.name,)
            ).fetchone()
            if row and row["status"] in ("done", "rejected"):
                path.unlink(missing_ok=True)
            elif startup and not row and re.fullmatch("[0-9a-f]{32}", path.name):
                path.unlink(missing_ok=True)
