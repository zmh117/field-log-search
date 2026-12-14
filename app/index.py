import json
import os

import httpx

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


def initialize():
    if client.head("/" + INDEX).status_code == 200:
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
        message={"type": "wildcard"}, preview={"type": "text", "index": False}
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


def search(terms=(), filters=None, limit=20, after=None, since=None, until=None):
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
        }:
            raise ValueError("不支持的筛选字段")
        if isinstance(value, list):
            if field != "tags" or len(value) > 25:
                raise ValueError("仅 tags 支持列表，最多 25 个标签")
            fs.extend({"term": {"tags": tag}} for tag in set(value) if tag)
        elif value:
            fs.append({"term": {field: value}})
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
    count = min(max(int(limit), 1), 50)
    body = {
        "size": count,
        "track_total_hits": True,
        "query": {"bool": q},
        "sort": [
            {"event_time": {"order": "asc", "missing": "_last"}},
            {"record_id": "asc"},
        ],
    }
    if not terms:
        body["_source"] = {"excludes": ["message"]}
    if after:
        body["search_after"] = after
    found = request("POST", "/" + ALIAS + "/_search", json=body)["hits"]
    hits = []
    used = 0
    for item in found["hits"]:
        doc = item["_source"]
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
        length = len(json.dumps(doc, ensure_ascii=False).encode())
        if hits and used + length > 20000:
            break
        used += length
        hits.append(doc)
    return {
        "total": found["total"]["value"],
        "hits": hits,
        "next": found["hits"][len(hits) - 1]["sort"]
        if hits and (len(hits) < len(found["hits"]) or len(hits) == count)
        else None,
    }
