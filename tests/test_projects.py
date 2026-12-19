import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import settings as s, source
from app.main import app, list_projects


class SharedProjects(unittest.TestCase):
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
                return_value={"甲": {"sources": {"模块": "file:///demo"}}},
            )
        )
        s.setup()
        self.a, self.b = TestClient(app), TestClient(app)
        self.addCleanup(self.a.close)
        self.addCleanup(self.b.close)

    def preview(self, name):
        return self.b.post(
            "/api/batches",
            data={"project": name},
            files={"files": ("run.log", b"hello\n")},
        )

    def test_shared_names_preserve_history_and_confirmation_requires_active_project(
        self,
    ):
        self.a.post("/api/projects", json={"name": " 新工程 "}).raise_for_status()
        ref = {"name": "新工程", "project_key": "新工程"}
        self.assertIn("新工程", self.b.get("/api/projects").json())
        path = "/api/batches/" + self.preview("新工程").raise_for_status().json()["id"]
        self.a.patch(
            "/api/projects", json={**ref, "new_name": "改名后"}
        ).raise_for_status()
        self.assertEqual(self.b.get("/api/batches").json()[0]["project"], "改名后")
        detail = self.b.get(path).json()
        self.assertEqual(detail["project"], "改名后")
        self.assertEqual(
            self.b.request("DELETE", "/api/projects", json=ref).status_code, 400
        )
        ref["name"] = "改名后"
        self.a.request("DELETE", "/api/projects", json=ref).raise_for_status()
        s.setup()
        self.assertNotIn("改名后", list_projects())
        self.assertTrue(list_projects(include_deleted=True)["改名后"]["deleted"])
        self.assertEqual(self.b.get(path).json(), detail)
        for name in ("新工程", "改名后"):
            self.assertEqual(self.preview(name).status_code, 400)
            self.assertEqual(
                self.a.post("/api/projects", json={"name": name}).status_code, 400
            )
        items = [
            {
                "id": detail["files"][0]["id"],
                "shop": "车间一",
                "labels": {"环境": "测试"},
            }
        ]
        self.assertEqual(self.b.post(path + "/confirm", json=items).status_code, 400)
        self.assertEqual(self.b.get(path).json(), detail)
        self.a.post("/api/projects/restore", json=ref).raise_for_status()
        self.b.post(path + "/confirm", json=items).raise_for_status()
        self.assertEqual(self.b.get(path).json()["files"][0]["tags"], ["环境=测试"])

    def test_seed_rename_preserves_svn_and_does_not_revive_after_restart(self):
        ref = {"project_key": "甲", "name": "甲"}
        self.a.patch("/api/projects", json={**ref, "new_name": "乙"}).raise_for_status()
        s.setup()
        self.assertEqual(list(list_projects()), ["乙"])
        self.assertEqual(list_projects()["乙"]["sources"], ["模块"])
        with self.assertRaisesRegex(ValueError, "数字 SVN"):
            source.source_tree("乙", "模块", "HEAD")
        for name in ("甲", "乙", "  ", "多\n行", "a" * 81):
            self.assertEqual(
                self.b.post("/api/projects", json={"name": name}).status_code, 400
            )
        ref["name"] = "乙"
        self.a.request("DELETE", "/api/projects", json=ref).raise_for_status()
        s.setup()
        self.assertFalse(list_projects())
        self.assertEqual(
            self.a.get("/api/projects?include_deleted=true").json()["乙"][
                "project_key"
            ],
            "甲",
        )

    def test_concurrent_create_and_conflicting_rename(self):
        with ThreadPoolExecutor(2) as executor:
            results = list(
                executor.map(
                    lambda client: client.post(
                        "/api/projects", json={"name": "同名"}
                    ).status_code,
                    (self.a, self.b),
                )
            )
        self.assertCountEqual(results, [200, 400])
        response = self.a.patch(
            "/api/projects",
            json={"name": "甲", "project_key": "甲", "new_name": "同名"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertCountEqual(list_projects(), ["甲", "同名"])
