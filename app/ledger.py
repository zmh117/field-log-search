import codecs
import hashlib
import json
import re
import shutil
from bisect import bisect_left, bisect_right
from itertools import groupby
from pathlib import Path

from . import archive, index, log_files, log_names, mes, projects, reclaim, storage
from . import settings as s

HEAD = re.compile(
    rb"^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:\.\d+)?) tid=(-?\d+)\] \[([A-Z]+)\]"
)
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
    process, instance = log_names.identify(name)
    if not instance and process and "instance" in row.keys():
        instance = row["instance"]
    key = row["source_hint"] or (name if instance else row["batch"] + "/" + row["path"])
    origin = digest(row["project"], row["shop"], key, instance or "未知", name)
    return origin, process or "未知", instance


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
                if not block:
                    raise ValueError("暂存文件已被截断，请重新上传")
                h.update(block)
                pos += len(block)
            if h.hexdigest() == version["digest"]:
                prefix = version
        for block in iter(lambda: f.read(1048576), b""):
            h.update(block)
    return size, h.hexdigest(), prefix


def delivery(row):
    return {"batch": row["batch"], "tags": json.loads(row["tags"])}


def previous_deliveries(db, gen):
    return [
        (r["size"], delivery(r))
        for r in db.execute(
            """SELECT f.batch,f.tags,MAX(v.size) AS size FROM versions v JOIN files f ON f.version=v.id
           WHERE v.gen=? AND f.status='done' GROUP BY f.batch,f.tags ORDER BY MIN(f.rowid)""",
            (gen,),
        )
    ]


def restore_deliveries():
    """Recover pre-upgrade associations from file snapshots, never a tags × batches product."""
    missing = {
        "bool": {
            "filter": [
                {"term": {"retired": index.FOREVER}},
                {"range": {"expires": {"gt": "now"}}},
            ],
            "must_not": [
                {"nested": {"path": "deliveries", "query": {"match_all": {}}}}
            ],
        }
    }
    while True:
        found = index.request(
            "POST",
            f"/{index.INDEX}/_search",
            json={
                "size": 0,
                "query": missing,
                "aggs": {"gens": {"terms": {"field": "gen", "size": 32}}},
            },
        )["aggregations"]["gens"]["buckets"]
        if not found:
            return
        groups = {}
        with s.database() as db:
            for bucket in found:
                gen = bucket["key"]
                groups[gen] = [
                    {"size": size, "delivery": d}
                    for size, d in previous_deliveries(db, gen)
                ]
                if not groups[gen]:
                    raise RuntimeError(
                        "缺少原始批次归属，请检查索引和账本是否来自同一份备份"
                    )
        script = """
          def items = [];
          for (def entry : params.groups[ctx._source.gen]) {
            if (entry.size > ctx._source.offset) {items.add(entry.delivery);}
          }
          if (items.isEmpty()) {throw new IllegalStateException('missing delivery');}
          ctx._source.deliveries = items;
        """
        index.request(
            "POST",
            f"/{index.INDEX}/_update_by_query?refresh=true&max_docs=20000",
            timeout=300,
            json={
                "query": {
                    "bool": {"filter": [missing, {"terms": {"gen": list(groups)}}]}
                },
                "script": {"source": script, "params": {"groups": groups}},
            },
        )


def add_membership(gen, size, row, seq):
    # Add membership only to records present in this delivery.
    query = {
        "bool": {
            "filter": [
                {"term": {"gen": gen}},
                {"range": {"offset": {"lt": size}}},
                {"range": {"introduced": {"lt": seq}}},
                {"term": {"retired": index.FOREVER}},
                {"range": {"expires": {"gt": "now"}}},
            ]
        }
    }
    script = """
        def d = params.delivery;
        if (ctx._source.deliveries != null) {
          if (ctx._source.deliveries.contains(d)) {ctx.op = 'noop'; return;}
          ctx._source.deliveries.add(d);
        }
        if (!ctx._source.batches.contains(d.batch)) {ctx._source.batches.add(d.batch);}
        for (def t : d.tags) {if (!ctx._source.tags.contains(t)) {ctx._source.tags.add(t);}}
    """
    index.request(
        "POST",
        f"/{index.INDEX}/_update_by_query?refresh=true",
        json={
            "query": query,
            "script": {"source": script, "params": {"delivery": delivery(row)}},
        },
    )


