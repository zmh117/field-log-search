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
        self.enterContext(patch("app.storage.search_disks", return_value=[]))
        self.enterContext(patch("app.index.read_only", return_value=False))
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
                    "CREATE TABLE files(id TEXT, batch TEXT, status TEXT, shop TEXT, version TEXT, tags TEXT)"
                )
                db.execute(
                    "INSERT INTO files VALUES('old', 'archive', 'done', '现场旧车间', 'v1','[]')"
                )
                db.execute(
                    "CREATE TABLE batches(id TEXT PRIMARY KEY,project TEXT,created REAL)"
                )
                db.execute("INSERT INTO batches VALUES('archive','甲',1)")
            db.close()
            s.setup()
            self.assertIn("现场旧车间", list_labels()["车间"])
            self.remove(
                name="车间", value="现场旧车间", project="甲"
            ).raise_for_status()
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
        self.assertNotIn("观澜001", list_projects()["乙"]["workshops"])
        self.assertIn("观澜001", list_projects()["甲"]["workshops"])
        self.assertEqual(list_labels()["环境"], ["生产"])
        before = self.b.get(path).json()
        self.assertEqual(before["files"][0]["shop"], "观澜001")
        self.assertCountEqual(
            before["files"][0]["tags"], ["环境=生产", "基地=深圳", "产线=一线", "排查"]
        )
        self.remove(project="甲", name="车间", value="默认车间").raise_for_status()
        self.remove(
            project="甲", environment="生产", base="深圳", name="车间", value="观澜001"
        ).raise_for_status()
        self.remove(name="产线").raise_for_status()
        self.remove(name="基地").raise_for_status()
        s.setup()
        self.assertEqual(list_labels(), {"车间": [], "环境": ["生产"]})
        self.assertEqual(self.a.get(path).json(), before)
        self.a.post("/api/labels", json={"name": "产线"}).raise_for_status()
        self.assertEqual(list_labels()["产线"], [])

    def test_project_is_the_only_required_assignment(self):
        for project in (None, "", "不存在"):
            response = self.a.post(
                "/api/batches",
                data={} if project is None else {"project": project},
                files={"files": ("test.log", b"test\n")},
            )
            self.assertIn(response.status_code, (400, 422))

        path, files = self.preview(self.a, "乙", count=4)
        items = [
            {"id": files[0]["id"]},
            {"id": files[1]["id"], "shop": "  ", "labels": {"环境": "", "基地": " "}},
            {"id": files[2]["id"], "labels": {"环境": "测试"}, "tags": ["排查"]},
            {"id": files[3]["id"], "shop": "一车间"},
        ]
        self.assertEqual(
            self.a.post(path + "/confirm", json=items[:-1]).status_code, 400
        )
        self.assertEqual(
            self.a.post(path + "/confirm", json=items).json(), {"queued": 4}
        )
        rows = self.b.get(path).json()["files"]
        self.assertEqual([r["shop"] for r in rows], ["", "", "", "一车间"])
        self.assertEqual([r["tags"] for r in rows[:2]], [[], []])
        self.assertCountEqual(rows[2]["tags"], ["环境=测试", "排查"])
        self.assertEqual(
            list_labels("乙"), {"环境": ["测试"], "基地": [], "车间": ["一车间"]}
        )
        self.assertEqual(list_projects()["乙"]["workshops"], ["一车间"])
        with s.database() as db:
            self.assertFalse(
                db.execute(
                    "SELECT 1 FROM locations WHERE project_key='乙' AND environment='' AND base='' AND shop=''"
                ).fetchone()
            )

    def test_invalid_and_stale_assignments_are_atomic(self):
        path, (a, b) = self.preview(self.a, count=2)
        self.remove(name="环境").raise_for_status()
        first = {"id": a["id"], "shop": "新车间", "labels": {"基地": "甲"}}
        for invalid in [
            {"shop": "一\n车间"},
            {"shop": "甲" * 81},
            {"labels": {"环境": "测试"}},
            {"labels": {"车间": "乙"}},
            {"labels": {"基地": "甲\n乙"}},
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

    def test_scoped_menu_edit_rename_and_branch_deletion(self):
        def add(name, value, env="", base="", project="甲"):
            return self.a.post(
                "/api/labels",
                json={
                    "name": name,
                    "value": value,
                    "project": project,
                    "environment": env,
                    "base": base,
                },
            )

        for env in ("测试环境", "生产环境", "验证环境"):
            add("环境", env).raise_for_status()
        for env, site, shop in [
            ("测试环境", "枣庄", "提取车间"),
            ("测试环境", "郴州", "包装车间"),
            ("生产环境", "枣庄", "生产车间"),
        ]:
            add("基地", site, env).raise_for_status()
            add("车间", shop, env, site).raise_for_status()
        self.assertEqual(add("基地", "孤立基地", "不存在").status_code, 400)
        self.assertEqual(add("车间", "孤立车间", "验证环境", "枣庄").status_code, 400)
        self.assertEqual(add("环境", "孤立环境", project="").status_code, 400)
        self.assertEqual(list(list_labels("甲")), ["环境", "基地", "车间"])
        self.assertCountEqual(
            list_labels("甲")["环境"], ["测试环境", "生产环境", "验证环境"]
        )
        self.assertEqual(list_labels("乙"), {"环境": [], "基地": [], "车间": []})
        self.assertEqual(list_labels("甲", "测试环境")["基地"], ["枣庄", "郴州"])
        self.assertEqual(list_labels("甲", "测试环境", "枣庄")["车间"], ["提取车间"])
        self.assertEqual(list_labels("甲", "验证环境")["车间"], [])
        self.assertEqual(
            list_labels("甲", base="枣庄")["车间"], ["提取车间", "生产车间"]
        )
        self.a.patch(
            "/api/projects",
            json={"name": "甲", "project_key": "甲", "new_name": "三九"},
        ).raise_for_status()
        params = {"project": "三九", "environment": "测试环境", "base": "枣庄"}
        self.assertEqual(
            self.b.get("/api/labels", params=params).json()["车间"], ["提取车间"]
        )
        self.remove(
            project="三九", name="基地", value="枣庄", environment="测试环境"
        ).raise_for_status()
        self.assertEqual(list_labels("三九", "测试环境")["基地"], ["郴州"])
        self.assertEqual(list_labels("三九", "生产环境", "枣庄")["车间"], ["生产车间"])
        self.remove(project="三九", name="环境", value="测试环境").raise_for_status()
        s.setup()
        paths = self.b.get("/api/label-catalog", params={"project": "三九"}).json()[
            "paths"
        ]
        self.assertFalse(any(row[0] == "测试环境" for row in paths))
        self.assertIn(["生产环境", "枣庄", "生产车间"], paths)
        self.assertIn(["", "", "默认车间"], paths)

    def test_per_file_paths_never_cross_and_removed_choices_leave_snapshots(self):
        path, files = self.preview(self.a, count=3)
        items = [
            {"id": file["id"], "shop": shop, "labels": {"环境": env, "基地": base}}
            for file, (env, base, shop) in zip(
                files,
                [
                    ("测试环境", "枣庄", "提取车间"),
                    ("测试环境", "郴州", "包装车间"),
                    ("生产环境", "枣庄", "生产车间"),
                ],
            )
        ]
        self.assertFalse(list_labels("甲")["环境"])
        self.a.post(path + "/confirm", json=items).raise_for_status()
        snapshot = self.b.get(path).json()
        self.assertEqual(list_labels("甲", "测试环境", "枣庄")["车间"], ["提取车间"])
        self.assertEqual(list_labels("甲", "生产环境", "郴州")["车间"], [])
        self.assertEqual(list_labels("甲", "测试环境", "郴州")["车间"], ["包装车间"])
        self.remove(project="甲", name="环境", value="测试环境").raise_for_status()
        s.setup()
        self.assertEqual(self.b.get(path).json(), snapshot)
        self.assertEqual(list_labels("甲", "测试环境")["车间"], [])
        self.assertEqual(list_labels("甲", "生产环境")["车间"], ["生产车间"])

    def test_upgrade_scopes_only_known_pairs_and_keeps_deleted_values_removed(self):
        with s.database() as db:
            db.execute("DROP TABLE locations")
            db.executemany(
                "INSERT INTO label_choices VALUES(?,?)",
                [
                    ("环境", "测试"),
                    ("基地", "枣庄"),
                    ("车间", "提取"),
                    ("车间", "默认车间"),
                ],
            )
            db.execute("INSERT INTO batches VALUES('old','乙',1)")
            db.execute(
                """INSERT INTO files(id,batch,shop,tags) VALUES('1','old','提取','["环境=测试","基地=枣庄"]')"""
            )
            db.execute(
                """INSERT INTO files(id,batch,shop,tags) VALUES('2','old','已删除车间','[]')"""
            )
        s.setup()
        self.assertEqual(list_labels("乙", "测试", "枣庄")["车间"], ["提取"])
        self.assertEqual(list_labels("甲")["车间"], ["默认车间"])
        self.assertEqual(list_labels("甲")["环境"], [])
        self.assertNotIn("已删除车间", list_labels()["车间"])
