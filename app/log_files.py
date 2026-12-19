"""Host-visible log bytes. The private volume still owns SQLite and SVN."""

import csv
import errno
import filecmp
import os
import re
import shutil
from pathlib import Path

from . import settings as s

FOLDERS = ("incoming", "pieces")
MARKER = ".field-log-id"
_root = None
_owner = None


class MountError(ValueError):
    pass


def root():
    return _root if _owner == s.DATA else s.DATA


def attach(directory):
    global _owner, _root
    _owner = _root = None
    if not directory:
        return
    dest = Path(directory)
    dest.mkdir(parents=True, exist_ok=True)
    if dest.samefile(s.DATA):
        raise MountError("日志挂载目录与账本目录必须分开")
    local = s.DATA / MARKER
    external = dest / MARKER
    if not local.exists():
        if external.exists() or any(
            (dest / d).exists() and any((dest / d).iterdir()) for d in FOLDERS
        ):
            raise MountError("挂载目录已有其他账本的日志，请核对 FIELD_LOG_DIR")
        token = s.uid()
        try:
            with external.open("x") as stream:
                stream.write(token)
            local.write_text(token)
        except FileExistsError:
            raise MountError("日志目录正在使用，请核对 FIELD_LOG_DIR") from None
        except OSError:
            local.unlink(missing_ok=True)
            external.unlink(missing_ok=True)
            raise
    verify_mount(dest)
    (dest / ".moving").unlink(missing_ok=True)
    for folder in FOLDERS:
        (dest / folder).mkdir(exist_ok=True)
    _owner, _root = s.DATA, dest


def verify_mount(dest):
    # A missing or different mount must never be interpreted as mass deletion.
    try:
        token = (s.DATA / MARKER).read_bytes()
        if (
            re.fullmatch(rb"[0-9a-f]{32}", token)
            and (dest / MARKER).read_bytes() == token
        ):
            return
    except FileNotFoundError:
        pass
    raise MountError("日志目录与导入账本不匹配，请核对 FIELD_LOG_DIR")


def mounted():
    if root() == s.DATA:
        return False
    verify_mount(root())
    return True


def path(folder, name):
    primary = root() / folder / name
    if root() != s.DATA and not primary.exists():
        previous = s.DATA / folder / name
        if previous.exists():
            return previous
    return primary


def entries(folder):
    for base in {root(), s.DATA}:
        yield from (base / folder).iterdir()


def migrate():
    """Move legacy files one at a time. The worker can serve old paths throughout."""
    if not mounted():
        return
    for folder in FOLDERS:
        pattern = r"[0-9a-f]{64}" if folder == "pieces" else r"[0-9a-f]{32}(\.pack)?"
        for old in (s.DATA / folder).iterdir():
            if (
                not re.fullmatch(pattern, old.name)
                or not old.is_file()
                or old.is_symlink()
            ):
                continue
            dest = root() / folder / old.name
            if not old.exists():
                continue
            if not dest.exists():
                try:
                    old.rename(dest)
                    yield
                    continue
                except OSError as exc:
                    if exc.errno != errno.EXDEV:
                        raise
                # Moving releases the original. Only one file of headroom is needed.
                tmp = root() / ".moving"
                tmp.unlink(missing_ok=True)
                usage = shutil.disk_usage(root())
                if usage.free <= old.stat().st_size + min(
                    64 * 1024**2, usage.total // 16
                ):
                    continue
                try:
                    with old.open("rb") as src, tmp.open("xb") as out:
                        shutil.copyfileobj(src, out, 1024**2)
                        out.flush()
                        os.fsync(out.fileno())
                    tmp.replace(dest)
                finally:
                    tmp.unlink(missing_ok=True)
            if dest.is_symlink() or not filecmp.cmp(old, dest, shallow=False):
                raise RuntimeError("日志迁移校验失败，已保留原文件")
            old.unlink()
            yield