def record_windows(pieces, start, end):
    """Index each contiguous part only while all of its bytes are live."""
    # Shortening retention can make a later append expire before its prefix.
    pending = [(0, pieces)]
    while pending:
        valid_from, span = pending.pop()
        expires = min(p["expiry"] for p in span)
        yield (
            max(start, span[0]["start"]),
            min(end, span[-1]["stop"]),
            valid_from,
            expires,
        )
        for survives, group in groupby(span, lambda p: p["expiry"] > expires):
            if survives:
                pending.append((expires, list(group)))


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
    if not instance and not row["source_hint"]:
        note += " 未识别实例，已按本批文件路径导入。跨批去重时请填写相同的来源标识。"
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
        storage.ensure_room(log_files.root() / "pieces", size - begin)
        existing.append(piece)
    last_line = 0
    warnings = set()
    old_files = previous_deliveries(db, gen) if parent else []
    current = delivery(row)

    starts = [p["start"] for p in existing]

    # Only the last pre-existing record can grow across the previous byte boundary.
    # Keep the ledger writable for cleanup requests during slow bulk indexing.
    db.execute("CREATE TEMP TABLE IF NOT EXISTS new_anchors(line INTEGER, pos INTEGER)")
    db.execute("DELETE FROM new_anchors")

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
                db.execute("INSERT INTO new_anchors VALUES(?,?)", (line, start))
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
                first = bisect_right(starts, start) - 1
                if end <= existing[first]["stop"]:
                    windows = ((start, end, 0, existing[first]["expiry"]),)
                else:
                    windows = record_windows(
                        existing[first : bisect_left(starts, end)], start, end
                    )
                for cut, stop, valid_from, expires in windows:
                    key = (
                        digest(vid, start, cut)
                        if stop == end
                        else digest(vid, start, cut, stop)
                    )
                    if expires > at.timestamp():
                        fragment = data[cut - start : stop - start]
                        body, charset = decode(fragment)
                        if charset == "待核对":
                            warnings.add("部分字节无法正常解码")
                        firstline = line + data[: cut - start].count(b"\n")
                        src = SRC.search(body[-1024:])
                        deliveries = [
                            d for size, d in old_files if size > cut and d != current
                        ] + [current]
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
                            "last_line": endline
                            if stop == end
                            else firstline + fragment[:-1].count(b"\n"),
                            "process": process,
                            "instance": instance or "未知",
                            "encoding": charset,
                            "event_time": stamp,
                            "tid": head[2].decode() if head else "",
                            "level": head[3].decode() if head else "",
                            "batches": sorted({d["batch"] for d in deliveries}),
                            "tags": sorted({t for d in deliveries for t in d["tags"]}),
                            "deliveries": deliveries,
                            "message": index.parts(body),
                            "preview": body[:300],
                            "valid_from": index.instant(valid_from),
                            "expires": index.instant(expires),
                            "evidence": vid + "/" + str(firstline),
                        }
                        if src:
                            doc.update(source_path=src[1], source_line=int(src[2]))
                        doc.update(mes.analyze(body, doc["level"]))
                        yield "index", key, doc
        # Retries may have written the same IDs. Stored immutable start offsets keep them stable.

    index.bulk(ops())
    if size > begin:
        # A failed bulk write must not leave a second copy of a queued file.
        target = log_files.root() / "pieces" / vid
        temp = target.with_suffix(".tmp")
        try:
            with (
                storage.reserve(target.parent, size - begin),
                path.open("rb") as f,
                temp.open("wb") as out,
            ):
                f.seek(begin)
                shutil.copyfileobj(f, out)
            temp.replace(target)
        finally:
            temp.unlink(missing_ok=True)
        db.execute(
            "INSERT INTO pieces VALUES(:gen,:start,:stop,:line,:expiry,:id)", piece
        )
    db.execute(
        "INSERT OR IGNORE INTO anchors SELECT ?, line, pos FROM new_anchors", (gen,)
    )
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
            if index.read_only():
                raise storage.InsufficientSpace("等待索引解除只读后回滚未完成的导入")
            if index.rollback(state["preparing"]):
                reclaim.schedule(db)
            db.execute("UPDATE publication SET preparing=0,preparing_file=NULL")
        if state["published"] != state["committed"]:
            for row in db.execute("""SELECT f.batch,f.tags,v.gen,v.size FROM files f
                  JOIN versions v ON f.version=v.id WHERE f.status='publishing' AND f.kind IN ('追加','重复')"""):
                add_membership(row["gen"], row["size"], row, state["committed"])
            index.publish(state["committed"])
            db.execute("UPDATE files SET status='done' WHERE status='publishing'")
            db.execute("UPDATE publication SET published=committed")


