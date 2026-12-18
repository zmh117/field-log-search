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
            local_disk("日志磁盘", s.DATA),
            local_disk("上传暂存磁盘", tempfile.gettempdir()),
            *search_disks(),
        ]
        if any(total <= 0 or free < 0 for _, total, free in disks):
            raise RuntimeError("磁盘容量无效")
        name, total, free = min(disks, key=lambda d: d[2] / d[1])
    except (OSError, httpx.HTTPError, RuntimeError, KeyError, TypeError) as exc:
        raise StorageUnavailable("无法获取磁盘容量，已暂停上传，请稍后重试") from exc
    # Use space available to the process, excluding reserved filesystem blocks.
    percent = (total - free) * 1000 // total / 10
    level = "normal"
    if percent >= s.DISK_STOP:
        level = "blocked"
    elif percent >= s.DISK_WARN:
        level = "warning"
    return {
        "level": level,
        "disk": name,
        "used_percent": percent,
        "available_bytes": free,
        "total_bytes": total,
        "warn_percent": s.DISK_WARN,
        "stop_percent": s.DISK_STOP,
    }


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
        raise InsufficientSpace(
            f"{state['disk']}已用 {state['used_percent']}%，已暂停上传和导入。"
            "请到「导入记录」删除不再需要的日志，释放空间后再试。"
        )
    if content_length and content_length.isdecimal():
        ensure_room(tempfile.gettempdir(), int(content_length))