def reconcile():
    """Only the single worker reconciles manual removals, including after downtime."""
    if not mounted():
        return
    now = s.now().timestamp()
    with s.database() as db:
        # Snapshot DB rows before listing files. A new preview is committed
        # only after writing its inputs and must never be mistaken for a removal.
        candidates = db.execute("""SELECT f.id,f.version,f.status,a.pack_id FROM files f
            LEFT JOIN archive_inputs a ON a.file_id=f.id
            WHERE f.batch NOT IN (SELECT batch FROM batch_deletions)
              AND f.id NOT IN (SELECT file_id FROM file_deletions)""").fetchall()
        names = {folder: {p.name for p in entries(folder)} for folder in FOLDERS}
        # Later snapshots depend on the whole prefix. Never discard a surviving
        # append merely because a shared prefix was removed on the host.
        last_present = {}
        missing = {}
        for vid, gen, start, stop in db.execute(
            "SELECT id,gen,start,stop FROM pieces WHERE expiry>?", (now,)
        ):
            if vid in names["pieces"]:
                last_present[gen] = max(stop, last_present.get(gen, 0))
            else:
                missing[vid] = (gen, start)
        gaps = [
            (vid,)
            for vid, (gen, start) in missing.items()
            if start < last_present.get(gen, 0)
        ]
        remove = []
        for f in candidates:
            if f["version"]:
                if f["version"] not in missing:
                    continue
            elif f["status"] in ("preview", "queued", "failed"):
                if f["id"] in names["incoming"] or (
                    f["pack_id"] and f["pack_id"] + ".pack" in names["incoming"]
                ):
                    continue
            else:
                continue
            remove.append((f["id"],))
        if (remove or gaps) and mounted():
            db.executemany("INSERT OR IGNORE INTO missing_pieces VALUES(?)", gaps)
            db.executemany("INSERT OR IGNORE INTO file_deletions VALUES(?)", remove)


def inventory():
    if not mounted():
        return
    tmp = root() / ".inventory.tmp"
    try:
        with (
            s.database() as db,
            tmp.open("w", encoding="utf-8-sig", newline="") as stream,
        ):
            out = csv.writer(stream, delimiter="\t")
            out.writerow(
                [
                    "磁盘路径",
                    "字节",
                    "项目",
                    "导入时间",
                    "批次",
                    "原始路径",
                    "状态",
                    "同一分卷",
                ]
            )
            for r in db.execute("""SELECT f.id,f.path,f.batch,f.status,b.created,coalesce(p.name,b.project) project,
                a.pack_id,x.id part,v.gen FROM files f JOIN batches b ON b.id=f.batch
                LEFT JOIN projects p ON p.project_key=b.project
                LEFT JOIN archive_inputs a ON a.file_id=f.id LEFT JOIN versions v ON v.id=f.version
                LEFT JOIN pieces x ON x.gen=v.gen AND x.start<v.size
                ORDER BY b.created DESC, f.rowid"""):
                if r["part"]:
                    folder, names = "pieces", [r["part"]]
                elif r["status"] in ("preview", "queued", "failed"):
                    folder, names = "incoming", [r["id"]]
                    if r["pack_id"]:
                        names.append(r["pack_id"] + ".pack")
                else:
                    continue
                for name in names:
                    entry = root() / folder / name
                    try:
                        size = entry.stat().st_size
                    except FileNotFoundError:
                        continue
                    date = s.datetime.fromtimestamp(r["created"], s.ZONE).isoformat(
                        timespec="seconds"
                    )
                    out.writerow(
                        [
                            folder + "/" + name,
                            size,
                            safe_cell(r["project"]),
                            date,
                            r["batch"],
                            safe_cell(r["path"]),
                            r["status"],
                            r["gen"],
                        ]
                    )
        dest = root() / "清单.tsv"
        if not dest.exists() or not filecmp.cmp(tmp, dest, shallow=False):
            tmp.replace(dest)
    finally:
        tmp.unlink(missing_ok=True)


def safe_cell(value):
    if value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value