def archive_version(db, row):
    origin, _, _ = source_fields(row)
    return db.execute(
        "SELECT id FROM versions WHERE origin=? AND digest=? AND size=?",
        (origin, row["log_digest"], row["size"]),
    ).fetchone()


def prepare_archive(db, row, path):
    if path.is_file() and path.stat().st_size == row["size"]:
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() == row["log_digest"]:
                return
    rows = db.execute(
        """SELECT f.*,b.project,a.* FROM archive_inputs a JOIN files f ON a.file_id=f.id
           JOIN batches b ON b.id=f.batch WHERE pack_id=? ORDER BY position""",
        (row["pack_id"],),
    ).fetchall()
    wanted = {
        item["position"]
        for item in rows
        if item["status"] in ("queued", "failed") and not archive_version(db, item)
    }
    archive.materialize(rows, wanted)


def work_one(can_start=None):
    synchronize()
    with s.database() as db:
        row = db.execute("""SELECT f.*,b.project,a.pack_id,a.log_digest
                          FROM files f JOIN batches b ON b.id=f.batch
                          LEFT JOIN archive_inputs a ON a.file_id=f.id
                          WHERE status='queued' AND f.batch NOT IN (SELECT batch FROM cleanup_batches)
                          ORDER BY f.rowid LIMIT 1""").fetchone()
        if not row or (can_start and not can_start()):
            return False
        # The capacity check does network I/O. Honor deletions submitted during it.
        claimed = db.execute(
            """UPDATE publication SET preparing=committed+1,preparing_file=?
               WHERE NOT EXISTS (SELECT 1 FROM cleanup_batches)
               RETURNING preparing""",
            (row["id"],),
        ).fetchone()
        if not claimed:
            return False
        seq = claimed[0]
    path = log_files.path("incoming", row["id"])
    try:
        with s.database() as db:
            at = s.now()
            version = archive_version(db, row) if row["pack_id"] else None
            if version:
                vid, kind, note = version["id"], "重复", ""
            else:
                if row["pack_id"]:
                    prepare_archive(db, row, path)
                vid, kind, note = ingest(db, row, path, at, seq)
            if s.deadline(at) != s.deadline(s.now()):
                # Recompute retention for the actual day of successful commit.
                raise InterruptedError("跨日导入重新计算到期时间")
            db.execute(
                "UPDATE files SET status='publishing',version=?,kind=?,note=?,error='' WHERE id=?",
                (vid, kind, note, row["id"]),
            )
            db.execute(
                "UPDATE publication SET committed=?,preparing=0,preparing_file=NULL",
                (seq,),
            )
    except Exception as exc:
        paused = isinstance(exc, storage.InsufficientSpace) or s.disk_full(exc)
        cleanup_pieces()
        with s.database() as db:
            status = (
                "queued" if paused or isinstance(exc, InterruptedError) else "failed"
            )
            db.execute(
                "UPDATE files SET status=?,error=? WHERE id=?",
                (
                    status,
                    "磁盘空间不足，等待释放空间后重试" if paused else str(exc)[:1000],
                    row["id"],
                ),
            )
        synchronize()
        if paused:
            raise storage.InsufficientSpace("磁盘空间不足，等待释放空间后重试") from exc
        return True
    synchronize()
    path.unlink(missing_ok=True)
    if row["pack_id"]:
        with s.database() as db:
            archive.release_pack(db, row["pack_id"])
    return True


