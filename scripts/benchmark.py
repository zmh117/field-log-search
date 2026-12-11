"""Run against a test deployment: import the four field logs while concurrent readers search them."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
from pathlib import Path
import statistics
import threading
import time
import uuid

import httpx


def checked(response):
    response.raise_for_status()
    return response.json()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:18760")
    parser.add_argument("--project", required=True)
    parser.add_argument("--shop", required=True)
    parser.add_argument("--logs", type=Path, default=Path("logs"))
    parser.add_argument("--readers", type=int, default=3)
    args = parser.parse_args()
    paths = sorted(args.logs.glob("*.log"))
    if len(paths) != 4 or not 1 <= args.readers <= 20:
        parser.error("使用四个真实分卷，并发数范围为 1 至 20")
    run = "基准-" + uuid.uuid4().hex[:10]
    selected = {"project": args.project, "shop": args.shop, "tags": run}
    probes = ["PITextCache", "QueryWOList", "CachedBatchRecord"]
    measures = []
    stop = threading.Event()
    errors = []
    with httpx.Client(base_url=args.url, timeout=90) as client, ExitStack() as stack:
        attached = [
            ("files", (p.name, stack.enter_context(p.open("rb")))) for p in paths
        ]
        start = time.perf_counter()
        bid = checked(
            client.post("/api/batches", data={"project": args.project}, files=attached)
        )["id"]
        files = checked(client.get("/api/batches/" + bid))["files"]
        submitted = time.perf_counter()
        assignments = [
            {"id": f["id"], "shop": args.shop, "tags": [run], "source_hint": run}
            for f in files
        ]
        checked(client.post("/api/batches/" + bid + "/confirm", json=assignments))

        def reader(worker):
            i = worker
            while not stop.is_set():
                try:
                    query = {
                        "terms": [probes[i % len(probes)]],
                        "filters": selected,
                        "limit": 10,
                    }
                    before = time.perf_counter()
                    response = client.post("/api/search", json=query)
                    checked(response)
                    measures.append(
                        ((time.perf_counter() - before) * 1000, len(response.content))
                    )
                    i += 1
                except Exception as exc:
                    errors.append(str(exc))
                    return
                stop.wait(0.2)

        with ThreadPoolExecutor(max_workers=args.readers) as pool:
            for i in range(args.readers):
                pool.submit(reader, i)
            try:
                while time.perf_counter() - submitted < 900:
                    batch = checked(client.get("/api/batches/" + bid))
                    if all(f["status"] == "done" for f in batch["files"]):
                        break
                    if any(
                        f["status"] in ("failed", "rejected") for f in batch["files"]
                    ):
                        raise RuntimeError(
                            [f["error"] for f in batch["files"] if f["error"]]
                        )
                    time.sleep(0.3)
                else:
                    raise TimeoutError(bid)
            finally:
                stop.set()
        ended = time.perf_counter()
        actual = checked(
            client.post("/api/search", json={"filters": selected, "limit": 1})
        )["total"]
        counts = {
            term: checked(
                client.post(
                    "/api/search",
                    json={"terms": [term], "filters": selected, "limit": 1},
                )
            )["total"]
            for term in probes
        }
        if counts != {
            "PITextCache": 13491,
            "QueryWOList": 772,
            "CachedBatchRecord": 756,
        }:
            raise RuntimeError(counts)
        if actual != 50289 or errors:
            raise RuntimeError((actual, errors))
    times = sorted(ms for ms, _ in measures)
    sizes = [n for _, n in measures]
    print(
        json.dumps(
            {
                "batch": bid,
                "source_bytes": sum(p.stat().st_size for p in paths),
                "records": actual,
                "term_counts": counts,
                "upload_seconds": round(submitted - start, 2),
                "index_seconds": round(ended - submitted, 2),
                "readers": args.readers,
                "terms": probes,
                "samples": len(times),
                "p95_ms": round(times[max(0, (len(times) * 95 + 99) // 100 - 1)], 1),
                "median_bytes": statistics.median(sizes),
                "max_bytes": max(sizes),
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
