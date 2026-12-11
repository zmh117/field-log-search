import io
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app import archive, settings as s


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

    def preview(self, name, data):
        upload = SimpleNamespace(filename=name, file=io.BytesIO(data))
        bid = archive.preview([upload], next(iter(s.projects())))
        with s.database() as db:
            return {
                r["path"]: r
                for r in db.execute("SELECT * FROM files WHERE batch=?", (bid,))
            }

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

    def test_limits_apply_across_inner_archives(self):
        blob = zip_bytes({"run.log": b"x" * 1200})
        outer = zip_bytes({"甲.zip": blob, "乙.zip": blob})
        for setting, limit in (("MAX_FILES", 3), ("MAX_BATCH", 2400)):
            with self.subTest(setting=setting), patch.object(s, setting, limit):
                rows = self.preview("总包.zip", outer)
                self.assertEqual(list(rows), ["总包.zip"])
                self.assertEqual(rows["总包.zip"]["status"], "rejected")
                self.assertIn("批次", rows["总包.zip"]["error"])
                self.assertEqual(list(self.incoming.iterdir()), [])
