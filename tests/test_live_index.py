"""Run in the app container with FIELD_TEST_INDEX=1. Uses its own temporary index and ledger."""

import io
import json
import os
import random
import tempfile
import time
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

from app import (
    archive,
    deletion,
    index,
    ledger,
    log_files,
    projects,
    settings as s,
    storage,
)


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

    def stage(self, data, shop=None, *, tags=None, name="c_run_TEST@instance-A_0.log"):
        upload = SimpleNamespace(filename=name, file=io.BytesIO(data))
        bid = archive.preview([upload], self.project)
        with s.database() as db:
            db.execute(
                "UPDATE files SET shop=?,tags=?,status='queued' WHERE batch=?",
                (shop or self.shop, json.dumps(tags or ["验收"]), bid),
            )
        return bid

    def status(self, bid):
        with s.database() as db:
            return dict(
                db.execute("SELECT * FROM files WHERE batch=?", (bid,)).fetchone()
            )

    def test_delete_batch_preserves_other_deliveries_and_allows_fresh_import(self):
        from fastapi.testclient import TestClient
        from app.main import app

        client = TestClient(app)
        self.addCleanup(client.close)
        data = b"shared log\n"
        original = self.stage(
            data, tags=["first", "both"], name="old/c_run_TEST@instance-A_0.log"
        )
        repeat = self.stage(data, tags=["second", "both"])
        independent = self.stage(b"independent\n", shop="other")
        for _ in range(3):
            self.assertTrue(ledger.work_one())
        version = self.status(original)["version"]
        piece = s.DATA / "pieces" / version
        client.delete("/api/batches/" + original).raise_for_status()
        deletion.resume()
        self.assertFalse(ledger.list_batches(tags="first")["batches"])
        self.assertEqual(index.search(filters={"batches": original})["total"], 0)
        self.assertEqual(index.search(filters={"tags": "first"})["total"], 0)
        (hit,) = index.search(filters={"tags": "both"})["hits"]
        self.assertEqual((hit["batch_id"], hit["tags"]), (repeat, ["second", "both"]))
        self.assertEqual(hit["file"], self.status(repeat)["path"])
        self.assertEqual(ledger.read_raw(version)["text"], data.decode())
        client.delete("/api/batches/" + repeat).raise_for_status()
        deletion.resume()
        self.assertFalse(piece.exists())
        with self.assertRaises(ValueError):
            ledger.read_raw(version)
        (kept,) = index.search()["hits"]
        self.assertEqual(kept["batch_id"], independent)
        fresh = self.stage(data)
        self.assertTrue(ledger.work_one())
        self.assertEqual(self.status(fresh)["kind"], "新增")
        self.assertEqual(index.search(["shared"])["total"], 1)

    def test_bulk_cleanup_coalesces_shared_batches_and_reuses_empty_index(self):
        from fastapi.testclient import TestClient
        from app.main import app

        client = TestClient(app)
        self.addCleanup(client.close)
        ids = [self.stage(b"same log\n") for _ in range(2)]
        kept = self.stage(b"keep\n", shop="another")
        for _ in range(3):
            self.assertTrue(ledger.work_one())
        with patch.object(
            index, "request", side_effect=AssertionError("request must only queue")
        ):
            self.assertEqual(
                client.post("/api/cleanup", json={"ids": ids}).status_code, 202
            )
            self.assertCountEqual(client.get("/api/cleanup").json()["batches"], ids)
        s.setup()
        with patch.object(
            deletion, "restore_shared", side_effect=AssertionError("redundant rewrite")
        ):
            deletion.resume()
        self.assertEqual(index.search()["total"], 1)
        self.assertEqual(index.search()["hits"][0]["batch_id"], kept)
        self.assertFalse(client.get("/api/cleanup").json()["batches"])
        client.delete("/api/batches/" + kept).raise_for_status()
        with patch.object(index, "request", wraps=index.request) as requests:
            deletion.resume()
        self.assertFalse(
            any("_delete_by_query" in c.args[1] for c in requests.call_args_list)
        )
        self.assertEqual(index.search()["total"], 0)
        self.assertFalse(list((s.DATA / "pieces").iterdir()))
        self.stage(b"new log\n")
        self.assertTrue(ledger.work_one())
        self.assertEqual(index.search(["new log"])["total"], 1)

    def test_delete_append_recovers_previous_record_after_interruption(self):
        from app import deletion

        initial = b"[2026-12-01 08:10:10 tid=1] [INFO] initial\n"
        extended = initial + b"extra line\n[2026-12-01 08:10:11 tid=1] [INFO] second\n"
        first = self.stage(initial)
        added = self.stage(extended, tags=["append"])
        copy = self.stage(initial, tags=["copy"])
        for _ in range(3):
            self.assertTrue(ledger.work_one())
        version = self.status(first)["version"]
        suffix = self.status(added)["version"]
        deletion.delete_batch(first)
        self.assertEqual(index.search(["extra line"])["total"], 1)
        self.assertEqual(ledger.read_raw(suffix)["text"], extended.decode())

        with patch.object(deletion, "restore_shared", side_effect=RuntimeError("中断")):
            with self.assertRaisesRegex(RuntimeError, "中断"):
                deletion.delete_batch(added)
        s.setup()
        deletion.resume()
        self.assertEqual(index.search(["extra line"])["total"], 0)
        (hit,) = index.search()["hits"]
        self.assertEqual((hit["batch_id"], hit["version"]), (copy, version))
        self.assertEqual(ledger.read_raw(version)["text"], initial.decode())
        self.assertFalse((s.DATA / "pieces" / suffix).exists())
        again = self.stage(extended)
        self.assertTrue(ledger.work_one())
        self.assertEqual(self.status(again)["kind"], "追加")
        self.assertEqual(index.search()["total"], 2)
        self.assertEqual(ledger.read_raw(suffix)["text"], extended.decode())

    def test_cleanup_is_accepted_while_bulk_indexing_is_in_progress(self):
        from threading import Event

        bid = self.stage(b"currently indexing\n")
        queued = self.stage(b"do not index\n")
        writing = Event()
        release = Event()
        bulk = index.bulk

        def paused_bulk(ops):
            bulk(ops)
            writing.set()
            if not release.wait(8):
                raise TimeoutError("导入被阻塞")

        with (
            patch.object(index, "bulk", paused_bulk),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            task = pool.submit(ledger.work_one)
            try:
                self.assertTrue(writing.wait(5))
                request = pool.submit(
                    deletion.enqueue, [bid, queued], cancel_pending=True
                )
                request.result(timeout=2)
            finally:
                release.set()
            self.assertTrue(task.result(timeout=5))
        self.assertEqual(self.status(bid)["status"], "done")
        self.assertFalse(ledger.work_one())
        deletion.resume()
        self.assertFalse(ledger.list_batches()["batches"])
        self.assertEqual(index.search()["total"], 0)

    def test_cleanup_requested_during_disk_check_preempts_import(self):
        bid = self.stage(b"cancel while checking capacity\n")

        def checking():
            deletion.enqueue([bid], cancel_pending=True)
            return True

        self.assertFalse(ledger.work_one(can_start=checking))
        self.assertEqual(self.status(bid)["status"], "queued")
        deletion.resume()
        self.assertFalse(list((s.DATA / "incoming").iterdir()))
        self.assertEqual(index.search()["total"], 0)

    def test_host_removal_after_migration_and_restart(self):
        first = self.stage(b"move old log\n")
        ledger.work_one()
        old = self.status(first)["version"]
        waiting = self.stage(b"cancel old input\n")
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        log_files.attach(directory)
        self.addCleanup(log_files.attach, None)
        list(log_files.migrate())
        self.assertEqual((directory / "pieces" / old).read_text(), "move old log\n")
        self.assertFalse(list((s.DATA / "pieces").iterdir()))
        (directory / "incoming" / self.status(waiting)["id"]).unlink()
        log_files.reconcile()
        deletion.resume()
        kept = self.stage(b"preserve new log\n", shop="other")
        ledger.work_one()
        log_files.inventory()
        listing = (directory / "清单.tsv").read_text()
        self.assertIn("pieces/" + old, listing)
        self.assertIn(first, listing)
        self.assertIn(self.status(kept)["path"], listing)
        (directory / "pieces" / old).unlink()
        log_files.attach(directory)
        log_files.reconcile()
        self.assertEqual(deletion.status()["batches"], [first])
        deletion.resume()
        self.assertEqual(index.search()["total"], 1)
        self.assertEqual(
            ledger.read_raw(self.status(kept)["version"])["text"], "preserve new log\n"
        )
        with self.assertRaisesRegex(ValueError, "不匹配"):
            log_files.attach(self.enterContext(tempfile.TemporaryDirectory()))
        self.assertFalse(deletion.status()["batches"])

    def test_manually_removing_a_shared_prefix_keeps_later_log_lines(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        log_files.attach(directory)
        self.addCleanup(log_files.attach, None)
        first = self.stage(b"original line\n")
        second = self.stage(b"original line\nappended line\n")
        ledger.work_one()
        ledger.work_one()
        suffix = self.status(second)["version"]
        (directory / "pieces" / self.status(first)["version"]).unlink()
        log_files.reconcile()
        self.assertCountEqual(deletion.status()["batches"], [first, second])
        deletion.resume()
        self.assertFalse(deletion.status()["batches"])
        self.assertEqual(index.search(["original"])["total"], 0)
        self.assertEqual(index.search(["appended"])["total"], 1)
        self.assertEqual(ledger.read_raw(suffix, line=2)["text"], "appended line\n")
        self.assertTrue((directory / "pieces" / suffix).exists())
        with self.assertRaises(LookupError):
            ledger.read_raw(suffix, line=1)

    def test_interrupted_bulk_is_not_reported_clean_until_removed(self):
        kept = self.stage(b"untouched\n")
        ledger.work_one()
        bid = self.stage(b"partial\n", shop="second")
        bulk = index.bulk

        def stop(ops):
            bulk(ops)
            raise SystemExit()

        with patch.object(index, "bulk", stop), self.assertRaises(SystemExit):
            ledger.work_one()
        deletion.enqueue([bid], cancel_pending=True)
        with (
            patch.object(index, "read_only", return_value=True),
            self.assertRaises(deletion.BatchBusy),
        ):
            deletion.resume()
        self.assertEqual(deletion.status()["batches"], [bid])
        self.assertEqual(
            index.request("GET", "/" + index.INDEX + "/_count")["count"], 2
        )
        deletion.resume()
        self.assertFalse(deletion.status()["batches"])
        self.assertEqual(
            index.request("GET", "/" + index.INDEX + "/_count")["count"], 1
        )
        self.assertEqual(index.search()["hits"][0]["batch_id"], kept)

    def test_empty_index_creation_failure_does_not_block_cleanup(self):
        from app.main import prepare_index

        bid = self.stage(b"last\n")
        ledger.work_one()
        deletion.enqueue([bid])
        try:
            with patch.object(
                index, "initialize", side_effect=RuntimeError("create blocked")
            ):
                self.assertEqual(deletion.resume(), "rebuild")
            self.assertFalse(deletion.status()["batches"])
            self.assertFalse(ledger.list_batches()["batches"])
            self.assertTrue(storage.status()["index_missing"])
            self.assertEqual(index.search()["total"], 0)
        finally:
            prepare_index()
        self.assertFalse(storage.status()["index_missing"])
        self.stage(b"new\n")
        self.assertTrue(ledger.work_one())
        self.assertEqual(index.search()["total"], 1)

    def test_disk_pressure_mid_copy_keeps_input_and_rolls_back_index(self):
        from errno import ENOSPC

        bid = self.stage(b"keep staged\n")

        def interrupted(src, dst):
            dst.write(src.read(3))
            raise OSError(ENOSPC, "full")

        with (
            patch("app.ledger.shutil.copyfileobj", interrupted),
            self.assertRaises(storage.InsufficientSpace),
        ):
            ledger.work_one()
        self.assertFalse(list((s.DATA / "pieces").iterdir()))
        self.assertEqual(
            index.request("GET", "/" + index.INDEX + "/_count")["count"], 0
        )
        self.assertEqual(self.status(bid)["status"], "queued")
        self.assertTrue(ledger.work_one())
        self.assertEqual(self.status(bid)["status"], "done")

    def test_cleanup_while_index_is_read_only(self):
        from fastapi.testclient import TestClient
        from app.main import app
        from app import storage

        client = TestClient(app)
        self.addCleanup(client.close)
        first = self.stage(b"remove\n")
        second = self.stage(b"keep\n", shop="other")
        ledger.work_one()
        ledger.work_one()
        queued = self.stage(b"waiting\n")
        target = self.status(first)
        path = s.DATA / "pieces" / target["version"]
        lock = "/" + index.INDEX + "/_settings"
        index.request("PUT", lock, json={"index.blocks.read_only_allow_delete": True})
        try:
            self.assertTrue(index.read_only())
            self.assertFalse(ledger.work_one(can_start=storage.can_import))
            self.assertEqual(self.status(queued)["status"], "queued")
            with patch("app.storage.status", return_value={"level": "blocked"}):
                url = "/api/batches/" + first + "/files/" + target["id"]
                self.assertEqual(client.delete(url).status_code, 202)
                self.assertEqual(client.get("/api/batches").status_code, 200)
                with self.assertRaises(deletion.BatchBusy):
                    deletion.resume()
            self.assertFalse(path.exists())
            self.assertEqual(deletion.status()["phase"], "blocked")
            self.assertEqual(
                ledger.read_raw(self.status(second)["version"])["text"], "keep\n"
            )
            self.assertEqual(
                client.delete(f"/api/batches/{queued}?cancel_pending=true").status_code,
                202,
            )
            staged = s.DATA / "incoming" / self.status(queued)["id"]
            with self.assertRaises(deletion.BatchBusy):
                deletion.resume()
            self.assertFalse(staged.exists())
            self.assertEqual(client.get("/api/batches/" + queued).status_code, 404)
        finally:
            index.request(
                "PUT", lock, json={"index.blocks.read_only_allow_delete": None}
            )
        s.setup()
        deletion.resume()
        self.assertEqual(index.search()["total"], 1)
        self.assertEqual(index.search()["hits"][0]["batch_id"], second)
        self.assertEqual(deletion.status()["batches"], [])

    def test_cleanup_can_empty_a_flood_blocked_log_index_before_publication(self):
        bid = self.stage(b"last log\n")
        with patch.object(index, "publish", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                ledger.work_one()
        self.assertEqual(self.status(bid)["status"], "publishing")
        index.request(
            "PUT",
            "/" + index.INDEX + "/_settings",
            json={"index.blocks.read_only_allow_delete": True},
        )
        deletion.enqueue([bid], cancel_pending=True)
        deletion.resume()
        self.assertFalse(deletion.status()["batches"])
        self.assertEqual(index.search()["total"], 0)
        self.assertFalse(list((s.DATA / "pieces").iterdir()))
        self.stage(b"next log\n")
        ledger.work_one()
        self.assertEqual(index.search(["next log"])["total"], 1)

    def test_cleanup_never_drops_an_untracked_document(self):
        bid = self.stage(b"remove\n")
        ledger.work_one()
        path = "/" + index.INDEX
        index.request(
            "PUT", path + "/_doc/untracked?refresh=true", json={"version": "outside"}
        )
        deletion.delete_batch(bid)
        self.assertEqual(index.request("GET", path + "/_count")["count"], 1)
        self.assertTrue(index.request("GET", path + "/_doc/untracked")["found"])

    def test_delete_reclaims_disk_from_partially_deleted_segments(self):
        from app import deletion, reclaim

        def segment_bytes():
            info = index.request("GET", f"/{index.INDEX}/_segments")
            shard = info["indices"][index.INDEX]["shards"]["0"][0]
            return sum(seg["size_in_bytes"] for seg in shard["segments"].values())

        # Mix two batches in one segment, with the removed batch below 10% of docs.
        removed = self.stage(random.Random(7).randbytes(32000).hex().encode())
        kept = self.stage(b"keep this line\n" * 30, shop="another")
        for _ in range(2):
            self.assertTrue(ledger.work_one())
        index.request("POST", f"/{index.INDEX}/_forcemerge?max_num_segments=1")
        index.request("POST", f"/{index.INDEX}/_refresh")
        before = segment_bytes()
        deletion.delete_batch(removed)
        self.assertEqual(index.search()["total"], 30)
        self.assertEqual(
            index.request(
                "POST",
                f"/{index.INDEX}/_count",
                json={"query": {"term": {"batches": removed}}},
            )["count"],
            0,
        )
        self.assertTrue(reclaim.pending())
        s.setup()
        with patch("app.storage.search_disks", return_value=[("检索磁盘", 100, 1)]):
            reclaim.run()
        self.assertEqual(reclaim.pending(), "needs_space")
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            reclaim.run()
            if not reclaim.pending() and segment_bytes() < before:
                break
            time.sleep(5)
        self.assertIsNone(reclaim.pending())
        self.assertLess(segment_bytes(), before)
        self.assertEqual(index.search(filters={"batches": kept})["total"], 30)

    def test_search_by_site_task_and_inferred_stream_instance(self):
        content = io.BytesIO()
        with zipfile.ZipFile(content, "w") as pack:
            pack.writestr(
                "logs/query_task_253_2026-12-02_15-35-23@run-test_0.log", b"task\n"
            )
            pack.writestr("logs/inst_run_out-1.log", b"output\n")
        for _ in range(2):
            bid = self.stage(content.getvalue(), name="sample.zip")
            self.assertTrue(ledger.work_one())
            self.assertTrue(ledger.work_one())
            hits = index.search(filters={"batches": bid, "instance": "run-test"})[
                "hits"
            ]
            self.assertCountEqual([h["process"] for h in hits], ["query_task", "run"])
        self.assertEqual(index.search(filters={"instance": "run-test"})["total"], 2)

    def test_project_rename_and_deletion_preserve_origin_and_search(self):
        old = self.project
        first = self.stage(b"project evidence\n", tags=["环境=原始"])
        self.assertTrue(ledger.work_one())
        version = self.status(first)["version"]
        with s.database() as db:
            projects.update(db, old, old, new_name="改名现场")
        self.project = "改名现场"
        second = self.stage(b"project evidence\n", tags=["环境=再次上传"])
        self.assertTrue(ledger.work_one())
        self.assertEqual(self.status(second)["kind"], "重复")
        self.assertEqual(self.status(second)["version"], version)
        with s.database() as db:
            projects.update(db, old, self.project, deleted=True)
        for name in (old, self.project):
            filters = {"project": name}
            self.assertEqual(index.overview(filters=filters)["total"], 1)
            (hit,) = index.search(filters={**filters, "tags": "环境=原始"})["hits"]
            self.assertEqual(hit["project"], self.project)
            self.assertEqual(hit["batch_id"], first)
            batches = ledger.list_batches(project=name)["batches"]
            self.assertCountEqual([row["id"] for row in batches], [first, second])
            self.assertEqual({row["project"] for row in batches}, {self.project})
        self.assertEqual(
            index.aggregate("project")["groups"], [{"key": self.project, "count": 1}]
        )
        self.assertEqual(ledger.read_raw(version)["text"], "project evidence\n")

    def test_repeated_file_keeps_tag_sets_separate_even_after_upgrade(self):
        data = b"same content\n"
        labels = ["环境=生产", "基地=深圳", "共同", "组.别=甲"]
        first = self.stage(data, tags=labels)
        second = self.stage(data, tags=["环境=测试", "基地=东莞", "共同", "组X别=乙"])
        for bid in (first, second):
            self.assertTrue(ledger.work_one())
            self.assertEqual(self.status(bid)["status"], "done")
        mixed = ["环境=生产", "基地=东莞"]
        self.assertFalse(ledger.list_batches(tags=mixed)["batches"])
        page = ledger.list_batches(limit=1)
        following = ledger.list_batches(before=page["next"], limit=1)
        self.assertEqual(
            {page["batches"][0]["id"], following["batches"][0]["id"]}, {first, second}
        )
        self.assertIsNone(following["next"])
        self.assertEqual(
            ledger.list_batches(shop=self.shop, tags=labels)["batches"][0]["id"], first
        )

        def check():
            self.assertEqual(index.search(filters={"tags": mixed})["total"], 0)
            self.assertEqual(
                index.overview(filters={"tags": "环境=生产", "batches": second})[
                    "total"
                ],
                0,
            )
            (hit,) = index.search(filters={"tags": "环境=生产"})["hits"]
            self.assertEqual((hit["batch_id"], hit["tags"]), (first, labels))
            self.assertEqual(
                index.aggregate("tag:基地", filters={"tags": "环境=生产"})["groups"],
                [{"key": "基地=深圳", "count": 1}],
            )
            self.assertEqual(
                index.aggregate("tag:组.别")["groups"],
                [{"key": "组.别=甲", "count": 1}],
            )
            self.assertEqual(
                index.aggregate("batches", filters={"tags": "基地=东莞"})["groups"],
                [{"key": second, "count": 1}],
            )
            self.assertEqual(
                {g["count"] for g in index.aggregate("tags")["groups"]}, {1}
            )

        check()
        index.request(
            "POST",
            f"/{index.INDEX}/_update_by_query?refresh=true",
            json={"script": {"source": "ctx._source.remove('deliveries')"}},
        )
        ledger.restore_deliveries()
        ledger.restore_deliveries()
        check()

    def test_files_in_one_upload_cannot_combine_their_tags(self):
        files = [
            SimpleNamespace(filename="c_db_TEST@same_0.log", file=io.BytesIO(b"one\n"))
            for _ in range(2)
        ]
        bid = archive.preview(files, self.project)
        with s.database() as db:
            rows = db.execute("SELECT id FROM files WHERE batch=?", (bid,)).fetchall()
            self.assertEqual(len(rows), 2)
            for row, tag in zip(rows, ["环境=生产", "基地=东莞"]):
                db.execute(
                    "UPDATE files SET shop=?,tags=?,status='queued' WHERE id=?",
                    (self.shop, json.dumps([tag]), row["id"]),
                )
        self.assertTrue(ledger.work_one())
        self.assertTrue(ledger.work_one())
        mixed = ["环境=生产", "基地=东莞"]
        self.assertEqual(index.search(filters={"batches": bid})["total"], 1)
        self.assertFalse(ledger.list_batches(tags=mixed)["batches"])
        self.assertEqual(
            index.search(filters={"batches": bid, "tags": mixed})["total"], 0
        )
        self.assertFalse(
            index.aggregate("tag:基地", filters={"tags": mixed[0]})["groups"]
        )

    def test_overview_timeline_and_context(self):
        first = self.stage(
            b"untimed\n[2026-01-01 08:00:00 tid=1] [ERROR] Duplicate entry timeout\n"
            b"stack frame\n[2026-01-01 08:00:02 tid=2] [INFO] ok\n"
        )
        self.stage(
            b"[2026-01-01 08:00:01 tid=3] [FATAL] timeout\n"
            b"[2026-01-01 08:00:02 tid=3] [ERROR] unknown\n",
            name="c_db_TEST@instance-B_0.log",
        )
        for _ in range(2):
            self.assertTrue(ledger.work_one())
        info = index.overview()
        self.assertEqual(
            (info["total"], info["errors"], info["without_time"]), (5, 3, 1)
        )
        self.assertEqual(info["first_event"], "2026-01-01T08:00:00.000+08:00")
        self.assertEqual(info["last_event"], "2026-01-01T08:00:02.000+08:00")
        self.assertTrue(index.aggregate("process", limit=1)["truncated"])
        groups = index.aggregate("error_type")
        self.assertEqual(groups["total"], 3)
        self.assertEqual(
            {g["key"]: g["count"] for g in groups["groups"]},
            {"唯一键冲突": 1, "超时": 1, "未分类": 1},
        )
        filters = {"process": ["run", "db"], "tags": "验收"}
        one = index.search(filters=filters, timeline=True, limit=2)
        self.assertEqual(one["total"], 4)
        self.assertEqual([h["process"] for h in one["hits"]], ["run", "db"])
        two = index.search(filters=filters, timeline=True, after=one["next"], limit=2)
        self.assertIsNone(two["next"])
        self.assertEqual(len({h["evidence"] for h in one["hits"] + two["hits"]}), 4)
        self.assertEqual(
            index.overview(["timeout"], filters, since="2026-01-01T08:00:01+08:00")[
                "total"
            ],
            1,
        )
        version = self.status(first)["version"]
        rows = ledger.context(version, 3)["records"]
        self.assertEqual(
            [(r["line"], r["last_line"], r["focus"]) for r in rows],
            [(1, 1, False), (2, 3, True), (4, 4, False)],
        )
        self.assertIn("stack frame", rows[1]["preview"])
        self.assertEqual(ledger.context(version, 3, 0, 0)["records"], [rows[1]])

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

    def test_project_only_import_and_reuse_keep_named_shops_separate(self):
        from fastapi.testclient import TestClient
        from app.main import app

        client = TestClient(app)
        self.addCleanup(client.close)
        payload = io.BytesIO()
        with zipfile.ZipFile(payload, "w") as pack:
            pack.writestr("logs/c_run_TEST@no-shop_0.log", b"project only\n")

        def upload(**fields):
            bid = (
                client.post(
                    "/api/batches",
                    data={"project": self.project},
                    files={"files": ("logs.zip", payload.getvalue())},
                )
                .raise_for_status()
                .json()["id"]
            )
            path = "/api/batches/" + bid
            (row,) = client.get(path).raise_for_status().json()["files"]
            client.post(
                path + "/confirm", json=[{"id": row["id"], **fields}]
            ).raise_for_status()
            self.assertTrue(ledger.work_one())
            result = client.get(path).raise_for_status().json()
            self.assertEqual(result["files"][0]["status"], "done")
            return result

        first = upload()
        self.assertEqual(first["summary"], {"新增": 1})
        self.assertEqual(first["files"][0]["shop"], "")
        self.assertEqual(first["files"][0]["tags"], [])
        repeat = upload(shop=None, tags=["回查"])
        self.assertEqual(repeat["reused_archives"], 1)
        self.assertEqual(repeat["summary"], {"重复": 1})
        other = upload(shop=self.shop)
        self.assertEqual(other["summary"], {"新增": 1})
        self.assertEqual(index.search(filters={"project": self.project})["total"], 2)
        self.assertEqual(index.search(filters={"shop": self.shop})["total"], 1)
        self.assertEqual(
            index.search(filters={"shop": self.shop, "tags": "回查"})["total"], 0
        )
        for b in (first, repeat):
            (hit,) = index.search(filters={"batches": b["id"]})["hits"]
            self.assertEqual(hit["shop"], "")
            self.assertEqual(hit["version"], first["files"][0]["version"])
            self.assertEqual(ledger.read_raw(hit["version"])["text"], "project only\n")
        self.assertEqual(index.search(filters={"tags": "回查"})["total"], 1)

    def test_reused_pack_replays_publication_and_keeps_deliveries_separate(self):
        from app.main import batch

        def pack(path, data):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as z:
                z.writestr(path, data)
            return buf.getvalue()

        body = b"reuse evidence\n"
        inner = pack("c_run_TEST@archive_0.log", body)
        outer = pack("shop/inner.zip", inner)
        first = self.stage(outer, name="old.zip", tags=["生产", "甲"])
        self.assertEqual(batch(first)["reused_archives"], 0)
        self.assertTrue(ledger.work_one())
        original = self.status(first)["version"]

        def repeat(tag):
            return self.stage(outer, name="new.zip", tags=["测试", tag])

        with ThreadPoolExecutor(max_workers=2) as pool:
            repeats = list(pool.map(repeat, ["乙", "丙"]))
        with patch.object(index, "publish", side_effect=RuntimeError("模拟发布中断")):
            with self.assertRaisesRegex(RuntimeError, "发布中断"):
                ledger.work_one()
        s.setup()
        ledger.synchronize()
        archive.cleanup_inputs(startup=True)
        self.assertTrue(ledger.work_one())
        self.assertFalse(ledger.work_one())
        self.assertEqual(list((s.DATA / "incoming").iterdir()), [])
        for bid, tag in zip(repeats, ["乙", "丙"]):
            detail = batch(bid)
            self.assertEqual(detail["reused_archives"], 1)
            self.assertEqual(detail["summary"], {"重复": 1})
            (hit,) = index.search(filters={"batches": bid, "tags": ["测试", tag]})[
                "hits"
            ]
            self.assertEqual(hit["version"], original)
            self.assertEqual(index.search(filters={"tags": ["生产", tag]})["total"], 0)
        self.assertEqual(index.search()["total"], 1)
        docs = index.request(
            "POST", f"/{index.ALIAS}/_search", json={"_source": ["deliveries"]}
        )
        self.assertEqual(len(docs["hits"]["hits"][0]["_source"]["deliveries"]), 3)
        second_shop = self.stage(outer, name="other.zip", shop="另一个车间")
        self.assertTrue(ledger.work_one())
        detail = batch(second_shop)
        self.assertEqual(
            (detail["reused_archives"], detail["summary"]), (1, {"新增": 1})
        )
        self.assertNotEqual(self.status(second_shop)["version"], original)
        self.assertEqual(index.search(filters={"shop": self.shop})["total"], 1)
        self.assertEqual(index.search(filters={"shop": "另一个车间"})["total"], 1)
        self.assertEqual(ledger.read_raw(original)["text"], body.decode())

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
        scope = {"project": self.project, "environment": "生产", "base": "深圳"}
        self.assertEqual(
            client.get("/api/labels", params=scope).json()["车间"], ["观澜001"]
        )
        client.request(
            "DELETE", "/api/labels", json={**scope, "name": "车间", "value": "观澜001"}
        ).raise_for_status()
        self.assertEqual(client.get("/api/labels", params=scope).json()["车间"], [])
        client.request(
            "DELETE", "/api/labels", json={"name": "环境"}
        ).raise_for_status()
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

    def test_shorter_retention_expires_appended_suffix_first(self):
        first = b"[2026-01-01 01:00:00.000 tid=1] [INFO] surviving prefix\n"
        now = s.now()
        self.stage(first)
        with (
            patch.object(s, "KEEP", 30),
            patch.object(s, "now", return_value=now - timedelta(days=3)),
        ):
            ledger.work_one()
        bid = self.stage(first + b"expired suffix\n")
        with (
            patch.object(s, "KEEP", 1),
            patch.object(s, "now", return_value=now - timedelta(days=2)),
        ):
            ledger.work_one()
        self.assertEqual(self.status(bid)["kind"], "追加")
        self.assertEqual(index.search(["expired suffix"])["total"], 0)
        ledger.cleanup()
        (hit,) = index.search(["surviving prefix"])["hits"]
        self.assertEqual(ledger.read_raw(hit["version"])["text"], first.decode())

    def test_retention_with_expired_prefix(self):
        first = b"[2026-01-01 01:00:00.000 tid=1] [INFO] very_old"
        day = s.now() - timedelta(days=s.KEEP)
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

    def test_business_timeline_has_scoped_side_effects(self):
        data = b"""[2026-01-01 10:00:00 tid=-5] [INFO] ExecuteTaskCmd protocol. {"woCode":"WO31","taskId":42,"cmdParam":{"actualPosition":"Sheet3_D2"}}
[2026-01-01 10:00:00.003 tid=8] [ERROR] another command
[2026-01-01 10:00:00.010 tid=-5] [ERROR] UpdateVarValAfterAmend setValue FAILED, var_id = -1 - ../sample.cpp:5
[2026-01-01 10:00:00.016 tid=-5] [INFO] CachedTrack::AddTrack succeed:
[2026-01-01 10:00:00.020 tid=-5] [INFO] ExecuteCmd returnData. {"read_error":0,"value":""}
[2026-01-01 10:00:00.030 tid=-5] [ERROR] outside
[2026-01-01 10:00:01 tid=-5] [INFO] ExecuteTaskCmd protocol. {"wo_code":"WO32","taskId":42}
[2026-01-01 10:00:02 tid=-5] [INFO] ExecuteTaskCmd protocol. {"wo_code":"WO33","taskId":43}
[2026-01-01 10:00:02 tid=-5] [INFO] ExecuteCmd returnData. {"read_error":1}
"""
        first = self.stage(data, tags=["环境=生产"])
        self.assertTrue(ledger.work_one())
        dup = self.stage(data, tags=["环境=测试"])
        self.assertTrue(ledger.work_one())
        scope = dict(
            woCode="WO31", task_id="42", actualPosition="Sheet3_D2", batches=first
        )
        hits = index.search(filters=scope, timeline=True, include_related=True)
        (h,) = hits["hits"]
        self.assertEqual(h["wo_code"], "WO31")
        self.assertNotIn("preview", h)
        self.assertEqual(h["related_status"], "response")
        self.assertEqual([r["line"] for r in h["related"]], [3, 4, 5])
        self.assertEqual(h["related"][-1]["value_state"], "empty")
        self.assertEqual(
            index.overview(filters={"read_error": "0", "value_state": "empty"})[
                "total"
            ],
            1,
        )
        self.assertEqual(
            index.search(filters=dict(scope, tags="环境=测试"))["total"], 0
        )
        self.assertEqual(
            index.search(filters=dict(scope, batches=dup, task_id="43"))["total"], 0
        )
        self.assertEqual(
            index.aggregate("工单号", filters={"taskId": "42"})["with_field"], 2
        )
        limited = index.search(
            filters=scope,
            until="2026-01-01T10:00:00.012+08:00",
            timeline=True,
            include_related=True,
        )
        self.assertEqual(len(limited["hits"][0]["related"]), 1)
        r = index.search(
            filters={"wo_code": "WO32"}, timeline=True, include_related=True
        )["hits"][0]
        self.assertEqual((r["related_status"], r["related"]), ("next_command", []))
        with self.assertRaises(ValueError):
            index.search(filters={"woCode": "A", "wo_code": "B"})

    def test_anomalies_keep_rare_locations_and_separate_threads(self):
        common = "[2026-01-01 10:00:00 tid=1] [ERROR] textTask:checkEquipCondition check not same - ../equip.cpp:555\n"
        other = "[2026-01-01 10:00:00 tid=1] [ERROR] UpdateVarValAfterAmend setValue FAILED - ../equip.cpp:5792\n"
        data = common * 4 + common.replace("tid=1", "tid=2") + other + common
        self.stage(data.encode())
        ledger.work_one()
        report = index.anomalies()
        major, rare = report["groups"]
        self.assertEqual((major["count"], major["runs"], major["max_run"]), (6, 3, 4))
        self.assertTrue(major["first_event"].endswith("+08:00"))
        self.assertEqual(rare["source_line"], 5792)
        self.assertEqual(index.anomalies(limit=1, rare_first=True)["groups"], [rare])
        self.assertEqual(index.anomalies(filters={"source_line": "5792"})["total"], 1)
        self.assertEqual(index.aggregate("error_type")["total"], 7)
        with patch.object(index, "MAX_ERRORS", 3):
            partial = index.anomalies()
            self.assertTrue(partial["truncated"])
            self.assertEqual((partial["total"], partial["scanned"]), (7, 3))

    def test_backfill_reassembles_long_message_and_preserves_evidence(self):
        data = (
            b'[2026-01-01 10:00:00 tid=3] [INFO] ExecuteTaskCmd protocol. {"padding":"'
            + b"a" * 13800
            + b'","woCode":"WO42","taskId":42}\n'
        )
        bid = self.stage(data)
        ledger.work_one()
        before = index.search(filters={"wo_code": "WO42"})
        self.assertEqual(before["total"], 1)
        index.request(
            "POST",
            f"/{index.INDEX}/_update_by_query?refresh=true",
            json={
                "script": {
                    "source": "ctx._source.remove('wo_code');ctx._source.remove('mes_version')"
                }
            },
        )
        index.restore_analysis()
        index.restore_analysis()
        self.assertEqual(index.search(filters={"wo_code": "WO42"}), before)
        self.assertEqual(
            ledger.read_raw(self.status(bid)["version"])["text"], data.decode()
        )
