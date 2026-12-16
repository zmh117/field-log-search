"""Regression tests for rotation, byte retention and stable references, without a search node."""

import io
import os
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pydantic import ValidationError

from app import archive, index, ledger, settings as s, source


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        patches = [
            patch.object(s, "DATA", Path(self.temp.name)),
            patch.object(index, "bulk", self.bulk),
            patch.object(ledger, "add_membership"),
            patch.object(index, "supersede", self.supersede),
            patch.object(index, "request"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        s.setup()
        self.docs = {}
        self.day = datetime(2026, 9, 1, 13, tzinfo=s.ZONE)
        self.row = dict(
            project="p",
            shop="甲",
            path="c_run_A@node_0.log",
            source_hint="",
            batch="b",
            tags="[]",
        )

    def bulk(self, ops):
        for _, key, doc in ops:
            self.docs[key] = doc

    def supersede(self, gen, start, seq):
        for doc in self.docs.values():
            if doc["gen"] == gen and doc["record_start"] == start:
                doc["retired"] = seq

    def put(self, data, day, **kwargs):
        path = s.DATA / "stage"
        path.write_bytes(data)
        with s.database() as db:
            return ledger.ingest(
                db, self.row | kwargs, path, self.day + timedelta(days=day), day + 1
            )

    def visible(self, day):
        ms = index.instant((self.day + timedelta(days=day)).timestamp())
        return [
            d
            for d in self.docs.values()
            if d["retired"] == index.FOREVER and d["valid_from"] <= ms < d["expires"]
        ]

    def package(self, entries, *, shop="甲", hint="", name="batch.zip"):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as pack:
            for path, body in entries:
                pack.writestr(
                    zipfile.ZipInfo(path), body, compress_type=zipfile.ZIP_DEFLATED
                )
        bid = archive.preview(
            [SimpleNamespace(filename=name, file=stream)], next(iter(s.projects()))
        )
        with s.database() as db:
            if shop:
                db.execute(
                    "UPDATE files SET status='queued',shop=?,source_hint=? WHERE batch=?",
                    (shop, hint, bid),
                )
        return bid

    def imported(self, batch):
        while ledger.work_one():
            pass
        with s.database() as db:
            rows = db.execute(
                "SELECT * FROM files WHERE batch=? ORDER BY rowid", (batch,)
            ).fetchall()
        for row in rows:
            self.assertEqual(row["status"], "done", row["error"])
        return rows

    def test_archive_duplicate_uses_version_without_extracting_logs(self):
        entries = [(self.row["path"], b"old data\n")]
        (first,) = self.imported(self.package(entries))
        pieces = list((s.DATA / "pieces").iterdir())
        with (
            patch.object(archive, "members", side_effect=AssertionError("意外解压")),
            patch.object(ledger, "ingest", side_effect=AssertionError("意外重建")),
        ):
            batch = self.package(entries, name="other.zip")
            self.assertEqual(
                [p.suffix for p in (s.DATA / "incoming").iterdir()], [".pack"]
            )
            (second,) = self.imported(batch)
        self.assertEqual(
            (second["kind"], second["version"]), ("重复", first["version"])
        )
        self.assertEqual(list((s.DATA / "pieces").iterdir()), pieces)
        self.assertEqual(ledger.add_membership.call_args.args[2]["batch"], batch)

    def test_fallback_once_for_partial_reassignment(self):
        entries = [(f"c_run_X@node_{n}.log", f"body {n}\n".encode()) for n in range(3)]
        old = self.imported(self.package(entries))
        bid = self.package(entries, shop="乙")
        with s.database() as db:
            db.execute(
                "UPDATE files SET shop='甲' WHERE batch=? AND path=?",
                (bid, entries[1][0]),
            )
            db.execute("DELETE FROM archive_manifests")
        s.setup()
        with patch.object(archive, "members", wraps=archive.members) as calls:
            current = self.imported(bid)
        self.assertEqual(calls.call_count, 1)
        self.assertEqual([r["kind"] for r in current], ["新增", "重复", "新增"])
        self.assertEqual(current[1]["version"], old[1]["version"])
        for i in [0, 2]:
            self.assertNotEqual(current[i]["version"], old[i]["version"])
            self.assertEqual(
                ledger.read_raw(current[i]["version"])["text"], f"body {i}\n"
            )

    def test_unconfirmed_preview_and_ordinary_names(self):
        entries = [("app.log", b"plain\n")]
        self.package(entries, shop=None)
        for hint, kind in [
            ("", "新增"),
            ("", "新增"),
            ("A", "新增"),
            ("A", "重复"),
            ("B", "新增"),
        ]:
            (row,) = self.imported(self.package(entries, hint=hint))
            self.assertEqual(row["kind"], kind)
            self.assertEqual(ledger.read_raw(row["version"])["text"], "plain\n")

    def test_site_log_names_share_instance_across_deliveries(self):
        names = {
            "inst_run_out-1.log": "run",
            "inst_run_error-1.log": "run",
            "api_log.log": "api_log",
            "api_log_20261205_14-08-32.log": "api_log",
            "query_task_253_2026-12-02_15-35-23@run-pod_0.log": "query_task",
            "CTextTaskTest_253_2026-12-02_15-59-34@run-pod_0.log": "CTextTaskTest",
            "CRecordAudit_254_2026-11-20_09-36-24@run-pod_0.log": "CRecordAudit",
            "c_run_A@run-pod_0.log": "run",
        }
        entries = [("logs/" + n, b"message\n") for n in names]
        first = self.imported(self.package(entries))
        self.assertEqual(len({r["version"] for r in first}), len(names))
        self.assertTrue(all(not r["note"] for r in first))
        self.assertEqual(
            {Path(d["file"]).name: d["process"] for d in self.docs.values()}, names
        )
        self.assertEqual({d["instance"] for d in self.docs.values()}, {"run-pod"})
        with patch.object(archive, "members", side_effect=AssertionError("重复解包")):
            second = self.imported(self.package(entries, name="renamed.zip"))
        self.assertTrue(all(r["kind"] == "重复" for r in second))
        self.assertEqual([r["version"] for r in first], [r["version"] for r in second])
        changed = [(n.replace("run-pod", "run-other"), b) for n, b in entries]
        self.assertTrue(
            all(r["kind"] == "新增" for r in self.imported(self.package(changed)))
        )

    def test_instance_inference_is_conservative(self):
        entries = [
            ("logs/c_run_A@node-a_0.log", b"a"),
            ("logs/c_run_A@node-b_0.log", b"b"),
            ("logs/inst_run_out-1.log", b"mixed"),
            ("logs/api_log.log", b"mixed"),
            ("other/inst_run_out-1.log", b"separate"),
            ("one/c_run_A@node-c_0.log", b"c"),
            ("one/app.log", b"generic"),
            ("one/inst_cfg_error-1.log", b"unrelated"),
        ]
        for _ in range(2):
            for row in self.imported(self.package(entries)):
                if "@" not in row["path"]:
                    self.assertEqual(row["kind"], "新增")
                    self.assertIn("未识别实例", row["note"])

    def test_replay_never_accepts_missing_corrupt_or_mismatched_input(self):
        entries = [("app.log", b"plain\n")]
        self.package(entries, shop=None)
        for issue in ["缺失", "校验失败", "与预览不一致"]:
            batch = self.package(entries)
            with s.database() as db:
                (pid,) = db.execute(
                    "SELECT pack_id FROM archive_inputs JOIN files ON id=file_id WHERE batch=?",
                    (batch,),
                ).fetchone()
                path = s.DATA / "incoming" / (pid + ".pack")
                if issue == "缺失":
                    path.unlink()
                elif issue == "校验失败":
                    path.write_bytes(b"damaged")
                else:
                    db.execute(
                        "UPDATE files SET path='unexpected.log' WHERE batch=?", (batch,)
                    )
            self.assertTrue(ledger.work_one())
            with s.database() as db:
                status, error = db.execute(
                    "SELECT status,error FROM files WHERE batch=?", (batch,)
                ).fetchone()
                self.assertEqual(status, "failed")
                self.assertIn(issue, error)
                self.assertFalse(db.execute("SELECT * FROM versions").fetchall())

    @patch.object(s, "KEEP", 2)
    def test_archive_growth_rotation_and_expired_replay(self):
        mb = 1024**2
        old = (b"!" * 4095 + b"\n") * 256
        larger = old + (b"?" * 4095 + b"\n") * 1024

        def upload(day, body, expected, added):
            def size():
                return sum(p.stat().st_size for p in (s.DATA / "pieces").iterdir())

            before = size()
            with patch.object(s, "now", return_value=self.day + timedelta(days=day)):
                (row,) = self.imported(self.package([(self.row["path"], body)]))
            self.assertEqual((row["kind"], size() - before), (expected, added))
            return row["version"]

        first = upload(0, old, "新增", mb)
        second = upload(1, larger, "追加", 4 * mb)
        third = upload(1, b"X" + larger[1:], "新分卷", 5 * mb)
        self.assertNotEqual(second, third)
        self.assertEqual(upload(1, old, "重复", 0), first)
        self.assertEqual(
            ledger.read_raw(first, 256, 1, at=self.day)["text"], old[-4096:].decode()
        )
        day2 = self.day + timedelta(days=2)
        ledger.cleanup(day2)
        self.assertEqual(upload(2, larger, "重复", 0), second)
        with self.assertRaises(LookupError):
            ledger.read_raw(first, at=day2)
        self.assertTrue(
            ledger.read_raw(second, 257, 1, at=day2)["text"].startswith("?")
        )
        day3 = self.day + timedelta(days=3)
        ledger.cleanup(day3)
        self.assertEqual(upload(3, larger, "重复", 0), second)
        with self.assertRaises(LookupError):
            ledger.read_raw(second, at=day3)

    def test_import_settings_default_override_and_validation(self):
        env = s.DATA / ".env"
        with patch.dict(os.environ, {}, clear=True):
            defaults = s.ImportSettings(_env_file=env)
            self.assertEqual(defaults.RETENTION_DAYS, 90)
            self.assertEqual(defaults.MAX_BATCH_BYTES, 2 * 1024**3)
            self.assertEqual(defaults.MAX_EXPANDED_BYTES, 20 * 1024**3)
            env.write_text(
                "FIELD_BIND=127.0.0.1\nRETENTION_DAYS=30\nMAX_EXPANDED_BYTES=4096\n"
            )
            custom = s.ImportSettings(_env_file=env)
            self.assertEqual(custom.RETENTION_DAYS, 30)
            self.assertEqual(custom.MAX_BATCH_BYTES, defaults.MAX_BATCH_BYTES)
            self.assertEqual(custom.MAX_EXPANDED_BYTES, 4096)
            with patch.dict(os.environ, RETENTION_DAYS="7"):
                self.assertEqual(s.ImportSettings(_env_file=env).RETENTION_DAYS, 7)
            env.write_text("MAX_BATCH_BYTES=1024\n")
            custom = s.ImportSettings(_env_file=env)
            self.assertEqual(custom.MAX_BATCH_BYTES, 1024)
            self.assertEqual(custom.MAX_EXPANDED_BYTES, defaults.MAX_EXPANDED_BYTES)
            for key in ("RETENTION_DAYS", "MAX_BATCH_BYTES", "MAX_EXPANDED_BYTES"):
                for invalid in ("0", "-1", "1.5", "abc"):
                    env.write_text(f"{key}={invalid}")
                    with self.assertRaisesRegex(ValidationError, key):
                        s.ImportSettings(_env_file=env)

    def test_shorter_retention_preserves_old_prefix_only(self):
        first = b"[2026-09-01 01:00:00 tid=1] [INFO] original\n"
        with patch.object(s, "KEEP", 30):
            old = self.put(first, 0)[0]
        with patch.object(s, "KEEP", 1):
            self.assertEqual(self.put(first, 1)[:2], (old, "重复"))
            new = self.put(first + b"temporary continuation\n", 1)[0]
        self.assertIn("temporary", self.visible(1)[0]["preview"])
        midnight = (self.day + timedelta(days=2)).replace(hour=0)
        ledger.cleanup(midnight)
        self.assertEqual(ledger.read_raw(new, at=midnight)["text"], first.decode())
        (remaining,) = self.visible(2)
        self.assertEqual(remaining["preview"], first.decode())
        self.assertEqual(remaining["last_line"], 1)
        self.assertEqual(len(self.visible(29)), 1)
        self.assertFalse(self.visible(30))

    def test_expired_middle_does_not_join_unrelated_bytes(self):
        first = b"[2026-09-01 01:00:00 tid=1] [INFO] original\n"
        middle = first + b"short-lived\n"
        with patch.object(s, "KEEP", 30):
            self.put(first, 0)
        with patch.object(s, "KEEP", 1):
            self.put(middle, 1)
        with patch.object(s, "KEEP", 7):
            version = self.put(middle + b"continued\n", 2)[0]
        now = self.day + timedelta(days=3)
        ledger.cleanup(now)
        self.assertCountEqual(
            [d["preview"] for d in self.visible(3)], [first.decode(), "continued\n"]
        )
        with patch.object(s, "now", return_value=now):
            self.assertEqual(ledger.read_raw(version)["text"], first.decode())
            self.assertEqual(ledger.read_raw(version, 3)["text"], "continued\n")
            with self.assertRaises(LookupError):
                ledger.context(version, 2)
            self.assertEqual(ledger.context(version, 1)["records"][0]["last_line"], 1)
            self.assertEqual(ledger.context(version, 3)["records"][0]["line"], 3)

    def test_staging_cleanup_uses_configured_days(self):
        with s.database() as db:
            for name, age in [("preview", 4), ("failed", 4), ("recent", 2)]:
                (s.DATA / "incoming" / name).write_bytes(b"pending")
                db.execute(
                    "INSERT INTO files(id,status,created) VALUES(?,?,?)",
                    (
                        name,
                        "failed" if name == "failed" else "preview",
                        (self.day - timedelta(days=age)).timestamp(),
                    ),
                )
        with patch.object(s, "KEEP", 3):
            ledger.cleanup(self.day)
        self.assertEqual([p.name for p in (s.DATA / "incoming").iterdir()], ["recent"])

    def test_recovery_keeps_inputs_until_last_retry(self):
        incoming = s.DATA / "incoming"
        entries = [("a.log", b"first"), ("b.log", b"second")]
        self.package(entries, shop=None)
        batch = self.package(entries, shop=None)
        (pack,) = incoming.glob("*.pack")
        orphan = incoming / (s.uid() + ".pack")
        orphan.write_bytes(b"uncommitted")
        partial = incoming / s.uid()
        partial.write_bytes(b"interrupted")
        ledger.cleanup()
        self.assertTrue(orphan.exists() and partial.exists())
        s.setup()
        archive.cleanup_inputs(startup=True)
        self.assertFalse(orphan.exists() or partial.exists())
        self.assertTrue(pack.is_file())
        with s.database() as db:
            db.execute(
                "UPDATE files SET shop='甲',status='queued' WHERE batch=?", (batch,)
            )
        with patch.object(index, "bulk", side_effect=RuntimeError("temporary")):
            self.assertTrue(ledger.work_one())
        self.assertTrue(ledger.work_one())
        ledger.cleanup()
        self.assertTrue(pack.exists())
        with s.database() as db:
            self.assertEqual(
                db.execute(
                    "UPDATE files SET status='queued' WHERE batch=? AND status='failed'",
                    (batch,),
                ).rowcount,
                1,
            )
        with patch.object(
            archive, "members", side_effect=AssertionError("重试重复解压")
        ):
            self.imported(batch)
        self.assertFalse(pack.exists())
        self.package(entries, shop=None)
        self.assertEqual(len(list(incoming.glob("*.pack"))), 1)
        ledger.cleanup(s.now() + timedelta(days=s.KEEP + 1))
        self.assertEqual(list(incoming.iterdir()), [])

    @patch.object(s, "KEEP", 90)
    def test_append_across_midnight_then_rotate(self):
        a = b"[2026-09-01 10:01:00.123 tid=-12] [INFO] first\nold data"
        b = b" and new bytes\n[2026-09-02 11:00:00.000 tid=1] [INFO] next\n"
        old, _, _ = self.put(a, 0)
        new, kind, _ = self.put(a + b, 1)
        self.assertEqual(kind, "追加")
        self.assertEqual(self.put(a, 5)[:2], (old, "重复"))
        self.assertEqual(ledger.read_raw(old, at=self.day)["text"], a.decode())
        self.assertEqual(
            ledger.read_raw(new, at=self.day + timedelta(days=2))["text"],
            (a + b).decode(),
        )
        rotated, kind, _ = self.put(
            b"[2026-09-04 11:00:00.000 tid=1] [INFO] replacement\n", 3
        )
        self.assertNotEqual(old, rotated)
        with patch.object(s, "now", return_value=self.day + timedelta(days=5)):
            (original,) = ledger.context(old, 2)["records"]
            self.assertEqual(original["preview"], a.decode())
            self.assertEqual(original["last_line"], 2)
            with self.assertRaises(ValueError):
                ledger.context(old, 3)
        self.assertEqual(kind, "新分卷")
        self.assertEqual(len(self.visible(89)), 3)
        t = self.day + timedelta(days=90)
        ledger.cleanup(t)
        with self.assertRaises(LookupError):
            ledger.read_raw(old, at=t)
        self.assertEqual(ledger.read_raw(new, 2, at=t)["text"], b.decode())
        with patch.object(s, "now", return_value=t):
            with self.assertRaises(LookupError):
                ledger.context(old, 2)
            with self.assertRaises(LookupError):
                ledger.context(new, 1)
            tail = ledger.context(new, 2, 0, 1)["records"]
            self.assertEqual("".join(r["preview"] for r in tail), b.decode())
            self.assertTrue(tail[0]["focus"])
        self.assertFalse(any("old data" in str(d["message"]) for d in self.visible(90)))
        self.assertTrue(any("new bytes" in str(d["message"]) for d in self.visible(90)))

    def test_paging_long_multibyte_line(self):
        text = "立刻定位中文证据" * 10 + "\n下一行\n"
        version, _, _ = self.put(text.encode(), 0)
        chunks = []
        cursor = {"line": 1}
        with patch.object(s, "READ_BYTES", 17):
            while cursor:
                result = ledger.read_raw(version, at=self.day, **cursor)
                chunks.append(result["text"])
                cursor = result["next"]
        self.assertEqual("".join(chunks), text)

    def test_context_marks_large_records_and_limits_neighbors(self):
        text = "[2026-09-01 10:01:00 tid=2] [INFO] " + "仓库" * 500 + "\n"
        version, _, _ = self.put(text.encode(), 0)
        with patch.object(s, "now", return_value=self.day):
            (row,) = ledger.context(version, 1)["records"]
            self.assertTrue(row["truncated"])
            self.assertTrue(text.startswith(row["preview"]))
            self.assertLessEqual(len(row["preview"].encode()), 900)
            with self.assertRaises(ValueError):
                ledger.context(version, 1, before=11)

    def test_distinct_sources_and_truncation(self):
        a = self.put(b"alpha\nbeta\n", 0)[0]
        b = self.put(b"beta\n", 1)
        self.assertNotEqual(a, b[0])
        self.assertIn("重叠", b[2])
        self.assertNotEqual(a, self.put(b"alpha\nbeta\n", 0, shop="乙")[0])

    def test_archive_limits_and_chinese_names(self):
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as z:
            z.writestr("甲/现场.log", "文本".encode("gbk"))
        uploads = [
            SimpleNamespace(filename="样本.zip", file=data),
            SimpleNamespace(filename="坏.zip", file=io.BytesIO(b"!")),
        ]
        bid = archive.preview(uploads, next(iter(s.projects())))
        with s.database() as db:
            rows = list(
                db.execute(
                    "select path,status from files where batch=? order by rowid", (bid,)
                )
            )
        self.assertEqual(
            [tuple(r) for r in rows],
            [("甲/现场.log", "preview"), ("坏.zip", "rejected")],
        )
        self.assertEqual(ledger.decode("稀有文本".encode("gbk"))[0], "稀有文本")

    def test_fixture_counts(self):
        paths = sorted((s.ROOT / "logs").glob("*.log"))
        if len(paths) != 4:
            self.skipTest("现场样本目录未挂载")
        counts = []
        negatives = 0
        for p in paths:
            n = last = 0
            with p.open("rb") as f:
                for _, _, last, m, _ in ledger.records(f):
                    n += 1
                    negatives += int(m[2].startswith(b"-"))
            counts.append((n, last))
        self.assertEqual(
            counts, [(10956, 141078), (11366, 142346), (18965, 149166), (9002, 115755)]
        )
        self.assertEqual(negatives, 1202)


@unittest.skipUnless(shutil.which("svnadmin") and shutil.which("rg"), "需要 SVN 与 rg")
class CodeTests(unittest.TestCase):
    def test_simultaneous_revisions(self):
        import concurrent.futures

        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(s, "DATA", Path(folder) / "data"),
        ):
            root = Path(folder)
            s.setup()
            repo = root / "repo"
            subprocess.run(["svnadmin", "create", repo], check=True)
            url = repo.as_uri()
            wc = root / "wc"
            subprocess.run(["svn", "checkout", "-q", url, wc], check=True)
            file = wc / "Demo.cpp"
            file.write_text("old_field\n")
            subprocess.run(["svn", "add", "-q", file], check=True)
            subprocess.run(["svn", "commit", "-q", "-m", "v1", wc], check=True)
            file.write_text("new_field\n")
            subprocess.run(["svn", "commit", "-q", "-m", "v2", wc], check=True)
            with patch.object(
                s, "projects", return_value={"p": {"sources": {"mod": url}}}
            ):
                offline = repo.rename(root / "offline")
                with self.assertRaisesRegex(ValueError, "指定 SVN 修订无法取得"):
                    source.search_code("p", "2", "field")
                offline.rename(repo)
                with concurrent.futures.ThreadPoolExecutor() as pool:
                    hits = list(
                        pool.map(
                            lambda r: source.search_code("p", r, "field"), ["1", "2"]
                        )
                    )
                self.assertEqual(
                    [h["hits"][0]["text"] for h in hits], ["old_field", "new_field"]
                )
                self.assertEqual(
                    source.read_code("p", "1", "Demo.cpp")["lines"][0]["text"],
                    "old_field",
                )
                for rev in ("", "300"):
                    with self.assertRaises(ValueError):
                        source.search_code("p", rev, "field")


if __name__ == "__main__":
    unittest.main()
