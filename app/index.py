import json
import os
from datetime import datetime, timedelta

import httpx

from . import mes, projects, settings as s

URL = os.getenv("SEARCH_URL", "http://127.0.0.1:19228").rstrip("/")
INDEX = "field-records-v1"
ALIAS = "field-logs"
client = httpx.Client(base_url=URL, timeout=90, trust_env=False)


def request(method, path, **kwargs):
    r = client.request(method, path, **kwargs)
    r.raise_for_status()
    payload = r.json() if r.content else {}
    if (
        payload.get("failures")
        or payload.get("timed_out")
        or payload.get("_shards", {}).get("failed")
    ):
        raise RuntimeError("检索节点未能完整处理请求，请重试")
    return payload


FOREVER = 2**53 - 1


def visibility(seq):
    return {
        "bool": {
            "filter": [
                {"range": {"expires": {"gt": "now"}}},
                {"range": {"valid_from": {"lte": "now"}}},
                {"range": {"introduced": {"lte": seq}}},
                {"range": {"retired": {"gt": seq}}},
            ]
        }
    }


def publish(seq):
    request(
        "POST",
        "/_aliases",
        json={
            "actions": [
                {"add": {"index": INDEX, "alias": ALIAS, "filter": visibility(seq)}}
            ]
        },
    )


def rollback(seq):
    request("POST", "/" + INDEX + "/_refresh")
    removed = request(
        "POST",
        "/" + INDEX + "/_delete_by_query?refresh=true",
        json={"query": {"term": {"introduced": seq}}},
    )
    request(
        "POST",
        "/" + INDEX + "/_update_by_query?refresh=true",
        json={
            "query": {"term": {"retired": seq}},
            "script": {
                "source": "ctx._source.retired=params.v",
                "params": {"v": FOREVER},
            },
        },
    )
    return removed.get("deleted", 0)


def supersede(gen, start, seq):
    request(
        "POST",
        "/" + INDEX + "/_update_by_query?refresh=true",
        json={
            "query": {
                "bool": {
                    "filter": [
                        {"term": {"gen": gen}},
                        {"term": {"record_start": start}},
                        {"term": {"retired": FOREVER}},
                        {"range": {"introduced": {"lt": seq}}},
                    ]
                }
            },
            "script": {"source": "ctx._source.retired=params.v", "params": {"v": seq}},
        },
    )


DELIVERIES = {
    "type": "nested",
    "properties": {"batch": {"type": "keyword"}, "tags": {"type": "keyword"}},
}


def read_only():
    info = request(
        "GET",
        f"/{INDEX}/_settings/index.blocks.*?flat_settings=true",
        timeout=5,
    )
    settings = info.get(INDEX, {}).get("settings", {})
    return any(
        str(settings.get("index.blocks." + key)).lower() == "true"
        for key in ("read_only_allow_delete", "read_only", "write")
    )


def initialize():
    # Even a small batch can account for most bytes in a shared segment.
    expunge = {"index.merge.policy.expunge_deletes_allowed": 0}
    extra = {k: {"type": "keyword", "ignore_above": 512} for k in mes.KEYS}
    extra.update(deliveries=DELIVERIES, mes_version={"type": "integer"})
    if client.head("/" + INDEX).status_code == 200:
        request("PUT", f"/{INDEX}/_settings", json=expunge)
        mapping = request("GET", f"/{INDEX}/_mapping")[INDEX]["mappings"]
        missing = {k: v for k, v in extra.items() if k not in mapping["properties"]}
        if missing:
            request(
                "PUT",
                f"/{INDEX}/_mapping",
                json={"properties": missing},
            )
        return
    keywords = (
        "project",
        "shop",
        "tags",
        "batches",
        "process",
        "instance",
        "file",
        "version",
        "gen",
        "tid",
        "level",
        "encoding",
        "record_id",
        "source_path",
        "evidence",
    )
    fields = {key: {"type": "keyword", "ignore_above": 2048} for key in keywords}
    fields.update(
        {
            key: {"type": "long"}
            for key in (
                "line",
                "last_line",
                "offset",
                "source_line",
                "introduced",
                "retired",
                "record_start",
            )
        }
    )
    fields.update(
        {key: {"type": "date"} for key in ("event_time", "valid_from", "expires")}
    )
    fields.update(
        message={"type": "wildcard"},
        preview={"type": "text", "index": False},
        **extra,
    )
    request(
        "PUT",
        "/" + INDEX,
        json={
            "settings": {"number_of_shards": 1, "number_of_replicas": 0, **expunge},
            "mappings": {"dynamic": "strict", "properties": fields},
            "aliases": {ALIAS: {"filter": visibility(0)}},
        },
    )