def live_span(db, version, line, at, offset=None):
    """Never join original bytes across an expired gap or redirect an expired line."""
    rows = db.execute(
        """SELECT p.*, v.lines AS last_line FROM pieces p JOIN versions v ON v.id=p.id
           WHERE p.gen=? AND p.start<? ORDER BY p.start""",
        (version["gen"], version["size"]),
    )
    for live, group in groupby(rows, lambda p: p["expiry"] > at):
        if live:
            span = list(group)
            if offset is not None:
                if span[0]["start"] <= offset < span[-1]["stop"]:
                    return span
            elif span[0]["line"] <= line <= span[-1]["last_line"]:
                return span
    if not version["size"] or line > version["lines"]:
        return []
    raise LookupError("请求的原文范围已过期")


def read_raw(version, line=1, count=20, offset=None, at=None, *, byte_limit=None):
    if line < 1 or count < 1 or offset is not None and offset < 0:
        raise ValueError("行号或偏移量无效")
    at = (at or s.now()).timestamp()
    with s.database() as db:
        v = db.execute("SELECT * FROM versions WHERE id=?", (version,)).fetchone()
        if not v:
            raise ValueError("分卷版本不存在")
        live = live_span(db, v, line, at, offset)
        anchor = db.execute(
            "SELECT line,pos FROM anchors WHERE gen=? AND line<=? ORDER BY line DESC LIMIT 1",
            (v["gen"], line),
        ).fetchone()
        base_line, base_pos = anchor if anchor else (1, 0)
    result = bytearray()
    next_pos = None
    if offset is not None:
        base_line, base_pos = line, offset
    limit_line = line + min(count, 200)
    budget = min(byte_limit or s.READ_BYTES, s.READ_BYTES)
    n = base_line
    for p in live:
        pos = max(p["start"], base_pos)
        if pos >= p["stop"]:
            continue
        if pos == p["start"]:
            n = p["line"]
        try:
            stream = log_files.path("pieces", p["id"]).open("rb")
        except FileNotFoundError:
            raise LookupError("原文已清理或过期") from None
        with stream as f:
            f.seek(pos - p["start"])
            while pos < p["stop"]:
                if n >= limit_line or len(result) >= budget:
                    next_pos = pos
                    break
                chunk = f.readline(min(65536, p["stop"] - pos, budget - len(result)))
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


def cleanup_pieces():
    with s.database() as db:
        # Files prepared by an interrupted transaction may have no committed manifest.
        for path in log_files.entries("pieces"):
            if not re.fullmatch(r"[a-f0-9]{64}(\.tmp)?", path.name):
                continue
            if not db.execute(
                "SELECT 1 FROM pieces WHERE id=?", (path.name,)
            ).fetchone():
                path.unlink(missing_ok=True)


def cleanup(at=None):
    stamp = (at or s.now()).timestamp()
    cleanup_pieces()
    with s.database() as db:
        for p in db.execute("SELECT id FROM pieces WHERE expiry<=?", (stamp,)):
            log_files.path("pieces", p[0]).unlink(missing_ok=True)
        cutoff = stamp - s.KEEP * 86400
        db.execute("DELETE FROM archive_manifests WHERE created<?", (cutoff,))
        db.execute(
            "UPDATE files SET status='rejected',error='暂存文件已过期，请重新上传' WHERE created<? AND status IN ('preview','failed')",
            (cutoff,),
        )
    archive.cleanup_inputs()
    if index.read_only():
        return
    removed = index.request(
        "POST",
        "/" + index.INDEX + "/_delete_by_query?conflicts=proceed&refresh=true",
        json={"query": {"range": {"expires": {"lte": index.instant(stamp)}}}},
    )
    if removed.get("deleted"):
        with s.database() as db:
            reclaim.schedule(db)


def batch_page(db, before, limit, project="", match="", file_args=()):
    """Select the page first, then count all its files, including nonmatching ones."""
    conditions = []
    args = []
    if project:
        conditions.append("b.project=?")
        args.append(projects.resolve(db, project))
    if before:
        conditions.append(
            "(b.created,b.id)<(SELECT created,id FROM batches WHERE id=?)"
        )
        args.append(before)
    if match:
        conditions.append(
            f"EXISTS (SELECT 1 FROM files f WHERE f.batch=b.id AND {match})"
        )
    where = "WHERE " + " AND ".join(conditions) if conditions else ""
    rows = db.execute(
        f"""SELECT b.id, b.project project_key, COALESCE(p.name, b.project) project, b.created,
                 b.id IN (SELECT batch FROM cleanup_batches) deleting,
                 b.id IN (SELECT batch FROM batch_deletions) deleting_all,
                 count(f.id) files, SUM(f.status='done') done,
                 SUM(f.status IN ('failed','rejected')) failed,
                 SUM(f.status='preview') pending
          FROM (SELECT * FROM batches b {where} ORDER BY created DESC, id DESC LIMIT ?) b
          LEFT JOIN projects p ON p.project_key=b.project
          LEFT JOIN files f ON f.batch=b.id
          GROUP BY b.id ORDER BY b.created DESC, b.id DESC""",
        (*args, *file_args, limit),
    )
    return [dict(r) for r in rows]


