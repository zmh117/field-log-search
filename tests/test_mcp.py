"""Exercise the mounted MCP transport without starting the import worker."""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from mcp import Client

from app import settings as s
from app.main import app, mcp


class StatelessMCP(unittest.IsolatedAsyncioTestCase):
    async def test_independent_requests_on_the_same_endpoint(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(s, "DATA", Path(folder)))
        projects = {p: {"workshops": [p + "车间"]} for p in ("甲", "乙")}
        self.enterContext(patch.object(s, "projects", return_value=projects))
        s.setup()
        client = await self.enterAsyncContext(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://localhost"
            )
        )

        async def request(method, params, version="2026-07-28"):
            headers = {
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": version,
            }
            if version == "2026-07-28":
                headers["Mcp-Method"] = method
                if method == "tools/call":
                    headers["Mcp-Name"] = params["name"]
                params["_meta"] = {
                    "io.modelcontextprotocol/protocolVersion": version,
                    "io.modelcontextprotocol/clientInfo": {
                        "name": "test",
                        "version": "1",
                    },
                    "io.modelcontextprotocol/clientCapabilities": {},
                }
            response = await client.post(
                "/mcp/",
                headers=headers,
                json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            )
            response.raise_for_status()
            self.assertNotIn("mcp-session-id", response.headers)
            self.assertEqual(response.json()["id"], 1)
            return response.json()["result"]

        async def labels(project, version):
            result = await request(
                "tools/call",
                {"name": "list_labels", "arguments": {"project": project}},
                version,
            )
            self.assertEqual(
                json.loads(result["content"][0]["text"])["车间"], [project + "车间"]
            )

        async with mcp.session_manager.run():
            # Reuse the same JSON-RPC id without a prior handshake or a session cookie.
            await asyncio.gather(
                *(
                    labels(p, v)
                    for v in ("2026-07-28", "2025-11-25")
                    for p in "甲乙甲乙"
                )
            )
            legacy = await request(
                "initialize",
                {
                    "protocolVersion": "2025-06-18",
                    "clientInfo": {"name": "test", "version": "1"},
                    "capabilities": {},
                },
                "2025-06-18",
            )
            self.assertEqual(legacy["protocolVersion"], "2025-06-18")
            error = await request(
                "tools/call", {"name": "read_log", "arguments": {"version": "unknown"}}
            )
            self.assertTrue(error["isError"])
            self.assertIn("分卷版本不存在", error["content"][0]["text"])
            tools = (await request("tools/list", {}))["tools"]
            self.assertIn("search_logs", {t["name"] for t in tools})
            self.assertTrue(all(t["annotations"]["readOnlyHint"] for t in tools))


@unittest.skipUnless(os.getenv("FIELD_TEST_MCP_URL"), "需要运行中的两个 MCP 入口")
class LiveMCP(unittest.IsolatedAsyncioTestCase):
    async def test_shared_read_only_endpoints(self):
        base = os.environ["FIELD_TEST_MCP_URL"].rstrip("/")

        async def query(endpoint, mode):
            async with Client(base + endpoint, mode=mode) as client:
                self.assertEqual(
                    client.protocol_version,
                    "2026-07-28" if mode == "auto" else "2025-11-25",
                )
                tools = {t.name for t in (await client.list_tools()).tools}
                if endpoint == "/mcp":
                    self.assertIn("get_log_overview", tools)
                    result = await client.call_tool("get_log_overview", {})
                    self.assertFalse(result.is_error)
                    return json.loads(result.content[0].text)["total"]
                self.assertEqual(tools, {"IndexMappingTool", "SearchIndexTool"})
                result = await client.call_tool(
                    "SearchIndexTool",
                    {
                        "index": "field-logs",
                        "query_dsl": {"size": 0, "track_total_hits": True},
                    },
                )
                self.assertFalse(result.is_error)
                data = json.loads(result.content[0].text.split("\n", 1)[-1])
                return data["hits"]["total"]["value"]

        counts = await asyncio.gather(
            *(
                query(endpoint, mode)
                for endpoint in ("/mcp", "/opensearch/mcp")
                for mode in ("auto", "legacy")
            )
        )
        self.assertEqual(len(set(counts)), 1)
