import stat
import tarfile
import tempfile
import zipfile
import zlib
from contextlib import nullcontext
from functools import partial
from pathlib import PurePosixPath

from . import projects, settings as s


ARCHIVES = (".zip", ".tar", ".tar.gz", ".tgz")


class BatchLimit(ValueError):
    """A shared batch budget has been exhausted, including all nested archives."""


def safe_name(name):
    name = name.replace("\\", "/")
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or ":" in name or "\x00" in name:
        raise ValueError("归档含越界路径")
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
                    raise ValueError("归档包含链接或特殊文件")
                opener = (
                    None
                    if item.is_dir() or mode == stat.S_IFDIR
                    else partial(archive.open, item)
                )
                yield safe_name(item.filename), item.file_size, opener
    else:
        with tarfile.open(fileobj=stream, mode="r|*") as archive:
            for item in archive:
                if not (item.isfile() or item.isdir()):
                    raise ValueError("归档包含链接或特殊文件")
                opener = partial(archive.extractfile, item) if item.isfile() else None
                yield safe_name(item.name), item.size, opener


def preview(files, project):
    with s.database() as db:
        project = projects.resolve(db, project, active=True)
    batch = s.uid()
    received = declared = entries = expanded = 0
    rows = []
    created = s.now().timestamp()
    incoming = s.DATA / "incoming"

    def reserve(size):
        nonlocal entries, declared
        entries += 1
        declared += size
        if entries > s.MAX_FILES:
            raise BatchLimit("批次包含过多条目")
        if declared > s.MAX_BATCH:
            raise BatchLimit("归档累计展开大小超过批次限制")
        if size < 0 or size > s.MAX_FILE:
            raise ValueError("归档内文件大小超过限制")

    def copy(source, target):
        nonlocal expanded
        size = 0
        while block := source.read(262144):
            size += len(block)
            expanded += len(block)
            if expanded > s.MAX_BATCH:
                raise BatchLimit("归档累计展开大小超过批次限制")
            if size > s.MAX_FILE:
                raise ValueError("文件展开大小超过限制")
            target.write(block)
        return size

    def stage(name, stream):
        fid = s.uid()
        path = incoming / fid
        try:
            with path.open("xb") as out:
                size = copy(stream, out)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        rows.append((fid, batch, name, "preview", "", size, created))

    def discard(start):
        for row in rows[start:]:
            (incoming / row[0]).unlink(missing_ok=True)
        del rows[start:]

    def unpack(name, stream, depth):
        prefix = "" if depth == 1 else name + "/"
        for local, size, opener in members(name, stream):
            reserve(size)
            if opener and local.lower().endswith((".log", *ARCHIVES)):
                collect(prefix + local, opener, depth + 1, size)

    def collect(name, opener, depth, size):
        before = len(rows)
        try:
            with opener() as stream:
                if name.lower().endswith(".log"):
                    if depth == 1:
                        reserve(size)
                    stage(name, stream)
                elif not name.lower().endswith(ARCHIVES):
                    raise ValueError("支持 .log、.zip、.tar、.tar.gz、.tgz")
                elif depth > s.MAX_ARCHIVE_DEPTH:
                    raise ValueError(f"压缩包嵌套超过 {s.MAX_ARCHIVE_DEPTH} 层")
                elif depth == 1:
                    unpack(name, stream, depth)
                else:
                    # A member of a streaming TAR cannot seek. Nested ZIPs need random access.
                    with tempfile.TemporaryFile(dir=incoming) as inner:
                        copy(stream, inner)
                        inner.seek(0)
                        unpack(name, inner, depth)
            if len(rows) == before:
                raise ValueError("文件内没有 .log")
        except (
            ValueError,
            OSError,
            EOFError,
            zipfile.BadZipFile,
            tarfile.TarError,
            zlib.error,
            RuntimeError,
        ) as exc:
            if isinstance(exc, BatchLimit) and depth > 1:
                raise
            discard(before)
            rows.append((s.uid(), batch, name, "rejected", str(exc), 0, created))

    try:
        for upload in files:
            name = safe_name(upload.filename or "")
            stream = upload.file
            upload_size = stream.seek(0, 2)
            received += upload_size
            stream.seek(0)
            if received > s.MAX_BATCH:
                raise ValueError("上传大小超过限制")
            collect(name, partial(nullcontext, stream), 1, upload_size)
        with s.database() as db:
            db.execute("BEGIN IMMEDIATE")
            projects.resolve(db, project, active=True)
            db.execute("INSERT INTO batches VALUES(?,?,?)", (batch, project, created))
            db.executemany(
                "INSERT INTO files(id,batch,path,status,error,size,created) VALUES(?,?,?,?,?,?,?)",
                rows,
            )
    except BaseException:
        discard(0)
        raise
    return batch
