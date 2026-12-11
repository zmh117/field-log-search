import codecs
import hashlib
import json
import re
import shutil
from bisect import bisect_right
from pathlib import Path

from . import index
from . import settings as s

HEAD = re.compile(
    rb"^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:\.\d+)?) tid=(-?\d+)\] \[([A-Z]+)\]"
)
NAME = re.compile(r"^c_([^_]+)_.+@(.+)_(\d+)\.log$", re.I)
SRC = re.compile(r"([\w./\\-]+\.(?:cpp|cc|h|hpp|java|vue|js|py)):(\d+)\s*$")


def digest(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def decode(data):
    for encoding in ("utf-8", "gbk"):
        try:
            return data.decode(encoding), encoding
        except UnicodeDecodeError:
            pass
    return data.decode("gb18030", "replace"), "待核对"


def source_fields(row):
    name = Path(row["path"]).name
    match = NAME.match(name)
    process, instance = match.group(1, 2) if match else ("未知", "未知")
    key = row["source_hint"] or (name if match else row["batch"] + "/" + row["path"])
    return digest(row["project"], row["shop"], key, instance, name), process, instance


def records(f):
    start = line = pos = num = 0
    data = bytearray()
    header = None
    for raw in f:
        num += 1
        next_header = HEAD.match(raw)
        if data and (next_header or not header):
            yield start, line, num - 1, header, bytes(data)
            data.clear()
        if not data:
            start, line, header = pos, num, next_header
        data.extend(raw)
        pos += len(raw)
    if data:
        yield start, line, num, header, bytes(data)


def describe(path, candidates):
    h = hashlib.sha256()
    prefix = None
    size = path.stat().st_size
    with path.open("rb") as f:
        pos = 0
        for version in sorted(candidates, key=lambda r: r["size"]):
            if version["size"] > size:
                break
            while pos < version["size"]:
                block = f.read(min(1048576, version["size"] - pos))
                h.update(block)
                pos += len(block)
            if h.hexdigest() == version["digest"]:
                prefix = version
        for block in iter(lambda: f.read(1048576), b""):
            h.update(block)
    return size, h.hexdigest(), prefix


def add_membership(gen, size, row, seq):
    # Add membership only to records present in this delivery.
    query = {
        "bool": {
            "filter": [
                {"term": {"gen": gen}},
                {"range": {"offset": {"lt": size}}},
                {"range": {"introduced": {"lt": seq}}},
            ]
        }
    }
    params = {"batch": row["batch"], "tags": json.loads(row["tags"])}
    script = """if (!ctx._source.batches.contains(params.batch)) {ctx._source.batches.add(params.batch);}
              for (def t : params.tags) {if (!ctx._source.tags.contains(t)) {ctx._source.tags.add(t);}}"""
    res = index.request(
        "POST",
        f"/{index.INDEX}/_update_by_query?refresh=true",
        json={"query": query, "script": {"source": script, "params": params}},
    )
    if res.get("failures"):
        raise RuntimeError("未完成批次与标签关联")


def ingest(db, row, path, at, seq=1):
    origin, process, instance = source_fields(row)
    previous = list(
        db.execute("SELECT * FROM versions WHERE origin=? ORDER BY created", (origin,))
    )
    size, sha, parent = describe(path, previous)
    vid = digest(origin, sha)
    note = ""
    if parent and parent["size"] == size:
        return vid, "重复", ""
    if parent and any(
        v["gen"] == parent["gen"] and v["size"] > parent["size"] for v in previous
    ):
        # A divergent append of an older snapshot cannot safely replace the head.
        parent = None
    gen = parent["gen"] if parent else vid
    begin = parent["size"] if parent else 0
    kind = "追加" if parent else ("新分卷" if previous else "新增")
    if previous and not parent:
        note = "同名内容已变化，分开保留；局部重叠待核对。"
    if not NAME.match(Path(row["path"]).name) and not row["source_hint"]:
        note += " 未识别实例，使用本批文件路径。"
    expiry = s.deadline(at)
    start_line = 1
    if parent:
        with path.open("rb") as f:
            if begin:
                f.seek(begin - 1)
                start_line = parent["lines"] + int(f.read(1) == b"\n")
    existing = list(
        db.execute("SELECT * FROM pieces WHERE gen=? ORDER BY start", (gen,))
    )
    piece = {
        "gen": gen,
        "start": begin,
        "stop": size,
        "line": start_line,
        "expiry": expiry,
        "id": vid,
    }
    if size > begin:
        target = s.DATA / "pieces" / vid
        with path.open("rb") as f, target.with_suffix(".tmp").open("wb") as out:
            f.seek(begin)
            shutil.copyfileobj(f, out)
        target.with_suffix(".tmp").replace(target)
        db.execute(
            "INSERT INTO pieces VALUES(:gen,:start,:stop,:line,:expiry,:id)", piece
        )
        existing.append(piece)
    last_line = 0
    warnings = set()
    old_files = list(
        db.execute(
            """SELECT f.batch,f.tags,v.size FROM files f JOIN versions v ON f.version=v.id
                                  WHERE v.gen=? AND f.status='done'""",
            (gen,),
        )
    )

    starts = [p["start"] for p in existing]

    # Only the last pre-existing record can grow across the previous byte boundary.
    def ops():
        nonlocal last_line
        with path.open("rb") as f:
            for start, line, endline, head, data in records(f):
                last_line = endline
                end = start + len(data)
                if end <= begin:
                    continue
                if start < begin < end:
                    index.supersede(gen, start, seq)
                db.execute(
                    "INSERT OR IGNORE INTO anchors VALUES(?,?,?)", (gen, line, start)
                )
                stamp = None
                if head:
                    try:
                        stamp = (
                            s.datetime.fromisoformat(head[1].decode())
                            .replace(tzinfo=s.ZONE)
                            .isoformat()
                        )
                    except ValueError:
                        warnings.add("部分正文时间无效")
                i = bisect_right(starts, start) - 1
                valid_from = 0
                while i < len(existing) and existing[i]["start"] < end:
                    edge = existing[i]
                    expires = edge["expiry"]
                    cut = max(start, edge["start"])
                    key = digest(vid, start, cut)
                    if expires > at.timestamp():
                        body, charset = decode(data[cut - start :])
                        if charset == "待核对":
                            warnings.add("部分字节无法正常解码")
                        firstline = line + data[: cut - start].count(b"\n")
                        src = SRC.search(body[-1024:])
                        batches = {row["batch"]}
                        tags = set(json.loads(row["tags"]))
                        for old in old_files:
                            if old["size"] > cut:
                                batches.add(old["batch"])
                                tags.update(json.loads(old["tags"]))
                        doc = {
                            "project": row["project"],
                            "shop": row["shop"],
                            "file": row["path"],
                            "version": vid,
                            "gen": gen,
                            "introduced": seq,
                            "retired": index.FOREVER,
                            "record_start": start,
                            "record_id": key,
                            "offset": cut,
                            "line": firstline,
                            "last_line": endline,
                            "process": process,
                            "instance": instance,
                            "encoding": charset,
                            "event_time": stamp,
                            "tid": head[2].decode() if head else "",
                            "level": head[3].decode() if head else "",
                            "batches": sorted(batches),
                            "tags": sorted(tags),
                            "message": index.parts(body),
                            "preview": body[:300],
                            "valid_from": index.instant(valid_from),
                            "expires": index.instant(expires),
                            "evidence": vid + "/" + str(firstline),
                        }
                        if src:
                            doc.update(source_path=src[1], source_line=int(src[2]))
                        yield "index", key, doc
                    valid_from = expires
                    i += 1
                    while i < len(existing) and existing[i]["expiry"] == expires:
                        i += 1
        # Retries may have written the same IDs. Stored immutable start offsets keep them stable.

    index.bulk(ops())
    db.execute(
        "INSERT INTO versions VALUES(?,?,?,?,?,?,?)",
        (vid, origin, gen, size, sha, last_line, at.timestamp()),
    )
    return vid, kind, " ".join([note, *sorted(warnings)]).strip()


def synchronize():
    # The search alias is the publication boundary shared by Discover and both MCP clients.
    with s.database() as db:
        state = db.execute("SELECT * FROM publication").fetchone()
        if state["preparing"]:
            index.rollback(state["preparing"])
            db.execute("UPDATE publication SET preparing=0")
        if state["published"] != state["committed"]:
            for row in db.execute("""SELECT f.batch,f.tags,v.gen,v.size FROM files f
                  JOIN versions v ON f.version=v.id WHERE f.status='publishing' AND f.kind IN ('追加','重复')"""):
                add_membership(row["gen"], row["size"], row, state["committed"])
            index.publish(state["committed"])
            db.execute("UPDATE files SET status='done' WHERE status='publishing'")
            db.execute("UPDATE publication SET published=committed")


def work_one():
    synchronize()
    with s.database() as db:
        row = db.execute("""SELECT f.*,b.project FROM files f JOIN batches b ON b.id=f.batch
                          WHERE status='queued' ORDER BY f.rowid LIMIT 1""").fetchone()
        if not row:
            return False
        seq = db.execute("SELECT committed+1 FROM publication").fetchone()[0]
        db.execute("UPDATE publication SET preparing=?", (seq,))
    path = s.DATA / "incoming" / row["id"]
    try:
        with s.database() as db:
            at = s.now()
            vid, kind, note = ingest(db, row, path, at, seq)
            if s.deadline(at) != s.deadline(s.now()):
                # Recompute retention for the actual day of successful commit.
                raise InterruptedError("跨日导入重新计算到期时间")
            db.execute(
                "UPDATE files SET status='publishing',version=?,kind=?,note=?,error='' WHERE id=?",
                (vid, kind, note, row["id"]),
            )
            db.execute("UPDATE publication SET committed=?,preparing=0", (seq,))
    except Exception as exc:
        with s.database() as db:
            status = "queued" if isinstance(exc, InterruptedError) else "failed"
            db.execute(
                "UPDATE files SET status=?,error=? WHERE id=?",
                (status, str(exc)[:1000], row["id"]),
            )
        synchronize()
        return True
    synchronize()
    path.unlink(missing_ok=True)
    return True


def read_raw(version, line=1, count=20, offset=None, at=None):
    if line < 1 or count < 1 or offset is not None and offset < 0:
        raise ValueError("行号或偏移量无效")
    at = (at or s.now()).timestamp()
    with s.database() as db:
        v = db.execute("SELECT * FROM versions WHERE id=?", (version,)).fetchone()
        if not v:
            raise ValueError("分卷版本不存在")
        pieces = db.execute(
            "SELECT * FROM pieces WHERE gen=? AND start<? ORDER BY start",
            (v["gen"], v["size"]),
        ).fetchall()
        live = [p for p in pieces if p["expiry"] > at]
        if not live and v["size"]:
            raise LookupError("证据已过期")
        anchor = db.execute(
            "SELECT line,pos FROM anchors WHERE gen=? AND line<=? ORDER BY line DESC LIMIT 1",
            (v["gen"], line),
        ).fetchone()
        base_line, base_pos = anchor if anchor else (1, 0)
    if live and (
        line < live[0]["line"] or offset is not None and offset < live[0]["start"]
    ):
        raise LookupError("请求的原文范围已过期")
    result = bytearray()
    next_pos = None
    if offset is not None:
        base_line, base_pos = line, offset
    limit_line = line + min(count, 200)
    n = base_line
    for p in live:
        pos = max(p["start"], base_pos)
        if pos >= p["stop"]:
            continue
        if pos == p["start"]:
            n = p["line"]
        with (s.DATA / "pieces" / p["id"]).open("rb") as f:
            f.seek(pos - p["start"])
            while pos < p["stop"]:
                if n >= limit_line or len(result) >= s.READ_BYTES:
                    next_pos = pos
                    break
                chunk = f.readline(
                    min(65536, p["stop"] - pos, s.READ_BYTES - len(result))
                )
                if not chunk:
                    break
                if n >= line:
                    result.extend(chunk)
                pos += len(chunk)
                n += int(chunk.endswith(b"\n"))
        if next_pos is not None:
            break
    if next_pos is None:
        text, encoding = decode(bytes(result))
    else:
        # A page may end inside a Chinese character. Resume at its first byte.
        for encoding in ("utf-8", "gbk", "gb18030"):
            decoder = codecs.getincrementaldecoder(encoding)(
                errors="replace" if encoding == "gb18030" else "strict"
            )
            try:
                text = decoder.decode(bytes(result), final=False)
            except UnicodeDecodeError:
                continue
            next_pos -= len(decoder.getstate()[0])
            break
    return {
        "version": version,
        "line": line,
        "text": text,
        "encoding": encoding,
        "next": {"line": n, "offset": next_pos} if next_pos is not None else None,
    }


def cleanup(at=None):
    stamp = (at or s.now()).timestamp()
    with s.database() as db:
        for p in db.execute("SELECT id FROM pieces WHERE expiry<=?", (stamp,)):
            (s.DATA / "pieces" / p[0]).unlink(missing_ok=True)
        # Files prepared by an interrupted transaction may have no committed manifest.
        for path in (s.DATA / "pieces").iterdir():
            if not db.execute(
                "SELECT 1 FROM pieces WHERE id=?", (path.name,)
            ).fetchone():
                path.unlink(missing_ok=True)
        cutoff = stamp - 90 * 86400
        db.execute(
            "UPDATE files SET status='rejected',error='暂存文件已过期，请重新上传' WHERE created<? AND status IN ('preview','failed')",
            (cutoff,),
        )
        for f in db.execute("SELECT id FROM files WHERE status IN ('done','rejected')"):
            (s.DATA / "incoming" / f[0]).unlink(missing_ok=True)
    index.request(
        "POST",
        "/" + index.INDEX + "/_delete_by_query?conflicts=proceed&refresh=true",
        json={"query": {"range": {"expires": {"lte": index.instant(stamp)}}}},
    )