def bulk(operations):
    from . import storage

    buffer = bytearray()

    def flush():
        storage.check_bulk(len(buffer))
        result = request(
            "POST",
            "/_bulk",
            content=bytes(buffer),
            headers={"Content-Type": "application/x-ndjson"},
        )
        for item in result["items"]:
            op, data = next(iter(item.items()))
            if data["status"] >= 300 and not (op == "delete" and data["status"] == 404):
                raise RuntimeError(str(data.get("error", data["status"]))[:600])
        buffer.clear()

    for op, key, document in operations:
        for part in [{op: {"_index": INDEX, "_id": key}}] + (
            [document] if document is not None else []
        ):
            buffer.extend(
                json.dumps(part, ensure_ascii=False, separators=(",", ":")).encode()
                + b"\n"
            )
        if len(buffer) >= 2_000_000:
            flush()
    if buffer:
        flush()
    request("POST", "/" + INDEX + "/_refresh")


def instant(ts):
    return int(ts * 1000)


OVERLAP = 256


def parts(message):
    # Limit the Lucene term size and overlap enough for the maximum accepted literal.
    return [message[i : i + 7000] for i in range(0, len(message), 7000 - OVERLAP)] or [
        ""
    ]


def restore_analysis():
    """Backfill retained versions in bounded batches. OpenSearch updates only derived fields."""
    scope = {
        "bool": {
            "filter": [
                {"term": {"retired": FOREVER}},
                {"range": {"expires": {"gt": "now"}}},
            ],
            "must_not": [{"term": {"mes_version": mes.VERSION}}],
        }
    }
    page = request(
        "POST",
        f"/{INDEX}/_search?scroll=3m",
        json={
            "query": scope,
            "sort": ["_doc"],
            "size": 500,
            "_source": ["message", "level"],
        },
    )
    scroll = page.get("_scroll_id")

    def updates():
        nonlocal page, scroll
        while page["hits"]["hits"]:
            for hit in page["hits"]["hits"]:
                source = hit["_source"]
                chunks = source["message"]
                text = chunks[0] + "".join(chunk[OVERLAP:] for chunk in chunks[1:])
                yield "update", hit["_id"], {"doc": mes.analyze(text, source["level"])}
            page = request(
                "POST", "/_search/scroll", json={"scroll_id": scroll, "scroll": "3m"}
            )
            scroll = page["_scroll_id"]

    try:
        if page["hits"]["hits"]:
            bulk(updates())
    finally:
        if scroll:
            request("DELETE", "/_search/scroll", json={"scroll_id": [scroll]})


def normalize(filters):
    out = {}
    for field, value in (filters or {}).items():
        field = mes.NAMES.get(field.lower(), field)
        if field in out and out[field] != value:
            raise ValueError("同一筛选字段指定了不同的值")
        out[field] = value
    return out


def requested_tags(filters):
    tags = (filters or {}).get("tags", [])
    if isinstance(tags, str):
        tags = [tags]
    if len(tags) > 25 or any(not tag.strip() or len(tag) > 80 for tag in tags):
        raise ValueError("最多 25 个标签，每个标签为 1 至 80 字")
    return sorted({tag.strip() for tag in tags})


def delivery_query(filters):
    parts = [{"term": {"deliveries.tags": tag}} for tag in requested_tags(filters)]
    batch = (filters or {}).get("batches")
    if batch:
        parts.append({"term": {"deliveries.batch": batch}})
    return {"bool": {"filter": parts}} if parts else {"match_all": {}}


def query(terms=(), filters=None, since=None, until=None):
    filters = normalize(filters)
    terms = [t for t in terms if t]
    if len(terms) > 20 or any(len(t) > 256 for t in terms):
        raise ValueError("每次最多 20 个关键词，每词最多 256 字符")
    fs = []
    for field, value in (filters or {}).items():
        if field not in GROUPS | {"tags", "batches"}:
            raise ValueError("不支持的筛选字段")
        if field == "tags":
            continue
        if isinstance(value, list):
            if field != "process" or not 1 <= len(value) <= 25 or not all(value):
                raise ValueError(
                    "仅 tags 和 process 支持列表，进程列表需指定 1 至 25 项"
                )
            fs.append({"terms": {field: value}})
        elif value and field != "batches":
            if field == "project":
                value = projects.key(value)
            fs.append({"term": {field: value}})
    if filters and (filters.get("tags") or filters.get("batches")):
        fs.append(
            {
                "nested": {
                    "path": "deliveries",
                    "query": delivery_query(filters),
                    "score_mode": "none",
                }
            }
        )
    if since or until:
        fs.append(
            {
                "range": {
                    "event_time": {
                        k: v for k, v in (("gte", since), ("lte", until)) if v
                    }
                }
            }
        )
    q = {"filter": fs}
    if terms:
        q["minimum_should_match"] = 1
        q["should"] = [
            {
                "wildcard": {
                    "message": {
                        "value": "*"
                        + t.replace("\\", "\\\\")
                        .replace("*", "\\*")
                        .replace("?", "\\?")
                        + "*"
                    }
                }
            }
            for t in terms
        ]
    return {"bool": q}


