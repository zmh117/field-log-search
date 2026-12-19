import codecs
import fcntl
import os
import re
import subprocess
import tempfile
import threading
import time
from hashlib import sha256
from pathlib import Path
from . import projects, settings as s, storage


def check_export_space():
    try:
        storage.ensure_room(s.DATA, 0)
    except storage.InsufficientSpace:
        raise ValueError(
            "磁盘空间不足，已暂停获取新的 SVN 修订，仍可查询已缓存的修订"
        ) from None


def export_revision(command):
    deadline = time.monotonic() + 300
    with subprocess.Popen(
        command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    ) as proc:
        try:
            while proc.poll() is None:
                check_export_space()
                if time.monotonic() >= deadline:
                    raise ValueError("获取指定 SVN 修订超时，请核对网络后重试")
                try:
                    proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    pass
            check_export_space()
            if proc.returncode:
                raise ValueError("指定 SVN 修订无法取得，请核对仓库、修订与只读凭据")
        finally:
            if proc.poll() is None:
                proc.kill()


def source_tree(project, source, revision):
    sources = s.projects().get(projects.key(project), {}).get("sources", {})
    if not sources:
        raise ValueError("该项目尚未配置 SVN 代码源")
    if not source and len(sources) == 1:
        source = next(iter(sources))
    if source not in sources:
        raise ValueError("请选择代码源：" + "、".join(sources))
    if not re.fullmatch(r"[1-9][0-9]{0,11}|0", str(revision)):
        raise ValueError("查询源码需要指定数字 SVN 修订号")
    url = sources[source].rstrip("/")
    key = sha256(url.encode()).hexdigest()[:24]
    dest = s.DATA / "svn" / (key + "-r" + str(revision))
    info = {"project": project, "source": source, "revision": str(revision)}
    if dest.is_dir():
        return dest, info
    check_export_space()
    with (dest.parent / (dest.name + ".lock")).open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        if not dest.exists():
            with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
                checkout = Path(temp) / "src"
                command = [
                    "svn",
                    "export",
                    "--config-dir",
                    os.environ.get("SVN_CONFIG_DIR", str(s.DATA / "svn-auth")),
                    "--non-interactive",
                    "--ignore-externals",
                    "-q",
                    "-r",
                    str(revision),
                    "--",
                    url + "@" + str(revision),
                    str(checkout),
                ]
                export_revision(command)
                checkout.rename(dest)
    return dest, info


def relative(root, path):
    p = (root / path).resolve()
    if not p.is_relative_to(root.resolve()) or Path(path).is_absolute():
        raise ValueError("路径必须位于指定修订内")
    return p


def search_code(
    project,
    revision,
    term,
    source="",
    directory=".",
    extension="",
    regex=False,
    builds=False,
    names_only=False,
):
    root, info = source_tree(project, source, revision)
    base = relative(root, directory)
    if not base.is_dir() or not term or len(term) > 512:
        raise ValueError("请提供有效目录和关键词")
    cmd = [
        "rg",
        "--line-number",
        "--with-filename",
        "--color",
        "never",
        "--max-columns",
        "500",
        "--max-columns-preview",
    ]
    if not regex:
        cmd.append("--fixed-strings")
    if extension:
        if not re.fullmatch(r"[A-Za-z0-9]+", extension):
            raise ValueError("文件扩展名无效")
        cmd.extend(["-g", "*." + extension])
    if not builds:
        for glob in (
            "!**/dist/**",
            "!**/build/**",
            "!**/bin/Debug/**",
            "!**/node_modules/**",
            "!**/chunk-*.js",
            "!**/*.min.js",
        ):
            cmd.extend(["-g", glob])
    if names_only:
        names = []
        needle = term.replace("\\", "/").removeprefix("./")
        while needle.startswith("../"):
            needle = needle[3:]
        args = (
            ["rg", "--files"] + cmd[cmd.index("-g") :]
            if "-g" in cmd
            else ["rg", "--files"]
        )
        args += ["--", str(base.relative_to(root))]
        with subprocess.Popen(args, cwd=root, stdout=subprocess.PIPE) as proc:
            for raw in proc.stdout:
                path = raw.decode("utf8", "replace").strip().removeprefix("./")
                if needle in path:
                    names.append({"path": path})
                if len(names) > 50:
                    proc.terminate()
                    break
        return {**info, "hits": names[:50], "truncated": len(names) > 50}
    cmd.extend(["--", term, str(base.relative_to(root))])
    hits = []
    # Stream results; terminate early when enough evidence is found.
    with (
        tempfile.TemporaryFile() as err,
        subprocess.Popen(cmd, cwd=root, stdout=subprocess.PIPE, stderr=err) as proc,
    ):
        timer = threading.Timer(30, proc.kill)
        timer.start()
        try:
            for raw in proc.stdout:
                match = re.match(r"^(.*?):(\d+):(.*)", raw.decode("utf8", "replace"))
                if match:
                    hits.append(
                        {
                            "path": match[1].removeprefix("./"),
                            "line": int(match[2]),
                            "text": match[3][:500],
                        }
                    )
                if len(hits) == 51:
                    break
        finally:
            if len(hits) > 50:
                proc.terminate()
            code = proc.wait()
            timer.cancel()
        if code not in (0, 1) and len(hits) <= 50:
            err.seek(0)
            raise ValueError(
                err.read(400).decode(errors="replace")
                or "代码搜索超时或中断，请缩小范围"
            )
    return {**info, "hits": hits[:50], "truncated": len(hits) > 50}


def read_code(project, revision, path, source="", line=1, count=30, offset=0):
    root, info = source_tree(project, source, revision)
    p = relative(root, path)
    if not p.is_file() or line < 1 or offset < 0:
        raise ValueError("文件、行号或偏移无效")
    lines = []
    left = s.READ_BYTES
    cursor = None
    with p.open("rb") as f:
        for n, raw in enumerate(f, 1):
            if n < line:
                continue
            if len(lines) >= max(1, min(count, 100)) or left <= 0:
                cursor = {"line": n, "offset": 0}
                break
            skip = offset if n == line else 0
            segment = raw[skip : skip + left]
            if skip + len(segment) < len(raw):
                decoder = codecs.getincrementaldecoder("utf8")(errors="replace")
                text = decoder.decode(segment, final=False)
                cursor = {
                    "line": n,
                    "offset": skip + len(segment) - len(decoder.getstate()[0]),
                }
            else:
                text = segment.decode("utf8", "replace")
            lines.append({"line": n, "text": text.rstrip("\r\n")})
            left -= len(segment)
            if cursor:
                break
    return {**info, "path": path, "lines": lines, "next": cursor}
