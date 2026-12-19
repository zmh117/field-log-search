import os
import shutil
import tempfile
import threading
from contextlib import contextmanager

import httpx

from . import index, log_files, settings as s


class InsufficientSpace(Exception):
    pass


class StorageUnavailable(Exception):
    pass


_lock = threading.Lock()
_reserved = {}


def local_disk(name, path):
    usage = shutil.disk_usage(path)
    return name, usage.total, usage.free


def search_disks():
    stats = index.request(
        "GET", "/_nodes/stats/fs?filter_path=nodes.*.fs.total", timeout=5
    )
    disks = []
    for node in stats.get("nodes", {}).values():
        fs = node["fs"]["total"]
        disks.append(("检索磁盘", fs["total_in_bytes"], fs["available_in_bytes"]))
    if not disks:
        raise RuntimeError("无法读取检索磁盘容量")
    return disks


def status():
    try:
        disks = [
            local_disk("日志目录所在磁盘", log_files.root()),
            local_disk("导入账本所在磁盘", s.DATA),
            local_disk("暂存目录所在磁盘", tempfile.gettempdir()),
            *search_disks(),
        ]
        if any(total <= 0 or free < 0 for _, total, free in disks):
            raise RuntimeError("磁盘容量无效")
        name, total, free = min(disks, key=lambda d: d[2] / d[1])
        missing = False
        try:
            locked = index.read_only()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            locked, missing = False, True
    except (OSError, httpx.HTTPError, RuntimeError, KeyError, TypeError) as exc:
        raise StorageUnavailable("无法获取磁盘容量，已暂停上传，请稍后重试") from exc
    # Use space available to the process, excluding reserved filesystem blocks.
    percent = (total - free) * 1000 // total / 10
    level = "normal"
    if percent >= s.DISK_STOP or locked or missing:
        level = "blocked"
    elif percent >= s.DISK_WARN:
        level = "warning"
    return {
        "level": level,
        "index_read_only": locked,
        "index_missing": missing,
        "disk": name,
        "used_percent": percent,
        "available_bytes": free,
        "total_bytes": total,
        "warn_percent": s.DISK_WARN,
        "stop_percent": s.DISK_STOP,
    }


def project_usage():
    """Measure actual files and the log index, separately from shared volume use."""

    def size(folder, prefix="", *, recursive=False):
        total = 0
        with os.scandir(folder) as entries:
            for entry in entries:
                try:
                    if recursive and entry.is_dir(follow_symlinks=False):
                        total += size(entry.path, recursive=True)
                        continue
                    if entry.name.startswith(prefix) and entry.is_file(
                        follow_symlinks=False
                    ):
                        total += entry.stat(follow_symlinks=False).st_size
                except FileNotFoundError:
                    continue
        return total

    try:
        stats = index.request(
            "GET",
            f"/{index.INDEX}/_stats/store?filter_path=_all.total.store.size_in_bytes",
            timeout=5,
        )
        store = stats["_all"]["total"]["store"]["size_in_bytes"]
    except (httpx.HTTPError, RuntimeError, KeyError):
        store = None
    roots = {s.DATA, log_files.root()}
    return {
        "raw": sum(size(root / "pieces") for root in roots),
        "staged": sum(size(root / "incoming") for root in roots),
        "ledger": size(s.DATA, "ledger.sqlite"),
        "svn": size(s.DATA / "svn", recursive=True),
        "reserve": size(s.DATA, ".cleanup-reserve"),
        "index": store,
    }


def can_import():
    try:
        return status()["level"] != "blocked"
    except StorageUnavailable:
        return False


def ensure_room(path, size):
    usage = shutil.disk_usage(path)
    size += _reserved.get(os.stat(path).st_dev, 0)
    if (usage.total - usage.free + size) * 100 >= s.DISK_STOP * usage.total:
        raise InsufficientSpace(
            f"写入本批文件将达到磁盘停传线（{s.DISK_STOP}%），"
            "请先清理旧日志或拆包后分批上传。"
        )


@contextmanager
def reserve(path, size):
    """Charge in-flight writes to their filesystem until the file is closed."""
    device = os.stat(path).st_dev
    with _lock:
        ensure_room(path, size)
        _reserved[device] = _reserved.get(device, 0) + size
    try:
        yield
    finally:
        with _lock:
            _reserved[device] -= size
            if not _reserved[device]:
                del _reserved[device]


def check_bulk(size):
    ensure_room(s.DATA, 0)
    ensure_room(log_files.root(), 0)
    for _, total, free in search_disks():
        if (total - free + size) * 100 >= s.DISK_STOP * total:
            raise InsufficientSpace(
                "检索磁盘空间不足，已暂停导入，释放空间后自动重试。"
            )


def check_upload(content_length):
    state = status()
    if state["level"] == "blocked":
        if state.get("index_missing"):
            raise InsufficientSpace("正在等待重建日志索引，仍可删除日志。")
        if state["index_read_only"]:
            raise InsufficientSpace("索引暂时只读，已暂停上传和导入，仍可删除日志。")
        raise InsufficientSpace(
            f"{state['disk']}已用 {state['used_percent']}%，已暂停上传和导入。"
            "请到「导入记录」删除不再需要的日志，释放空间后再试。"
        )
    if content_length and content_length.isdecimal():
        ensure_room(tempfile.gettempdir(), int(content_length))
