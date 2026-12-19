import gzip
import hashlib
import io
import json
import sqlite3
import tarfile
import tempfile
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app import archive, index, ledger, projects, settings as s


def zip_bytes(files):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as pack:
        for name, data in files.items():
            pack.writestr(name, data)
    return out.getvalue()


def tar_bytes(files, mode="w:gz"):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode=mode) as pack:
        for name, data in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            pack.addfile(member, io.BytesIO(data))
    return out.getvalue()


class NestedArchives(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        location = patch.object(s, "DATA", Path(tmp.name))
        location.start()
        self.addCleanup(location.stop)
        s.setup()
        self.incoming = s.DATA / "incoming"

    def test_delete_preview_releases_its_pack_and_protects_queued_batch(self):
        from app import deletion
        from fastapi.testclient import TestClient
        from app.main import app

        client = TestClient(app)
        self.addCleanup(client.close)
        data = zip_bytes({"a.log": b"a", "b.log": b"b"})
        original = self.preview("first.zip", data)["a.log"]
        repeat = self.preview("second.zip", data)["a.log"]
        url = "/api/batches/" + repeat["batch"]
        self.assertEqual(len(list(self.incoming.glob("*.pack"))), 1)
        self.assertEqual(client.delete(url).status_code, 202)
        self.assertEqual(client.delete(url).status_code, 202)
        self.assertTrue(client.get(url).json()["deleting"])
        with patch("app.storage.check_upload"):
            self.assertEqual(client.post(url + "/confirm", json=[]).status_code, 400)
        deletion.resume()
        self.assertFalse(list(self.incoming.glob("*.pack")))
        self.assertEqual(client.get(url).status_code, 404)
        self.assertEqual(client.delete(url).status_code, 404)
        with s.database() as db:
            db.execute("UPDATE files SET status='queued'")
        kept = "/api/batches/" + original["batch"]
        self.assertEqual(client.delete(kept).status_code, 409)
        self.assertEqual(len(client.get(kept).json()["files"]), 2)
        self.assertEqual((self.incoming / original["id"]).read_bytes(), b"a")
        self.assertEqual(client.delete(kept + "?cancel_pending=true").status_code, 202)
        deletion.resume()
        self.assertEqual(client.get(kept).status_code, 404)

    def test_single_file_cleanup_keeps_remaining_cached_pack_entries(self):
        from app import deletion

        data = zip_bytes({"a.log": b"a", "b.log": b"b"})
        self.preview("first.zip", data)
        a, b = self.preview("second.zip", data).values()
        deletion.enqueue([a["batch"]], file_id=a["id"])
        deletion.resume()
        with s.database() as db:
            db.execute("UPDATE files SET status='queued' WHERE id=?", (b["id"],))
            pack = db.execute(
                "SELECT * FROM archive_inputs WHERE file_id=?", (b["id"],)
            ).fetchone()
            ledger.prepare_archive(db, pack, self.incoming / b["id"])
        self.assertEqual((self.incoming / b["id"]).read_bytes(), b"b")
        self.assertFalse((self.incoming / a["id"]).exists())

    def test_cleanup_validates_the_whole_selection_before_queuing(self):
        from fastapi.testclient import TestClient
        from app.main import app

        client = TestClient(app)
        self.addCleanup(client.close)
        ids = [self.preview(name, b"log")[name]["batch"] for name in ("x.log", "y.log")]
        with s.database() as db:
            db.execute("UPDATE files SET status='queued' WHERE batch=?", (ids[1],))
        self.assertEqual(
            client.post("/api/cleanup", json={"ids": ids}).status_code, 409
        )
        self.assertEqual(
            client.post("/api/cleanup", json={"ids": [ids[0], "missing"]}).status_code,
            404,
        )
        self.assertEqual(client.post("/api/cleanup", json={"ids": []}).status_code, 422)
        self.assertEqual(client.get("/api/cleanup").json()["batches"], [])

    def test_setup_preserves_existing_batch(self):
        old = self.preview("old.log", b"original")["old.log"]
        with s.database() as db:
            db.execute("DROP TABLE archive_inputs")
            db.execute("DROP TABLE archive_manifests")
        s.setup()
        s.setup()
        with s.database() as db:
            self.assertEqual(db.execute("SELECT * FROM files").fetchone(), old)
            self.assertFalse(db.execute("SELECT * FROM archive_inputs").fetchall())
            self.assertFalse(db.execute("SELECT * FROM archive_manifests").fetchall())
        self.assertEqual((self.incoming / old["id"]).read_bytes(), b"original")

    def preview(self, name, data, project=None):
        upload = SimpleNamespace(filename=name, file=io.BytesIO(data))
        bid = archive.preview([upload], project or next(iter(s.projects())))
        with s.database() as db:
            return {
                r["path"]: r
                for r in db.execute("SELECT * FROM files WHERE batch=?", (bid,))
            }

    def test_cache_key_integrity_and_expiry(self):
        data = zip_bytes({"a.log": b"hello"})
        project = next(iter(s.projects()))
        self.preview("a.zip", data)
        with s.database() as db:
            projects.update(db, project, project, new_name="已改名")
        with s.database() as db:
            projects.create(db, "另一个项目")
        with patch.object(archive, "members", wraps=archive.members) as calls:
            self.preview("b.ZIP", data, "已改名")
            calls.assert_not_called()
            self.preview("a.zip", data, "另一个项目")
            self.assertEqual(calls.call_count, 1)
            with patch.object(archive, "RULES", archive.RULES + 1):
                self.preview("a.zip", data)
            self.assertEqual(calls.call_count, 2)
            self.assertEqual(self.preview("a.tar", data)["a.tar"]["status"], "rejected")
            self.assertEqual(calls.call_count, 3)
            with s.database() as db:
                db.execute("UPDATE archive_manifests SET payload='{}'")
            self.preview("a.zip", data)
            self.preview("a.zip", data)
            self.assertEqual(calls.call_count, 4)
            later = s.now() + timedelta(days=s.KEEP + 1)
            with patch.object(s, "now", return_value=later):
                self.preview("a.zip", data)
            self.assertEqual(calls.call_count, 5)
            with patch.object(index, "request"):
                ledger.cleanup(later)
            with s.database() as db:
                self.assertEqual(
                    db.execute("SELECT count(*) FROM archive_manifests").fetchone()[0],
                    1,
                )

    def test_concurrent_and_rolled_back_previews(self):
        data = zip_bytes({"a.log": b"ok"})
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(lambda _: self.preview("a.zip", data), range(3)))
        self.assertEqual(len({r["a.log"]["id"] for r in results}), 3)
        before = set(self.incoming.iterdir())
        with s.database() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM archive_manifests").fetchone()[0], 1
            )
            db.execute("""CREATE TRIGGER fail_preview BEFORE INSERT ON archive_inputs
                          BEGIN SELECT RAISE(ABORT, 'rollback'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "rollback"):
            self.preview("batch.zip", zip_bytes({"a.zip": data, "new.log": b"new"}))
        self.assertEqual(set(self.incoming.iterdir()), before)
        with s.database() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM archive_manifests").fetchone()[0], 1
            )
            self.assertEqual(
                db.execute("SELECT count(*) FROM batches").fetchone()[0], 3
            )

    def test_manifest_counts_and_repeated_names(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("甲/a.log", b"a")
            with self.assertWarns(UserWarning):
                z.writestr("甲/a.log", b"bb")
            z.writestr("readme", b"abc")
        inner = buf.getvalue()
        outer = tar_bytes({"d/in.zip": inner, "b.log": b"cccc"})
        self.preview("all.tgz", outer)
        with s.database() as db:
            saved = {
                k: json.loads(v)
                for k, v in db.execute("SELECT digest,payload FROM archive_manifests")
            }

        def sha(data):
            return hashlib.sha256(data).hexdigest()

        a = saved[sha(inner)]
        self.assertEqual(
            a["logs"], [["甲/a.log", 1, sha(b"a")], ["甲/a.log", 2, sha(b"bb")]]
        )
        self.assertEqual(
            (a["levels"], a["entries"], a["declared"], a["expanded"]), (1, 3, 6, 3)
        )
        b = saved[sha(outer)]
        self.assertEqual(
            [r[0] for r in b["logs"]], ["d/in.zip/甲/a.log"] * 2 + ["b.log"]
        )
        self.assertEqual(
            (b["levels"], b["entries"], b["declared"], b["expanded"], b["largest"]),
            (2, 5, len(inner) + 10, len(inner) + 7, len(inner)),
        )

    def test_mixed_formats_and_distinct_paths(self):
        raw = "现场日志\r\n".encode("gbk")
        process = tar_bytes({"logs/run.log": raw})
        outer = tar_bytes(
            {
                "甲/进程.ZIP": zip_bytes({"run.TGZ": process}),
                "乙/进程.tar.gz": process,
                "说明.txt": b"ignore",
                "run.log": b"direct",
            },
            mode="w",
        )
        rows = self.preview("总包.tar", outer)
        expected = {
            "甲/进程.ZIP/run.TGZ/logs/run.log": raw,
            "乙/进程.tar.gz/logs/run.log": raw,
            "run.log": b"direct",
        }
        self.assertEqual(set(rows), set(expected))
        for path, body in expected.items():
            row = rows[path]
            self.assertEqual(row["status"], "preview")
            self.assertEqual((self.incoming / row["id"]).read_bytes(), body)
        self.assertEqual(len(list(self.incoming.iterdir())), 3)

    def test_skip_only_matching_archives_and_reuse_composed_parent(self):
        same = tar_bytes({"same.log": b"unchanged"})
        self.preview("old.tar.gz", same)
        outer = zip_bytes(
            {
                "甲/p.tgz": same,
                "乙/p.tgz": same,
                "丙/p.tgz": tar_bytes({"same.log": b"new"}),
                "direct.log": b"d",
            }
        )
        with patch.object(archive, "members", wraps=archive.members) as calls:
            first = self.preview("day1.zip", outer)
            self.assertEqual(
                [c.args[0] for c in calls.call_args_list], ["day1.zip", "丙/p.tgz"]
            )
            self.assertEqual(
                list(first), [f"{d}/p.tgz/same.log" for d in "甲乙丙"] + ["direct.log"]
            )
            self.assertEqual(len(list(self.incoming.glob("*.pack"))), 2)
            for d in "甲乙":
                self.assertFalse(
                    (self.incoming / first[f"{d}/p.tgz/same.log"]["id"]).exists()
                )
            self.assertEqual(
                (self.incoming / first["丙/p.tgz/same.log"]["id"]).read_bytes(), b"new"
            )
            calls.reset_mock()
            before = set(self.incoming.iterdir())
            second = self.preview("day2.zip", outer)
            self.assertEqual(list(second), list(first))
            self.assertTrue(all(first[k]["id"] != second[k]["id"] for k in first))
            (pack,) = set(self.incoming.iterdir()) - before
            self.assertEqual(pack.read_bytes(), outer)
            self.preview("direct.log", b"d")
            calls.assert_not_called()

    def test_hit_rolls_back_with_unsafe_parent(self):
        inner = zip_bytes({"ignored": b"123", "run.log": b"ok"})
        self.preview("before.zip", inner)
        before = set(self.incoming.iterdir())
        unsafe = tar_bytes({"cached.zip": inner, "../bad.log": b"no"})
        for _ in range(2):
            rows = self.preview("unsafe.tar", unsafe)
            self.assertIn("越界", rows["unsafe.tar"]["error"])
            self.assertEqual(set(self.incoming.iterdir()), before)
        with s.database() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM archive_manifests").fetchone()[0], 1
            )
            self.assertEqual(
                db.execute("SELECT count(*) FROM archive_inputs").fetchone()[0], 0
            )

    def test_replay_inner_at_new_depth_preserves_both_same_named_logs(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("run.log", b"first\n")
            with self.assertWarns(UserWarning):
                z.writestr("run.log", b"next\n")
        inner = tar_bytes({"logs.zip": buf.getvalue()}, mode="w")
        self.preview("old.tar", inner)
        outer = zip_bytes({"new/run.tar": inner})
        # Only the compressed outer ZIP crosses the upload boundary.
        self.assertLess(len(outer), len(inner))
        with patch.object(s, "MAX_UPLOAD", len(outer)):
            bid = self.preview("today.zip", outer)["new/run.tar/logs.zip/run.log"][
                "batch"
            ]
        with s.database() as db:
            db.execute(
                "UPDATE files SET shop='甲',status='queued' WHERE batch=?", (bid,)
            )
            ids = db.execute(
                """SELECT f.id,a.depth FROM files f JOIN archive_inputs a ON f.id=a.file_id
                   WHERE f.batch=? ORDER BY a.position""",
                (bid,),
            ).fetchall()
        self.assertEqual([depth for _, depth in ids], [2, 2])
        self.assertNotEqual(ids[0][0], ids[1][0])
        with (
            patch.object(s, "MAX_UPLOAD", len(outer)),
            patch.object(index, "request"),
            patch.object(index, "bulk", side_effect=list),
            patch.object(archive, "members", wraps=archive.members) as calls,
        ):
            self.assertTrue(ledger.work_one())
            self.assertTrue(ledger.work_one())
        self.assertEqual(
            [c.args[0] for c in calls.call_args_list],
            ["new/run.tar", "new/run.tar/logs.zip"],
        )
        with s.database() as db:
            versions = db.execute(
                "SELECT version FROM files WHERE batch=? ORDER BY rowid", (bid,)
            )
            self.assertEqual(
                [ledger.read_raw(v)["text"] for (v,) in versions], ["first\n", "next\n"]
            )

    def test_timestamp_in_log_paths_and_inner_archive_names(self):
        path = "logs/inst_cfg_out-1__2026-11-08_00:00:00.log"
        inner = "12:34:56/现场_23:59:59.tar.gz"
        body = tar_bytes({path: b"first\n", "logs/run.log": b"next\n"})
        outer = zip_bytes({inner: body})
        expected = [inner + "/" + path, inner + "/logs/run.log"]
        self.assertEqual(list(self.preview("first.zip", outer)), expected)
        with patch.object(archive, "members", wraps=archive.members) as calls:
            self.assertEqual(list(self.preview("second.zip", outer)), expected)
            calls.assert_not_called()

    def test_rotated_gzip_with_clock_time_does_not_reject_tar(self):
        rotated = "logs/inst_cfg_out-1__2026-11-08_00:00:00.log.gz"
        data = tar_bytes(
            {
                "logs/before.log": b"before",
                rotated: gzip.compress(b"archived"),
                "logs/after.log": b"after",
            }
        )
        rows = self.preview("cfg.tar.gz", data)
        self.assertEqual(list(rows), ["logs/before.log", "logs/after.log"])
        self.assertTrue(all(r["status"] == "preview" for r in rows.values()))

    def test_identical_log_paths_stay_with_their_own_upload_and_inner_pack(self):
        def pack(node):
            return tar_bytes(
                {
                    "logs/inst_run_out-1.log": b"output",
                    "logs/inst_run_out-1__2026-12-01_00:00:00.log.gz": gzip.compress(
                        b"skip"
                    ),
                    f"logs/c_run_A@{node}_0.log": b"main",
                }
            )

        a, b = pack("node-a"), pack("node-b")
        files = [
            ("first.tar.gz", a),
            ("second.tar.gz", b),
            ("nested.zip", zip_bytes({"a.tgz": a, "b.tgz": b})),
        ]
        for _ in range(2):
            bid = archive.preview(
                [
                    SimpleNamespace(filename=n, file=io.BytesIO(data))
                    for n, data in files
                ],
                next(iter(s.projects())),
            )
            with s.database() as db:
                rows = db.execute(
                    "SELECT instance FROM files WHERE batch=? ORDER BY rowid", (bid,)
                ).fetchall()
            self.assertEqual(
                [r[0] for r in rows],
                ["node-a"] * 2 + ["node-b"] * 2 + ["node-a"] * 2 + ["node-b"] * 2,
            )

    def test_reject_unsafe_paths_even_when_archive_contains_times(self):
        for name in (
            "../outside.log",
            r"dir\..\outside.log",
            "/etc/file.log",
            r"\\host\share\run.log",
            r"C:\logs\12:34:56.log",
            "D:relative.log",
            "dir/D:/run.log",
            "dir/ok.log:stream",
            "dir/12:34:56/../bad.txt",
            "log\x00bad.log",
        ):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "越界"):
                archive.safe_name(name)
        for pack in (zip_bytes, tar_bytes):
            body = pack({"logs/run_12:34:56.log": b"ok", "../bad.txt": b"no"})
            name = "sample.zip" if pack == zip_bytes else "sample.tar.gz"
            row = self.preview(name, body)[name]
            self.assertEqual(row["status"], "rejected")
            self.assertIn("../bad.txt", row["error"])
        self.assertEqual(list(self.incoming.iterdir()), [])

    def test_bad_inner_rolls_back_only_its_own_files(self):
        rows = self.preview(
            "总包.zip",
            zip_bytes(
                {
                    "坏.zip": b"invalid",
                    "空.tar.gz": tar_bytes({"说明.txt": b"ignore"}),
                    "不安全.zip": zip_bytes(
                        {"提前.log": b"rollback", "../无效.log": b"invalid"}
                    ),
                    "好.tar.gz": tar_bytes({"logs/run.log": b"keep"}),
                }
            ),
        )
        for path in ("坏.zip", "空.tar.gz", "不安全.zip"):
            self.assertEqual(rows[path]["status"], "rejected")
            self.assertTrue(rows[path]["error"])
        self.assertIn("没有 .log", rows["空.tar.gz"]["error"])
        self.assertIn("越界", rows["不安全.zip"]["error"])
        self.assertEqual(
            list(self.incoming.iterdir()),
            [self.incoming / rows["好.tar.gz/logs/run.log"]["id"]],
        )

    def test_depth_counts_archives_only(self):
        inner = zip_bytes(
            {"目录/run.log": b"ok", "过深.zip": zip_bytes({"run.log": b"no"})}
        )
        with patch.object(s, "MAX_ARCHIVE_DEPTH", 2):
            rows = self.preview("总包.zip", zip_bytes({"进程.zip": inner}))
        self.assertEqual(rows["进程.zip/目录/run.log"]["status"], "preview")
        self.assertIn("超过 2 层", rows["进程.zip/过深.zip"]["error"])

    def test_upload_and_expansion_have_independent_batch_limits(self):
        data = b"x" * 4096
        pack = tar_bytes({"run.log": data, "other.txt": b"!"})
        total = len(data) + 1
        self.assertLess(len(pack), len(data))
        with patch.multiple(s, MAX_UPLOAD=len(pack), MAX_EXPANDED=total):
            first = self.preview("first.tgz", pack)["run.log"]
            self.assertEqual((self.incoming / first["id"]).read_bytes(), data)
            with patch.object(archive, "members", wraps=archive.members) as calls:
                cached = self.preview("repeat.tgz", pack)["run.log"]
                calls.assert_not_called()
            self.assertEqual(cached["status"], "preview")
            before = set(self.incoming.iterdir())
            uploads = [
                SimpleNamespace(filename=name, file=io.BytesIO(pack))
                for name in ("first.tgz", "second.tgz")
            ]
            with self.assertRaisesRegex(ValueError, "上传大小"):
                archive.preview(uploads, next(iter(s.projects())))
            self.assertEqual(set(self.incoming.iterdir()), before)
            with patch.object(s, "MAX_EXPANDED", total - 1):
                rejected = self.preview("repeat.tgz", pack)["repeat.tgz"]
                self.assertEqual(rejected["status"], "rejected")
                self.assertIn("4.0 KiB", rejected["error"])
                self.assertEqual(set(self.incoming.iterdir()), before)

    def test_streamed_bytes_cannot_exceed_expansion_limit(self):
        with patch.object(s, "MAX_EXPANDED", 5):
            scan = archive.Scan(None, "project")
            scan.copy(io.BytesIO(b"abc"), None, 3)
            with self.assertRaisesRegex(archive.BatchLimit, "展开"):
                scan.copy(io.BytesIO(b"def"), None, 2)

    def test_limits_apply_across_inner_archives(self):
        blob = zip_bytes({"run.log": b"x" * 1200})
        outer = zip_bytes({"甲.zip": blob, "乙.zip": blob})
        for setting, limit in (("MAX_FILES", 3), ("MAX_EXPANDED", 2400)):
            with self.subTest(setting=setting), patch.object(s, setting, limit):
                rows = self.preview("总包.zip", outer)
                self.assertEqual(list(rows), ["总包.zip"])
                self.assertEqual(rows["总包.zip"]["status"], "rejected")
                self.assertIn("批次", rows["总包.zip"]["error"])
                self.assertEqual(list(self.incoming.iterdir()), [])

    def test_cold_and_warm_limits_match(self):
        inner = zip_bytes({"dir/": b"", "help.txt": b"abc", "logs/x.log": b"x" * 1500})
        outer = zip_bytes({"a.zip": inner, "b.zip": inner, "ok.log": b"ok"})
        total = 2 * (len(inner) + 1503) + 2

        def summary():
            rows = self.preview("batch.zip", outer)
            return [(p, r["status"], r["error"]) for p, r in rows.items()]

        for limits in (
            dict(MAX_FILES=8),
            dict(MAX_EXPANDED=total - 1),
            dict(MAX_FILE=1499),
            dict(MAX_ARCHIVE_DEPTH=1),
        ):
            with self.subTest(**limits):
                with s.database() as db:
                    db.execute("DELETE FROM archive_manifests")
                with patch.multiple(s, **limits):
                    cold = summary()
                self.assertTrue(any(state == "rejected" for _, state, _ in cold))
                summary()
                with patch.multiple(s, **limits):
                    self.assertEqual(summary(), cold)
        with (
            patch.multiple(
                s, MAX_EXPANDED=total, MAX_FILES=9, MAX_ARCHIVE_DEPTH=2, MAX_FILE=1500
            ),
            patch.object(archive, "members", wraps=archive.members) as calls,
        ):
            self.assertTrue(all(state == "preview" for _, state, _ in summary()))
            calls.assert_not_called()
            rows = self.preview(
                "new.zip", zip_bytes({"sub.zip": outer, "ok.log": b"ok"})
            )
            self.assertIn("超过 2 层", rows["sub.zip/a.zip"]["error"])
            self.assertEqual(rows["sub.zip/ok.log"]["status"], "preview")