def search(
    terms=(),
    filters=None,
    limit=20,
    after=None,
    since=None,
    until=None,
    *,
    timeline=False,
    include_related=False,
):
    filters = normalize(filters)
    terms = [t for t in terms if t]
    scope = query(terms, filters, since, until)
    if timeline:
        scope["bool"]["filter"].append({"exists": {"field": "event_time"}})
    count = min(max(int(limit), 1), 10 if include_related else 50)
    body = {
        "size": count + 1,
        "track_total_hits": True,
        "query": scope,
        "sort": [
            {"event_time": {"order": "asc", "missing": "_last"}},
            {"gen": "asc"},
            {"line": "asc"},
            {"record_id": "asc"},
        ],
    }
    body["_source"] = {
        "excludes": ["batches", "tags"]
        + ([] if terms and not include_related else ["message"])
    }
    if after:
        body["search_after"] = after
    try:
        found = request("POST", "/" + ALIAS + "/_search", json=body)["hits"]
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 404:
            raise
        with s.database() as db:
            if db.execute("SELECT 1 FROM versions LIMIT 1").fetchone():
                raise
        return {"total": 0, "hits": [], "next": None}
    hits = []
    used = 0
    tags = set(requested_tags(filters))
    batch = (filters or {}).get("batches")
    names = projects.names() if found["hits"] else {}
    for item in found["hits"][:count]:
        doc = item["_source"]
        doc["project"] = names.get(doc["project"], doc["project"])
        # Choose an actual matching assignment. Flattened fields are only for Discover.
        matches = [
            d
            for d in doc.pop("deliveries", [])
            if (not batch or batch == d["batch"]) and tags.issubset(d["tags"])
        ]
        if not matches:
            raise RuntimeError("批次归属尚未就绪，请稍后重试")
        doc["batch_id"] = matches[0]["batch"]
        doc["tags"] = matches[0]["tags"]
        if len(matches) > 1:
            doc["matching_deliveries"] = len(matches)
        chunks = doc.pop("message", [])
        if terms and not include_related:
            for piece in chunks:
                pos = min((piece.find(t) for t in terms if t in piece), default=-1)
                if pos >= 0:
                    doc["preview"] = piece[max(0, pos - 60) : pos + 240]
                    break
        if (
            timeline
            and include_related
            and doc.get("event") == "命令请求"
            and doc.get("tid")
        ):
            doc["related"], doc["related_status"] = related_events(doc, filters, until)
        for key in (
            "mes_version",
            "valid_from",
            "expires",
            "gen",
            "offset",
            "record_id",
            "batches",
            "record_start",
            "introduced",
            "retired",
        ):
            doc.pop(key, None)
        if timeline:
            keys = (
                "event_time",
                "project",
                "shop",
                "process",
                "instance",
                "level",
                "tid",
                "preview",
                "evidence",
                "line",
                "version",
                "batch_id",
                "related",
                "related_status",
                "source_line",
                "source_path",
            )
            doc = {k: v for k, v in doc.items() if k in keys or k in mes.KEYS}
            if include_related:
                # Only expose evidence coordinates and structured fields in the compact view.
                doc.pop("preview", None)
        length = len(json.dumps(doc, ensure_ascii=False).encode())
        if hits and used + length > 20000:
            break
        used += length
        hits.append(doc)
    return {
        "total": found["total"]["value"],
        "hits": hits,
        "next": found["hits"][len(hits) - 1]["sort"]
        if hits and len(hits) < len(found["hits"])
        else None,
    }


ERROR_LEVELS = {"terms": {"level": list(mes.ERRORS)}}
GROUPS = {
    "project",
    "shop",
    "process",
    "instance",
    "level",
    "tid",
    "file",
    "source_path",
    "source_line",
} | mes.KEYS


def summary(scope, aggs):
    result = request(
        "POST",
        f"/{ALIAS}/_search",
        json={"size": 0, "track_total_hits": True, "query": scope, "aggs": aggs},
    )
    return result["hits"]["total"]["value"], result["aggregations"]


