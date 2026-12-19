import io
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import deletion, index, ledger, reclaim, settings as s, storage
from app.main import app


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
