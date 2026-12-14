"""Read-only replay of the same evidence questions against two MCP versions.

Local benchmark dependency only: pip install tiktoken==0.12.0
No log text or identifiers are written to the output.
"""

import argparse
import asyncio
from collections import Counter
import hashlib
import json
import re
import time

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
import tiktoken


def fingerprint(refs):
    return hashlib.sha256("\n".join(sorted(refs)).encode()).hexdigest()[:16]


def encode(item):
    return json.dumps(item, ensure_ascii=False, separators=(",", ":"))


async def run(session, args):
    enc = tiktoken.get_encoding("o200k_base")
    budget = {}
    answers = {}
    scope = {"project": args.project, "shop": args.shop}
    timing = {"since": args.since, "until": args.until}
    new = args.mode == "after"
    tools = await session.list_tools()
    if new != any(t.name == "get_log_anomalies" for t in tools.tools):
        raise RuntimeError("目标服务版本和测试模式不匹配")

    async def call(name, **kw):
        stats = budget.setdefault(section, Counter())
        start = time.perf_counter()
        res = await session.call_tool(name, kw)
        stats["ms"] += (time.perf_counter() - start) * 1000
        if res.isError:
            raise RuntimeError(f"{name} 调用失败")
        text = res.content[0].text
        stats.update(
            calls=1,
            arguments=len(enc.encode_ordinary(encode({"name": name, "arguments": kw}))),
            result=len(enc.encode_ordinary(text)),
            bytes=len(text.encode()),
        )
        return json.loads(text)

    async def pages(name, filters, terms, **kw):
        cursor = {}
        out = []
        while True:
            page = await call(
                name, filters=filters, terms=terms, limit=50, **kw, **cursor
            )
            out.extend(page["hits"])
            if not page["next"]:
                if len(out) != page["total"]:
                    raise ValueError("分页结果与命中数量不同")
                return out
            cursor = {"after": page["next"]}

    section = "scope"
    await call("list_import_batches", **scope)
    overview = await call("get_log_overview", filters=scope)
    answers["scope"] = [
        overview[k] for k in ("total", "errors", "first_event", "last_event")
    ]
    section = "error_locations"
    errors = dict(scope, level="ERROR")
    if new:
        out = await call("get_log_anomalies", filters=errors, limit=25)
        if out["truncated"] or out["scanned"] != out["total"]:
            raise ValueError("请缩小范围后比较完整样本")
        groups = Counter()
        for g in out["groups"]:
            key = (g["source_path"], g["source_line"])
            groups[key, "rows"] += g["count"]
            groups[key, "runs"] += g["runs"]
    else:
        all_errors = await pages("search_logs", errors, [])
        groups = Counter()
        prev = None
        for h in sorted(all_errors, key=lambda r: (r["version"], r["line"])):
            key = (h.get("source_path"), h.get("source_line"))
            groups[key, "rows"] += 1
            if prev != (key, h["version"], h["tid"], h["line"]):
                groups[key, "runs"] += 1
            prev = key, h["version"], h["tid"], h["last_line"] + 1
    answers[section] = sorted(
        [k[0].split("/")[-1], k[1], n, groups[k, "runs"]]
        for (k, t), n in groups.items()
        if t == "rows"
    )

    section = "responses"
    keys = ["rw_error_code", "error_code", "read_error"]
    counts = {key: Counter() for key in keys}
    if new:
        for key in keys:
            out = await call("aggregate_logs", filters=scope, group_by=key, limit=25)
            if out["truncated"]:
                raise ValueError("响应码分组超限")
            counts[key].update({r["key"]: r["count"] for r in out["groups"]})
        empty = (
            await call(
                "get_log_overview",
                filters=dict(scope, read_error="0", value_state="empty"),
            )
        )["total"]
    else:
        rows = await pages("get_log_timeline", scope, [f'"{key}"' for key in keys])
        empty = 0
        for r in rows:
            for k, v in re.findall(
                r'"(rw_error_code|error_code|read_error)"\s*:\s*(-?\d+)', r["preview"]
            ):
                counts[k][v] += 1
                if (
                    k == "read_error"
                    and v == "0"
                    and re.search(r'"value"\s*:\s*""', r["preview"])
                ):
                    empty += 1
    answers[section] = {**counts, "empty": empty}

    section = "task_cell"
    # Align a request, subsequent write failure, trace and response by their exact references.
    if new:
        hits = await pages(
            "get_log_timeline",
            dict(scope, task_id=args.task, actual_position=args.cell),
            [],
            include_related=True,
            **timing,
        )
        refs = [r["evidence"] for r in hits]
        refs.extend(
            e["evidence"]
            for r in hits
            for e in r.get("related", [])
            if e["event"] in ("变量写入失败", "轨迹写入成功", "命令返回")
        )
    else:
        hits = await pages("search_logs", scope, [args.cell], **timing)
        refs = []
        for r in hits:
            text = (
                await call(
                    "read_log",
                    version=r["version"],
                    line=r["line"],
                    count=r["last_line"] - r["line"] + 1,
                )
            )["text"]
            if args.task not in text or args.cell not in text:
                continue
            refs.append(r["evidence"])
            if "ExecuteTaskCmd protocol" not in text:
                continue
            later = await pages(
                "get_log_timeline",
                dict(scope, tid=r["tid"]),
                [
                    "ExecuteTaskCmd protocol",
                    "setValue FAILED",
                    "AddTrack succeed",
                    "ExecuteCmd returnData",
                ],
                since=r["event_time"],
                until=args.until,
            )
            for item in later:
                if item["version"] != r["version"] or item["line"] <= r["line"]:
                    continue
                if "ExecuteTaskCmd protocol" in item["preview"]:
                    break
                refs.append(item["evidence"])
                if "ExecuteCmd returnData" in item["preview"]:
                    break
    answers[section] = [len(refs), fingerprint(refs)]

    section = "work_order"
    if new:
        hits = await pages(
            "get_log_timeline",
            dict(scope, wo_code=args.work_order, task_id=args.task),
            [],
            **timing,
        )
        refs = [r["evidence"] for r in hits]
    else:
        hits = await pages("search_logs", scope, [args.work_order], **timing)
        refs = []
        for r in hits:
            text = r["preview"]
            if r["last_line"] != r["line"] or len(text) > 230:
                text = (
                    await call(
                        "read_log",
                        version=r["version"],
                        line=r["line"],
                        count=r["last_line"] - r["line"] + 1,
                    )
                )["text"]
            if re.search(
                r'"(?:woCode|wo_code)"\s*:\s*"' + re.escape(args.work_order) + '"', text
            ) and re.search(
                r'"(?:taskId|task_id)"\s*:\s*"?' + re.escape(args.task) + r"\b", text
            ):
                refs.append(r["evidence"])
    answers[section] = [len(refs), fingerprint(refs)]
    for row in budget.values():
        row["ms"] = round(row["ms"], 1)
        row["tokens"] = row["arguments"] + row["result"]
    return {
        "mode": args.mode,
        "tokenizer": enc.name,
        "answers": answers,
        "budget": budget,
        "total": sum(budget.values(), Counter()),
    }


async def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", choices=["before", "after"])
    p.add_argument("--url", default="http://127.0.0.1:18760/mcp")
    for key in ["project", "shop", "task", "cell", "work-order", "since", "until"]:
        p.add_argument("--" + key, required=True)
    args = p.parse_args()
    async with streamablehttp_client(args.url) as (rx, tx, _):
        async with ClientSession(rx, tx) as session:
            await session.initialize()
            result = await run(session, args)
            print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