def buckets(rows):
    return [
        {"key": row["key"], "count": row.get("records", row)["doc_count"]}
        for row in rows
    ]


def overview(terms=(), filters=None, since=None, until=None):
    """One round trip, no log bodies or raw messages."""
    total, a = summary(
        query(terms, filters, since, until),
        {
            "start": {"min": {"field": "event_time"}},
            "end": {"max": {"field": "event_time"}},
            "timed": {"value_count": {"field": "event_time"}},
            "errors": {"filter": ERROR_LEVELS},
            "levels": {"terms": {"field": "level", "size": 12}},
            "processes": {"terms": {"field": "process", "size": 10}},
        },
    )

    def time_of(name):
        ts = a[name]["value"]
        return (
            datetime.fromtimestamp(ts / 1000, s.ZONE).isoformat(timespec="milliseconds")
            if ts is not None
            else None
        )

    return {
        "total": total,
        "first_event": time_of("start"),
        "last_event": time_of("end"),
        "without_time": total - a["timed"]["value"],
        "errors": a["errors"]["doc_count"],
        "levels": buckets(a["levels"]["buckets"]),
        "processes": buckets(a["processes"]["buckets"]),
        "other_process_records": a["processes"]["sum_other_doc_count"],
    }


def aggregate(group_by, terms=(), filters=None, since=None, until=None, limit=10):
    limit = max(1, min(limit, 25))
    scope = query(terms, filters, since, until)
    group_by = mes.NAMES.get(group_by.lower(), group_by)
    if group_by in ("error_type", "log_template"):
        scope["bool"]["filter"].append(ERROR_LEVELS)
    if group_by in GROUPS:
        total, a = summary(
            scope, {"groups": {"terms": {"field": group_by, "size": limit + 1}}}
        )
        rows = buckets(a["groups"]["buckets"])
        if group_by == "project":
            names = projects.names()
            for row in rows:
                row["key"] = names.get(row["key"], row["key"])
    elif group_by in ("tags", "batches") or group_by.startswith("tag:"):
        field = "batch" if group_by == "batches" else "tags"
        grouping = {
            "field": "deliveries." + field,
            "size": limit + 1,
            "order": {"records": "desc"},
        }
        if group_by.startswith("tag:"):
            name = group_by[4:].strip()
            if not name or len(name) > 32 or "=" in name:
                raise ValueError("请使用 tag:环境 这样的标签分组名")
            # Lucene regexp quotes a literal, including names containing metacharacters.
            grouping["include"] = '"' + (name + "=").replace('"', '"\\""') + '".*'
        # Apply the complete predicate again inside the nested scope, then count
        # distinct root records, not file deliveries.
        groups = {"terms": grouping, "aggs": {"records": {"reverse_nested": {}}}}
        matching = {"filter": delivery_query(filters), "aggs": {"groups": groups}}
        total, a = summary(
            scope,
            {
                "uploads": {
                    "nested": {"path": "deliveries"},
                    "aggs": {"matching": matching},
                }
            },
        )
        rows = buckets(a["uploads"]["matching"]["groups"]["buckets"])
    else:
        raise ValueError("不支持此分组字段")
    # Keep whole keys so a returned file path can be used directly as a filter.
    page = rows[:limit]
    while len(page) > 1 and len(json.dumps(page, ensure_ascii=False).encode()) > 20000:
        page.pop()
    return {
        "group_by": group_by,
        "total": total,
        **(
            {
                "with_field": sum(r["count"] for r in rows)
                + a["groups"]["sum_other_doc_count"]
            }
            if group_by in mes.KEYS
            else {}
        ),
        "groups": page,
        "truncated": len(rows) > len(page),
    }


def record_fields(hit):
    row = {k: v[0] for k, v in hit["fields"].items()}
    if row.get("event_time"):
        row["event_time"] = (
            datetime.fromisoformat(row["event_time"].replace("Z", "+00:00"))
            .astimezone(s.ZONE)
            .isoformat(timespec="milliseconds")
        )
    return row


