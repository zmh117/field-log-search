import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import settings as s
from app.main import app, list_labels, list_projects


class SharedLabels(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.object(s, "DATA", Path(temp.name)))
        self.enterContext(
            patch.object(
                s,
                "projects",
                return_value={"甲": {"workshops": ["默认车间"]}, "乙": {}},
            )
        )
        s.setup()
        # Drive the confirmation transaction without starting a background worker.
        self.a, self.b = TestClient(app), TestClient(app)
        self.addCleanup(self.a.close)
        self.addCleanup(self.b.close)

    def preview(self, client, project="甲", count=1):
        response = client.post(
            "/api/batches",
            data={"project": project},
            files=[("files", (f"{i}.log", b"test\n")) for i in range(count)],
        ).raise_for_status()
        path = "/api/batches/" + response.json()["id"]
        return path, client.get(path).json()["files"]

    def remove(self, **item):
        return self.b.request("DELETE", "/api/labels", json=item)

    def test_first_start_keeps_historical_shops_but_does_not_reseed(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(s, "DATA", Path(folder)),
        ):
            db = sqlite3.connect(s.DATA / "ledger.sqlite")
            with db:
                db.execute(
                    "CREATE TABLE files(id TEXT, batch TEXT, status TEXT, shop TEXT, version TEXT)"
                )
                db.execute(
                    "INSERT INTO files VALUES('old', 'archive', 'done', '现场旧车间', 'v1')"
                )
            db.close()
            s.setup()
            self.assertIn("现场旧车间", list_labels()["车间"])
            self.remove(name="车间", value="现场旧车间").raise_for_status()
            s.setup()
            self.assertNotIn("现场旧车间", list_labels()["车间"])
            with s.database() as db:
                self.assertEqual(
                    db.execute("SELECT shop FROM files").fetchone()[0], "现场旧车间"
                )

    def test_history_pages_do_not_shift_when_a_colleague_uploads(self):
        with s.database() as db:
            db.executemany(
                "INSERT INTO batches VALUES(?, '甲', 1)", [(str(i),) for i in range(55)]
            )
        first = self.a.get("/api/batches").json()
        self.assertEqual(len(first), 50)
        path, _ = self.preview(self.b)
        recent = self.a.get("/api/batches?limit=4").json()
        self.assertEqual(len(recent), 4)
        self.assertEqual(recent[0]["id"], path.split("/")[-1])
        self.assertEqual(recent[0]["pending"], 1)
        second = self.a.get("/api/batches", params={"before": first[-1]["id"]}).json()
        self.assertCountEqual([r["id"] for r in first + second], map(str, range(55)))

    def test_shared_choices_and_snapshot_survive_restart(self):
        self.a.post("/api/labels", json={"name": " 产线 "}).raise_for_status()
        self.a.post(
            "/api/labels", json={"name": "产线", "value": "一线"}
        ).raise_for_status()
        self.assertEqual(self.b.get("/api/labels").json()["产线"], ["一线"])
        path, (file,) = self.preview(self.a)
        self.assertNotIn("观澜001", list_labels()["车间"])
        payload = [
            {
                "id": file["id"],
                "shop": " 观澜001 ",
                "tags": [" 排查 ", "排查"],
                "labels": {"环境": " 生产 ", "基地": "深圳", "产线": "一线"},
            }
        ]
        self.a.post(path + "/confirm", json=payload).raise_for_status()
        self.assertIn("观澜001", self.b.get("/api/labels").json()["车间"])
        self.assertIn("观澜001", list_projects()["乙"]["workshops"])
        self.assertEqual(list_labels()["环境"], ["生产"])
        before = self.b.get(path).json()
        self.assertEqual(before["files"][0]["shop"], "观澜001")
        self.assertCountEqual(
            before["files"][0]["tags"], ["环境=生产", "基地=深圳", "产线=一线", "排查"]
        )
        for shop in ["默认车间", "观澜001"]:
            self.remove(name="车间", value=shop).raise_for_status()
        self.remove(name="产线").raise_for_status()
        self.remove(name="基地").raise_for_status()
        s.setup()
        self.assertEqual(list_labels(), {"车间": [], "环境": ["生产"]})
        self.assertEqual(self.a.get(path).json(), before)
        self.a.post("/api/labels", json={"name": "产线"}).raise_for_status()
        self.assertEqual(list_labels()["产线"], [])

    def test_invalid_and_stale_assignments_are_atomic(self):
        path, (a, b) = self.preview(self.a, count=2)
        self.remove(name="环境").raise_for_status()
        first = {"id": a["id"], "shop": "新车间", "labels": {"基地": "甲"}}
        for invalid in [
            {"shop": " "},
            {"shop": "甲" * 81},
            {"labels": {"环境": "测试"}},
            {"labels": {"车间": "乙"}},
            {"labels": {"基地": "  "}},
            {"tags": ["x" * 81]},
            {"tags": list(map(str, range(25)))},
        ]:
            rows = [first, {**first, "id": b["id"], **invalid}]
            self.assertEqual(self.a.post(path + "/confirm", json=rows).status_code, 400)
            self.assertEqual(self.b.get(path).json()["summary"], {"preview": 2})
            self.assertEqual(list_labels(), {"车间": ["默认车间"], "基地": []})
        self.assertEqual(self.remove(name="车间").status_code, 400)
        for name in ["", "项目", "车间", "a=b", "x" * 33]:
            self.assertEqual(
                self.a.post("/api/labels", json={"name": name}).status_code, 400
            )

    def test_two_uploaders_share_one_suggestion(self):
        jobs = []
        for client, project in [(self.a, "甲"), (self.b, "乙")]:
            path, (file,) = self.preview(client, project)
            jobs.append(
                (
                    client,
                    path,
                    [{"id": file["id"], "shop": "观澜001", "labels": {"环境": "生产"}}],
                )
            )
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [
                pool.submit(client.post, path + "/confirm", json=rows)
                for client, path, rows in jobs
            ]
            for result in results:
                result.result().raise_for_status()
        self.assertEqual(list_labels()["车间"].count("观澜001"), 1)
        self.assertEqual(list_labels()["环境"], ["生产"])
