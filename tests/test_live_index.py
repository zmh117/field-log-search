"""Run in the app container with FIELD_TEST_INDEX=1. Uses its own temporary index and ledger."""

import io
import json
import os
import tempfile
import unittest
import subprocess
import sys
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from app import archive, index, ledger, settings as s


@unittest.skipUnless(
    os.getenv("FIELD_TEST_INDEX") == "1", "需要显式指定现场检索验收实例"
)
class IndexIntegration(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        name = "field-test-" + s.uid()
        search_client = httpx.Client(base_url=index.URL, timeout=90, trust_env=False)
        self.addCleanup(search_client.close)
        for mock in [
            patch.object(index, "client", search_client),
            patch.object(index, "INDEX", name),
            patch.object(index, "ALIAS", name + "-live"),
            patch.object(s, "DATA", Path(tmp.name)),
        ]:
            mock.start()
            self.addCleanup(mock.stop)
        s.setup()
        index.initialize()
        self.addCleanup(index.request, "DELETE", "/" + name)
        self.project = next(iter(s.projects()))
        self.shop = "集成测试车间"

    def stage(self, data, shop=None):
        upload = SimpleNamespace(
            filename="c_run_TEST@instance-A_0.log", file=io.BytesIO(data)
        )
        bid = archive.preview([upload], self.project)
        with s.database() as db:
            db.execute(
                "UPDATE files SET shop=?,tags=?,status='queued' WHERE batch=?",
                (shop or self.shop, json.dumps(["验收"]), bid),
            )
        return bid

    def status(self, bid):
        with s.database() as db:
            return dict(
                db.execute("SELECT * FROM files WHERE batch=?", (bid,)).fetchone()
            )

    def test_nested_upload_through_http_and_duplicate_delivery(self):
        from fastapi.testclient import TestClient
        from app.main import app

        # This test drives the isolated ledger worker explicitly.
        client = TestClient(app)
        self.addCleanup(client.close)
        name = "c_run_TEST@nested-source_0.log"
        body = b"nested archive smoke test\n"
        inner = io.BytesIO()
        with zipfile.ZipFile(inner, "w") as pack:
            pack.writestr("logs/" + name, body)
        outer = io.BytesIO()
        with zipfile.ZipFile(outer, "w") as pack:
            pack.writestr("车间/进程.zip", inner.getvalue())
        versions = []
        for filename, contents, expected_path, kind in (
            ("现场.zip", outer.getvalue(), "车间/进程.zip/logs/" + name, "新增"),
            (name, body, name, "重复"),
        ):
            bid = (
                client.post(
                    "/api/batches",
                    data={"project": self.project},
                    files={"files": (filename, contents)},
                )
                .raise_for_status()
                .json()["id"]
            )
            batch = "/api/batches/" + bid
            (row,) = client.get(batch).raise_for_status().json()["files"]
            self.assertEqual((row["status"], row["path"]), ("preview", expected_path))
            client.post(
                batch + "/confirm",
                json=[{"id": row["id"], "shop": self.shop, "tags": ["内包验收"]}],
            ).raise_for_status()
            self.assertTrue(ledger.work_one())
            self.assertEqual(client.get(batch).json()["summary"], {kind: 1})
            query = {
                "terms": ["smoke test"],
                "filters": {"batches": bid, "tags": "内包验收"},
            }
            result = client.post("/api/search", json=query).raise_for_status().json()
            self.assertEqual(result["total"], 1)
            versions.append(result["hits"][0]["version"])
            raw = client.get("/api/raw/" + versions[-1]).raise_for_status().json()
            self.assertEqual(raw["text"], body.decode())
        self.assertEqual(versions[0], versions[1])

    def test_deleted_choices_do_not_change_index_or_evidence(self):
        from fastapi.testclient import TestClient
        from app.main import app

        client = TestClient(app)
        self.addCleanup(client.close)
        bid = (
            client.post(
                "/api/batches",
                data={"project": self.project},
                files={"files": ("probe.log", b"preserved\n")},
            )
            .raise_for_status()
            .json()["id"]
        )
        row = self.status(bid)
        path = "/api/batches/" + bid
        client.post(
            path + "/confirm",
            json=[
                {
                    "id": row["id"],
                    "shop": "观澜001",
                    "labels": {"环境": "生产", "基地": "深圳"},
                }
            ],
        ).raise_for_status()
        self.assertTrue(ledger.work_one())
        query = {"filters": {"shop": "观澜001", "tags": ["环境=生产", "基地=深圳"]}}
        before = client.post("/api/search", json=query).raise_for_status().json()
        self.assertEqual(before["total"], 1)
        self.assertEqual(
            index.search(filters={"tags": ["环境=生产", "基地=其他"]})["total"], 0
        )
        for item in [{"name": "车间", "value": "观澜001"}, {"name": "环境"}]:
            client.request("DELETE", "/api/labels", json=item).raise_for_status()
        s.setup()
        self.assertEqual(client.post("/api/search", json=query).json(), before)
        self.assertEqual(
            ledger.read_raw(before["hits"][0]["version"])["text"], "preserved\n"
        )

    def test_publication_retry_and_rotation(self):
        initial = b"[2026-09-01 01:00:00.000 tid=-2] [INFO] origin\n"
        bid = self.stage(initial)
        self.assertTrue(ledger.work_one())
        self.assertEqual(self.status(bid)["status"], "done")
        orig = index.search(["origin"])["hits"][0]
        addition = (
            b"[2026-09-02 02:00:00.000 tid=2] [ERROR] "
            + b"z" * 18000
            + b" new*?literal\n"
        )
        second = self.stage(initial + addition)
        bulk = index.bulk

        def interrupted(ops):
            bulk(ops)
            raise RuntimeError("模拟索引写完、文件事务提交前中断")

        with patch.object(index, "bulk", interrupted):
            ledger.work_one()
        self.assertEqual(self.status(second)["status"], "failed")
        self.assertEqual(index.search()["total"], 1)
        with s.database() as db:
            db.execute("UPDATE files SET status='queued' WHERE batch=?", (second,))
        ledger.work_one()
        self.assertEqual(self.status(second)["status"], "done")
        result = index.search(["new*?literal"], {"batches": second})
        self.assertEqual(result["total"], 1)
        self.assertIn("new*?literal", result["hits"][0]["preview"])
        self.assertEqual(index.search(["new*?literal"], {"batches": bid})["total"], 0)
        for _ in range(2):
            dup = self.stage(initial + addition)
            ledger.work_one()
            self.assertEqual(self.status(dup)["kind"], "重复")
        self.assertEqual(index.search()["total"], 2)
        rotation = self.stage(b"new generation\n")
        ledger.work_one()
        self.assertEqual(self.status(rotation)["kind"], "新分卷")
        self.assertEqual(ledger.read_raw(orig["version"])["text"], initial.decode())

    def test_retention_with_expired_prefix(self):
        first = b"[2026-01-01 01:00:00.000 tid=1] [INFO] very_old"
        day = s.now() - timedelta(days=90)
        bid = self.stage(first)
        with patch.object(s, "now", return_value=day):
            ledger.work_one()
        self.assertEqual(self.status(bid)["status"], "done")
        self.assertEqual(index.search()["total"], 0)
        addition = " 新增内容\n".encode()
        later = self.stage(first + addition)
        ledger.work_one()
        self.assertEqual(self.status(later)["status"], "done")
        ledger.cleanup()
        self.assertEqual(index.search(["very_old"])["total"], 0)
        self.assertEqual(index.search(["新增内容"])["total"], 1)
        self.assertEqual(
            ledger.read_raw(self.status(later)["version"])["text"], addition.decode()
        )
        with self.assertRaises(LookupError):
            ledger.read_raw(self.status(bid)["version"])

    def test_concurrent_uploads_and_worker_restart(self):
        data = b"[2026-12-02 01:00:00.000 tid=3] [INFO] restart probe\n"
        with ThreadPoolExecutor(max_workers=2) as pool:
            batches = list(pool.map(self.stage, [data, data]))
        # End the worker after an acknowledged OpenSearch write, before SQLite commit.
        child = """
import os, sys
from app import ledger, index
index.INDEX, index.ALIAS = sys.argv[1:]
bulk = index.bulk
def stop_after_bulk(ops):
    bulk(ops)
    os._exit(75)
index.bulk = stop_after_bulk
ledger.work_one()
"""
        result = subprocess.run(
            [sys.executable, "-c", child, index.INDEX, index.ALIAS],
            env={**os.environ, "FIELD_DATA": str(s.DATA)},
            timeout=45,
        )
        self.assertEqual(result.returncode, 75)
        self.assertEqual(index.search()["total"], 0)
        for _ in batches:
            self.assertTrue(ledger.work_one())
        self.assertFalse(ledger.work_one())
        rows = [self.status(bid) for bid in batches]
        self.assertCountEqual([r["kind"] for r in rows], ["新增", "重复"])
        self.assertEqual(rows[0]["version"], rows[1]["version"])
        self.assertEqual(index.search()["total"], 1)
        for bid in batches:
            hit = index.search(filters={"batches": bid})["hits"][0]
            self.assertEqual(ledger.read_raw(hit["version"])["text"], data.decode())