def related_events(doc, filters, until):
    """Find nearby evidence, without attributing it to the command in the stored index."""
    fixed = {k: v for k, v in filters.items() if k in ("batches", "tags")}
    start = doc["event_time"]
    end = (datetime.fromisoformat(start) + timedelta(seconds=30)).isoformat()
    scope = query(filters=fixed, since=start, until=end)
    fs = scope["bool"]["filter"]
    fs.extend(
        [
            {"term": {"gen": doc["gen"]}},
            {"term": {"tid": doc["tid"]}},
            {"range": {"line": {"gt": doc["line"]}}},
            {"exists": {"field": "event"}},
        ]
    )
    if until:
        fs.append({"range": {"event_time": {"lte": until}}})
    fields = sorted(
        mes.KEYS
        | {
            "line",
            "last_line",
            "event_time",
            "level",
            "evidence",
            "source_line",
            "source_path",
        }
    )
    result = request(
        "POST",
        f"/{ALIAS}/_search",
        json={
            "size": 201,
            "query": scope,
            "sort": [{"line": "asc"}],
            "_source": False,
            "docvalue_fields": fields,
        },
    )
    events = []
    last_line = None
    for hit in result["hits"]["hits"]:
        r = record_fields(hit)
        if r["event"] == "命令请求":
            return events, "next_command"
        if any(
            r.get(k) and doc.get(k) and r[k] != doc[k]
            for k in ("task_id", "actual_position", "wo_code")
        ):
            return events, "different_object"
        if (
            events
            and last_line == r["line"] - 1
            and events[-1]["event"] == r["event"]
            and events[-1].get("log_template") == r.get("log_template")
            and events[-1].get("source_path") == r.get("source_path")
            and events[-1].get("source_line") == r.get("source_line")
            and r["level"] in mes.ERRORS
        ):
            events[-1]["repeat"] = events[-1].get("repeat", 1) + 1
        else:
            if len(events) >= 10:
                return events, "limit"
            events.append(r)
        last_line = r["last_line"]
        if r["event"] == "命令返回":
            return events, "response"
    return events, "limit" if len(result["hits"]["hits"]) >= 201 else "no_response"


MAX_ERRORS = 20000


def anomalies(
    terms=(), filters=None, since=None, until=None, limit=20, rare_first=False
):
    """Read only indexed coordinates and templates. A gap in physical lines breaks a run."""
    scope = query(terms, filters, since, until)
    scope["bool"]["filter"].append(ERROR_LEVELS)
    columns = [
        "source_path",
        "source_line",
        "log_template",
        "error_type",
        "event_time",
        "level",
        "tid",
        "last_line",
        "evidence",
    ]
    body = {
        "query": scope,
        "_source": False,
        "docvalue_fields": columns,
        "sort": [{"gen": "asc"}, {"line": "asc"}, {"record_id": "asc"}],
        "track_total_hits": True,
    }
    groups = {}
    scanned = 0
    previous = None
    while scanned < MAX_ERRORS:
        body["size"] = min(1000, MAX_ERRORS - scanned)
        hits = request("POST", f"/{ALIAS}/_search", json=body)["hits"]
        if not scanned:
            total = hits["total"]["value"]
        if not hits["hits"]:
            break
        for hit in hits["hits"]:
            r = record_fields(hit)
            gen, line, _ = hit["sort"]
            signature = (
                r.get("source_path"),
                r.get("source_line"),
                r["log_template"],
                r["level"],
            )
            if signature not in groups:
                groups[signature] = {
                    "source_path": signature[0],
                    "source_line": signature[1],
                    "template": signature[2],
                    "level": signature[3],
                    "error_type": r["error_type"],
                    "count": 0,
                    "runs": 0,
                    "max_run": 0,
                    "first_event": None,
                    "last_event": None,
                    "evidence": r["evidence"],
                }
            group = groups[signature]
            if previous != (signature, gen, r.get("tid"), line):
                group["runs"] += 1
                run = 0
            run += 1
            group["max_run"] = max(group["max_run"], run)
            group["count"] += 1
            previous = (signature, gen, r.get("tid"), r["last_line"] + 1)
            stamp = r.get("event_time")
            if stamp:
                if not group["first_event"] or stamp < group["first_event"]:
                    group.update(first_event=stamp, evidence=r["evidence"])
                if not group["last_event"] or stamp > group["last_event"]:
                    group["last_event"] = stamp
            scanned += 1
        if scanned >= total:
            break
        body["search_after"] = hits["hits"][-1]["sort"]
        body["track_total_hits"] = False
    rows = sorted(
        groups.values(),
        key=lambda g: (g["count"] if rare_first else -g["count"], g["template"]),
    )
    page = rows[: max(1, min(limit, 25))]
    while len(page) > 1 and len(json.dumps(page, ensure_ascii=False).encode()) > 20000:
        page.pop()
    return {
        "total": total,
        "scanned": scanned,
        "group_count": len(rows),
        "groups": page,
        "truncated": len(page) < len(rows) or scanned != total,
    }
