import json
import os
from datetime import datetime

import httpx

from . import settings as s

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
    request(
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


def initialize():
    if client.head("/" + INDEX).status_code == 200:
        mapping = request("GET", f"/{INDEX}/_mapping")[INDEX]["mappings"]
        if "deliveries" not in mapping["properties"]:
            request(
                "PUT",
                f"/{INDEX}/_mapping",
                json={"properties": {"deliveries": DELIVERIES}},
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
        deliveries=DELIVERIES,
    )
    request(
        "PUT",
        "/" + INDEX,
        json={
            "settings": {"number_of_shards": 1, "number_of_replicas": 0},
            "mappings": {"dynamic": "strict", "properties": fields},
            "aliases": {ALIAS: {"filter": visibility(0)}},
        },
    )


def bulk(operations):
    buffer = bytearray()

    def flush():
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


def parts(message):
    # Limit the Lucene term size and overlap enough for the maximum accepted literal.
    return [message[i : i + 7000] for i in range(0, len(message), 6744)] or [""]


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
    terms = [t for t in terms if t]
    if len(terms) > 20 or any(len(t) > 256 for t in terms):
        raise ValueError("每次最多 20 个关键词，每词最多 256 字符")
    fs = []
    for field, value in (filters or {}).items():
        if field not in {
            "project",
            "shop",
            "tags",
            "batches",
            "process",
            "instance",
            "level",
            "file",
            "tid",
            "source_path",
        }:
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
):
    terms = [t for t in terms if t]
    scope = query(terms, filters, since, until)
    if timeline:
        scope["bool"]["filter"].append({"exists": {"field": "event_time"}})
    count = min(max(int(limit), 1), 50)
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
    body["_source"] = {"excludes": ["batches", "tags"] + ([] if terms else ["message"])}
    if after:
        body["search_after"] = after
    found = request("POST", "/" + ALIAS + "/_search", json=body)["hits"]
    hits = []
    used = 0
    tags = set(requested_tags(filters))
    batch = (filters or {}).get("batches")
    for item in found["hits"][:count]:
        doc = item["_source"]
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
        if terms:
            for piece in chunks:
                pos = min((piece.find(t) for t in terms if t in piece), default=-1)
                if pos >= 0:
                    doc["preview"] = piece[max(0, pos - 60) : pos + 240]
                    break
        for key in (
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
            doc = {
                k: doc[k]
                for k in (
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
                )
            }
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


ERROR_LEVELS = {"terms": {"level": ["ERROR", "FATAL", "CRITICAL"]}}
GROUPS = {
    "project",
    "shop",
    "process",
    "instance",
    "level",
    "tid",
    "file",
    "source_path",
}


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


def error_groups():
    # Explicit priority makes counts disjoint even for a timeout during a connection failure.
    rules = {
        "唯一键冲突": ["duplicate entry", "duplicate key", "唯一键冲突"],
        "死锁": ["deadlock", "死锁"],
        "超时": ["timeout", "timed out", "超时"],
        "连接异常": ["connection refused", "connection reset", "连接失败", "连接断开"],
    }
    result = {}
    earlier = []
    for name, words in rules.items():
        hit = {
            "bool": {
                "should": [
                    {
                        "wildcard": {
                            "message": {
                                "value": "*" + word + "*",
                                "case_insensitive": True,
                            }
                        }
                    }
                    for word in words
                ]
            }
        }
        result[name] = {"bool": {"filter": [hit], "must_not": earlier.copy()}}
        earlier.append(hit)
    return {
        "filters": {
            "filters": result,
            "other_bucket_key": "未分类",
            "other_bucket": True,
        }
    }


def aggregate(group_by, terms=(), filters=None, since=None, until=None, limit=10):
    limit = max(1, min(limit, 25))
    scope = query(terms, filters, since, until)
    if group_by == "error_type":
        scope["bool"]["filter"].append(ERROR_LEVELS)
        total, a = summary(scope, {"groups": error_groups()})
        rows = sorted(
            (
                {"key": k, "count": b["doc_count"]}
                for k, b in a["groups"]["buckets"].items()
                if b["doc_count"]
            ),
            key=lambda row: (-row["count"], row["key"]),
        )
    elif group_by in GROUPS:
        total, a = summary(
            scope, {"groups": {"terms": {"field": group_by, "size": limit + 1}}}
        )
        rows = buckets(a["groups"]["buckets"])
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
        "groups": page,
        "truncated": len(rows) > len(page),
    }
