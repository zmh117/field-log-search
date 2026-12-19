import os
import shutil
import tempfile

import httpx

from . import index, settings as s


class InsufficientSpace(Exception):
    pass


class StorageUnavailable(Exception):
    pass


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
            local_disk("日志目录所在磁盘", s.DATA),
            local_disk("暂存目录所在磁盘", tempfile.gettempdir()),
            *search_disks(),
        ]
        if any(total <= 0 or free < 0 for _, total, free in disks):
            raise RuntimeError("磁盘容量无效")
        name, total, free = min(disks, key=lambda d: d[2] / d[1])
        locked = index.read_only()
    except (OSError, httpx.HTTPError, RuntimeError, KeyError, TypeError) as exc:
        raise StorageUnavailable("无法获取磁盘容量，已暂停上传，请稍后重试") from exc
    # Use space available to the process, excluding reserved filesystem blocks.
    percent = (total - free) * 1000 // total / 10
    level = "normal"
    if percent >= s.DISK_STOP or locked:
        level = "blocked"
    elif percent >= s.DISK_WARN:
        level = "warning"
    return {
        "level": level,
        "index_read_only": locked,
        "disk": name,
        "used_percent": percent,
        "available_bytes": free,
        "total_bytes": total,
        "warn_percent": s.DISK_WARN,
        "stop_percent": s.DISK_STOP,
    }


def project_usage():
    """Measure actual files and the log index, separately from shared volume use."""

    def size(folder, prefix=""):
        total = 0
        with os.scandir(folder) as entries:
            for entry in entries:
                try:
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
    return {
        "raw": size(s.DATA / "pieces"),
        "staged": size(s.DATA / "incoming"),
        "ledger": size(s.DATA, "ledger.sqlite"),
        "index": store,
    }


def can_import():
    try:
        return status()["level"] != "blocked"
    except StorageUnavailable:
        return False


def ensure_room(path, size):
    usage = shutil.disk_usage(path)
    if (usage.total - usage.free + size) * 100 >= s.DISK_STOP * usage.total:
        raise InsufficientSpace(
            f"写入本批文件将达到磁盘停传线（{s.DISK_STOP}%），"
            "请先清理旧日志或拆包后分批上传。"
        )


def check_upload(content_length):
    state = status()
    if state["level"] == "blocked":
        if state["index_read_only"]:
            raise InsufficientSpace("索引暂时只读，已暂停上传和导入，仍可删除日志。")
        raise InsufficientSpace(
            f"{state['disk']}已用 {state['used_percent']}%，已暂停上传和导入。"
            "请到「导入记录」删除不再需要的日志，释放空间后再试。"
        )
    if content_length and content_length.isdecimal():
        ensure_room(tempfile.gettempdir(), int(content_length))
