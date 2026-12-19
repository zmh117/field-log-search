import errno
import io
import sqlite3
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import (
    archive,
    deletion,
    index,
    ledger,
    log_files,
    reclaim,
    settings as s,
    source,
    storage,
)
from app.main import app, setup_local


class StorageTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(s, "DATA", Path(temp)))
        self.enterContext(patch.object(s, "DISK_WARN", 85))
        self.enterContext(patch.object(s, "DISK_STOP", 90))
        s.setup()
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.disk = SimpleNamespace(total=100000, free=50000)
        self.enterContext(patch("shutil.disk_usage", return_value=self.disk))
        self.node = {"total_in_bytes": 100000, "available_in_bytes": 50000}
        self.enterContext(
            patch.object(
                index,
                "request",
                return_value={"nodes": {"server": {"fs": {"total": self.node}}}},
            )
        )

    def test_reserve_released_before_ledger_access_and_restored_when_safe(self):
        s.maintain_reserve()
        reserve = s.DATA / ".cleanup-reserve"
        self.assertGreater(reserve.stat().st_size, 0)
        self.disk.free = 0
        self.assertEqual(self.client.get("/api/batches").status_code, 200)
        self.assertFalse(reserve.exists())
        s.maintain_reserve()
        self.assertFalse(reserve.exists())
        self.disk.free = 50000
        s.maintain_reserve()
        self.assertTrue(reserve.is_file())

    def test_reservations_cover_concurrent_writes_and_are_released(self):
        self.disk.free = 19000
        with storage.reserve(s.DATA, 5000):
            with self.assertRaises(storage.InsufficientSpace):
                with storage.reserve(s.DATA / "incoming", 5000):
                    self.fail("两次预留合计超过停传线")
        with storage.reserve(s.DATA, 5000):
            pass

    def test_wrong_mount_does_not_trigger_deletion_or_stop_the_ui(self):
        self.disk.free = 80000
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        log_files.attach(directory)
        self.addCleanup(log_files.attach, None)
        response = self.client.post(
            "/api/batches",
            data={"project": next(iter(s.projects()))},
            files={"files": ("keep.log", b"keep")},
        )
        bid = response.raise_for_status().json()["id"]
        empty = self.enterContext(tempfile.TemporaryDirectory())
        with (
            patch.dict("os.environ", FIELD_LOG_ROOT=empty),
            patch.object(app.state, "initialized", False, create=True),
            patch.object(app.state, "mount_error", None, create=True),
        ):
            self.assertFalse(setup_local())
            client = self.client
            self.assertEqual(client.get("/api/health").status_code, 503)
            self.assertIn("不匹配", client.get("/api/storage").json()["mount_error"])
            self.assertEqual(client.get("/api/batches/" + bid).status_code, 200)
            self.assertEqual(client.post("/api/batches").status_code, 503)
            self.assertFalse(deletion.status()["batches"])
            with patch.dict("os.environ", FIELD_LOG_ROOT=str(directory)):
                self.assertTrue(setup_local())
                self.assertEqual(client.get("/api/health").status_code, 200)
        self.assertEqual(next((directory / "incoming").iterdir()).read_bytes(), b"keep")

    def test_slow_segment_merge_allows_new_deletions(self):
        response = self.client.post(
            "/api/batches",
            data={"project": next(iter(s.projects()))},
            files={"files": ("remove.log", b"remove")},
        )
        bid = response.raise_for_status().json()["id"]
        with s.database() as db:
            reclaim.schedule(db)
        started = threading.Event()
        release = threading.Event()

        def request(method, path, **kwargs):
            if "_forcemerge" in path:
                started.set()
                release.wait(5)
            return {"_all": {"total": {"docs": {"deleted": 10}}}}

        with (
            patch.object(index, "request", side_effect=request),
            patch.object(reclaim, "rewrite_bytes", return_value=100),
            patch.object(
                storage, "search_disks", return_value=[("检索磁盘", 5000, 2000)]
            ),
            patch.object(reclaim, "_merge", None),
        ):
            reclaim.run()
            try:
                self.assertTrue(started.wait(2))
                deletion.delete_batch(bid)
                self.assertEqual(self.client.get("/api/batches").json(), [])
                self.assertTrue(reclaim._merge.is_alive())
            finally:
                release.set()
                reclaim._merge.join(2)

    def test_enospc_aborts_entire_preview_with_507(self):
        with patch.object(
            archive.Scan, "copy", side_effect=OSError(errno.ENOSPC, "full")
        ):
            response = self.client.post(
                "/api/batches",
                data={"project": next(iter(s.projects()))},
                files={"files": ("a.log", b"x")},
            )
        self.assertEqual(response.status_code, 507)
        self.assertFalse(list((s.DATA / "incoming").iterdir()))
        self.assertEqual(self.client.get("/api/batches").json(), [])

    def test_failed_ledger_writes_and_missing_search_are_not_healthy(self):
        error = sqlite3.OperationalError("database or disk is full")
        error.sqlite_errorcode = sqlite3.SQLITE_FULL
        with patch.object(s, "database", side_effect=error):
            self.assertEqual(self.client.get("/api/health").status_code, 503)
            self.assertEqual(self.client.delete("/api/batches/a").status_code, 507)
        with patch.object(index, "request", side_effect=RuntimeError("unavailable")):
            self.assertEqual(self.client.get("/api/health").status_code, 503)
            self.assertEqual(self.client.get("/api/batches").status_code, 200)

    def test_svn_stops_new_exports_but_keeps_cached_revisions(self):
        project = next(iter(s.projects()))

        def export(args, **kwargs):
            path = Path(args[-1])
            path.mkdir()
            (path / "source.cpp").write_bytes(b"cached")
            return SimpleNamespace(returncode=0)

        with (
            patch.object(
                s,
                "projects",
                return_value={project: {"sources": {"m": "file:///test"}}},
            ),
            patch.object(source, "export_revision", side_effect=export) as runner,
        ):
            cached = source.source_tree(project, "m", "1")
            self.disk.free = 5000
            self.assertEqual(source.source_tree(project, "m", "1"), cached)
            with self.assertRaisesRegex(ValueError, "磁盘"):
                source.source_tree(project, "m", "2")
            self.assertEqual(runner.call_count, 1)
            self.assertEqual(storage.project_usage()["svn"], 6)

    def test_upload_pauses_at_stop_threshold_and_recovers(self):
        def status():
            return self.client.get("/api/storage").raise_for_status().json()

        def upload():
            return self.client.post(
                "/api/batches",
                data={"project": next(iter(s.projects()))},
                files={"files": ("a.log", b"hello")},
            )

        self.assertEqual(status()["level"], "normal")
        self.node["available_in_bytes"] = 15000
        self.assertEqual(status()["level"], "warning")
        self.assertEqual(status()["used_percent"], 85)
        bid = upload().raise_for_status().json()["id"]
        self.disk.free = 10000
        self.assertEqual(status()["level"], "blocked")
        self.assertEqual(status()["available_bytes"], 10000)
        self.assertEqual(upload().status_code, 507)
        # Even an invalid multipart request must be refused before parsing it.
        self.assertEqual(self.client.post("/api/batches").status_code, 507)
        path = "/api/batches/" + bid
        self.assertEqual(self.client.post(path + "/confirm", json=[]).status_code, 507)
        self.assertEqual(self.client.post(path + "/retry").status_code, 507)
        self.client.delete(path).raise_for_status()
        deletion.resume()
        self.assertEqual(self.client.get("/api/batches").json(), [])
        self.disk.free = 50000
        self.node["available_in_bytes"] = 9999
        self.assertEqual(upload().status_code, 507)
        self.node["available_in_bytes"] = 50000
        upload().raise_for_status()

    def test_paused_queue_can_be_deleted_even_if_search_goes_offline(self):
        response = self.client.post(
            "/api/batches",
            data={"project": next(iter(s.projects()))},
            files=[("files", ("first.log", b"a")), ("files", ("next.log", b"b"))],
        )
        path = "/api/batches/" + response.raise_for_status().json()["id"]
        files = self.client.get(path).json()["files"]
        self.client.post(
            path + "/confirm", json=[{"id": f["id"]} for f in files]
        ).raise_for_status()
        self.node["available_in_bytes"] = 4000
        self.assertFalse(ledger.work_one(can_start=storage.can_import))
        with patch.object(index, "request", side_effect=AssertionError("离线")):
            target = path + "/files/" + files[0]["id"] + "?cancel_pending=true"
            self.assertEqual(self.client.delete(target).status_code, 202)
            deletion.resume()
            remaining = self.client.get(path).json()["files"]
            self.assertEqual([f["id"] for f in remaining], [files[1]["id"]])
            self.assertEqual(remaining[0]["status"], "queued")
            self.assertEqual(
                self.client.delete(path + "?cancel_pending=true").status_code, 202
            )
            deletion.resume()
            self.assertFalse(list((s.DATA / "incoming").iterdir()))
            self.assertEqual(self.client.get("/api/batches").json(), [])

    def test_volume_usage_separate_from_project_bytes(self):
        self.disk.free = 19000
        (s.DATA / "pieces" / "a").write_bytes(b"log")
        (s.DATA / "incoming" / "pack").write_bytes(b"abcd")
        with (
            patch("app.storage.search_disks", return_value=[]),
            patch.object(
                index,
                "request",
                return_value={"_all": {"total": {"store": {"size_in_bytes": 247}}}},
            ),
        ):
            state = self.client.get("/api/storage").raise_for_status().json()
        self.assertEqual(state["used_percent"], 81)
        self.assertEqual(state["usage"]["raw"], 3)
        self.assertEqual(state["usage"]["staged"], 4)
        self.assertEqual(state["usage"]["index"], 247)
        self.assertGreater(state["usage"]["ledger"], 0)

    def test_compact_unused_ledger_pages_without_losing_settings(self):
        with s.database() as db:
            db.execute("CREATE TABLE scratch(data BLOB)")
            db.execute("INSERT INTO scratch VALUES(zeroblob(10485760))")
            db.execute("DELETE FROM scratch")
            projects = db.execute("SELECT count(*) FROM projects").fetchone()[0]
        dbfile = s.DATA / "ledger.sqlite"
        before = dbfile.stat().st_size
        reclaim.compact_ledger()
        self.assertEqual(dbfile.stat().st_size, before)
        self.disk.free = 64 * 1024**2
        reclaim.compact_ledger()
        self.assertLess(dbfile.stat().st_size, before // 2)
        with s.database() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM projects").fetchone()[0], projects
            )

    def test_expansion_would_exceed_stop_threshold_rolls_back_entire_batch(self):
        self.disk.free = 12000
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as pack:
            pack.writestr("first.log", b"kept only during unpack")
            pack.writestr("second.log", b"z" * 3000)
        response = self.client.post(
            "/api/batches",
            data={"project": next(iter(s.projects()))},
            files={"files": ("sample.zip", archive.getvalue())},
        )
        self.assertEqual(response.status_code, 507)
        self.assertFalse(list((s.DATA / "incoming").iterdir()))
        self.assertEqual(self.client.get("/api/batches").json(), [])

    def test_unavailable_disk_stats_do_not_allow_new_uploads(self):
        with patch.object(index, "request", return_value={"nodes": {}}):
            self.assertEqual(self.client.get("/api/storage").status_code, 503)
            self.assertEqual(self.client.post("/api/batches").status_code, 503)
            self.assertEqual(self.client.get("/api/batches").status_code, 200)