def list_batches(project="", shop="", tags=None, before="", limit=10):
    """Return compact samples of actual assignments, including deleted choices."""
    limit = max(1, min(25, limit))
    clauses = []
    file_args = []
    if shop:
        clauses.append("f.shop=?")
        file_args.append(shop)
    for tag in index.requested_tags({"tags": tags or []}):
        clauses.append("EXISTS (SELECT 1 FROM json_each(f.tags) WHERE value=?)")
        file_args.append(tag)
    match = " AND ".join(clauses)
    rows = []
    used = 0
    with s.database() as db:
        db.execute("BEGIN")
        pages = batch_page(db, before, limit + 1, project, match, file_args)
        for batch in pages[:limit]:
            samples = db.execute(
                f"""SELECT f.shop,f.tags,count(*) AS files
               FROM files f WHERE f.batch=? AND {match or "1"}
               GROUP BY f.shop,f.tags ORDER BY files DESC,f.shop,f.tags LIMIT 4""",
                (batch["id"], *file_args),
            ).fetchall()
            row = {
                **batch,
                "created": s.datetime.fromtimestamp(batch["created"], s.ZONE).isoformat(
                    timespec="seconds"
                ),
                "assignments": [
                    {
                        "shop": r["shop"],
                        "tags": json.loads(r["tags"]),
                        "files": r["files"],
                    }
                    for r in samples[:3]
                ],
                "more_assignments": len(samples) > 3,
            }
            used += len(json.dumps(row, ensure_ascii=False).encode())
            if rows and used > 20000:
                break
            rows.append(row)
    return {
        "batches": rows,
        "next": rows[-1]["id"] if rows and len(pages) > len(rows) else None,
    }


def context(version, line, before=3, after=3):
    """Resolve physical line to a logical record in precisely this version."""
    if line < 1 or not 0 <= before <= 10 or not 0 <= after <= 10:
        raise ValueError("行号从 1 开始，前后各可读 0 至 10 条记录")
    at = s.now()
    with s.database() as db:
        v = db.execute("SELECT * FROM versions WHERE id=?", (version,)).fetchone()
        if not v or line > v["lines"]:
            raise ValueError("分卷版本或行号不存在")
        live = live_span(db, v, line, at.timestamp())
        first = live[0]["line"]
        stop = live[-1]["stop"]
        starts = [
            r[0]
            for r in db.execute(
                """SELECT line FROM anchors
          WHERE gen=? AND line BETWEEN ? AND ? AND pos<? ORDER BY line DESC LIMIT ?""",
                (v["gen"], first, line, stop, before + 1),
            )
        ][::-1]
        # An expired prefix can leave a continuation without its original header.
        if len(starts) <= before and (not starts or starts[0] > first):
            starts.insert(0, first)
        focus = starts[-1]
        following = [
            r[0]
            for r in db.execute(
                """SELECT line FROM anchors
          WHERE gen=? AND line>? AND pos<? ORDER BY line LIMIT ?""",
                (v["gen"], line, stop, after + 1),
            )
        ]
        starts.extend(following[:after])
        starts.append(
            following[after] if len(following) > after else live[-1]["last_line"] + 1
        )
    records = []
    for start, end in zip(starts, starts[1:]):
        part = read_raw(
            version,
            start,
            end - start,
            at=at,
            byte_limit=900 if start == focus else 480,
        )
        records.append(
            {
                "line": start,
                "last_line": end - 1,
                "focus": start == focus,
                "evidence": f"{version}/{start}",
                "preview": part["text"],
                "truncated": bool(part["next"] and part["next"]["line"] < end),
            }
        )
    return {"version": version, "line": line, "records": records}
