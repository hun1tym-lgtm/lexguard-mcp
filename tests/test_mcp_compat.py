import json
import os
import unittest
from unittest.mock import AsyncMock, patch
from fastapi import FastAPI
from fastapi.testclient import TestClient
from src.routes.mcp_routes import register_mcp_routes
from src.services.health_service import HealthService
from src.routes.http_routes import register_http_routes

class MCPCompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.law = AsyncMock()
        self.law.search_law.return_value = {"laws": [], "total": 0}
        self.law.list_law_names.return_value = {"law_names": [], "total": 0}
        self.law.get_law_detail.return_value = {"law_name": "소방기본법", "articles": []}
        app = FastAPI()
        register_mcp_routes(app, self.law, HealthService())
        register_http_routes(app, self.law, HealthService())
        self.client = TestClient(app)
    def rpc(self, method, params=None, **kwargs):
        return self.client.post("/mcp", json={"jsonrpc":"2.0","id":1,"method":method,"params":params or {}}, **kwargs)
    def test_initialize(self):
        for version in ("2025-03-26", "2025-06-18", "2025-11-25"):
            self.assertEqual(self.rpc("initialize", {"protocolVersion":version}).json()["result"]["protocolVersion"], version)
    def test_notification_ping_and_get(self):
        response = self.client.post("/mcp", json={"jsonrpc":"2.0","method":"notifications/initialized"})
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.content, b"")
        self.assertEqual(self.rpc("ping").json()["result"], {})
        self.assertEqual(self.client.get("/mcp").status_code, 405)
    def test_tools(self):
        names = {t["name"] for t in self.rpc("tools/list").json()["result"]["tools"]}
        self.assertEqual(names, {"health","legal_qa_tool","document_issue_tool","search_admin_rule_tool","get_admin_rule_detail_tool","search_law_tool","list_law_names_tool","get_law_detail_tool"})
    def test_missing_tools_dispatch(self):
        for name, args, mock in (
            ("search_law_tool", {"query":"소방기본법"}, self.law.search_law),
            ("list_law_names_tool", {}, self.law.list_law_names),
            ("get_law_detail_tool", {"law_name":"소방기본법"}, self.law.get_law_detail),
        ):
            response = self.rpc("tools/call", {"name":name,"arguments":args}).json()
            self.assertIn("result", response)
            self.assertFalse(response["result"]["isError"])
            mock.assert_awaited_once()
    def test_invalid_tool_and_origin(self):
        self.assertEqual(self.rpc("tools/call", {"name":"unknown"}).json()["error"]["code"], -32602)
        self.assertEqual(self.rpc("ping", headers={"Origin":"https://untrusted.example"}).status_code, 403)
    def test_sse(self):
        response = self.rpc("ping", headers={"Accept":"text/event-stream"})
        self.assertTrue(response.headers["content-type"].startswith("text/event-stream"))
        self.assertEqual(json.loads(response.text.split("data: ",1)[1])["result"], {})
    def test_secret_not_returned(self):
        secret = "test-secret-123"
        with patch.dict(os.environ, {"LAW_API_KEY":secret}):
            response = self.rpc("tools/call", {"name":"health"})
            self.assertNotIn(secret, response.text)
            self.law.search_law.return_value = {"laws": [], "api_url": "https://example.org/?OC="+secret}
            response = self.rpc("tools/call", {"name":"search_law_tool","arguments":{"query":"소방기본법"}})
            self.assertNotIn(secret, response.text)

    def test_rest_routes_preserved(self):
        paths = self.client.get("/openapi.json").json()["paths"]
        for path in ("/health", "/tools/search_law_tool", "/tools/list_law_names_tool", "/tools/get_law_detail_tool", "/tools/search_admin_rule_tool", "/tools/get_admin_rule_detail_tool"):
            self.assertIn(path, paths)
        with patch.dict(os.environ, {"LAW_API_KEY": "test-secret-123"}):
            response = self.client.get("/health")
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("test-secret-123", response.text)
        response = self.client.post("/tools/search_law_tool", json={"query":"소방기본법"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "success")

    def test_invalid_protocol_and_missing_argument(self):
        self.assertEqual(self.rpc("ping", headers={"MCP-Protocol-Version":"invalid"}).status_code, 400)
        self.assertEqual(self.rpc("tools/call", {"name":"get_law_detail_tool","arguments":{}}).json()["error"]["code"], -32602)
        self.assertEqual(self.rpc("unknown").json()["error"]["code"], -32601)

    def test_rest_credential_redaction(self):
        with patch.dict(os.environ, {"LAW_API_KEY":"server-secret-123", "LAWGOKR_OC":"alias-secret-456"}):
            self.law.search_law.return_value = {"laws":[{"법령명":"소방기본법","법령상세링크":"https://example.org/?OC=other-secret","note":"alias-secret-456"}], "api_url":"https://example.org/?OC=server-secret-123"}
            response = self.client.post("/tools/search_law_tool", json={"query":"소방기본법"})
            self.assertEqual(response.status_code, 200)
            for secret in ("server-secret-123","alias-secret-456","other-secret"):
                self.assertNotIn(secret,response.text)
            self.assertIn("소방기본법",response.text)

    def test_repository_diagnostics_redact(self):
        from src.repositories.base import BaseLawRepository
        self.assertNotIn("tiny", BaseLawRepository.mask_api_key("tiny"))
        self.assertNotIn("sensitive", BaseLawRepository._sanitize_url("https://example.org/?oc=sensitive&target=law"))
        from unittest.mock import Mock
        upstream = Mock(status_code=403, headers={"Content-Type":"text/html"}, text="secret-in-body", url="https://example.org/?OC=sensitive")
        self.assertNotIn("secret-in-body", json.dumps(BaseLawRepository.validate_drf_response(upstream)))

    def test_concurrent_requests_use_server_credential(self):
        import asyncio
        import httpx
        from src.repositories.base import BaseLawRepository
        app = FastAPI()
        register_mcp_routes(app, self.law, HealthService())
        register_http_routes(app, self.law, HealthService())
        async def exercise():
            arrived = asyncio.Event()
            seen = []
            async def fake(req, arguments=None):
                seen.append((BaseLawRepository.get_api_key(arguments), os.environ["LAW_API_KEY"]))
                if len(seen) == 2:
                    arrived.set()
                await asyncio.wait_for(arrived.wait(), timeout=5)
                return {"laws": [], "total": 0}
            self.law.search_law.side_effect = fake
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                results = await asyncio.gather(
                    client.post("/tools/search_law_tool", json={"query":"소방기본법","env":{"LAW_API_KEY":"caller-one"}}),
                    client.post("/mcp", json={"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"search_law_tool","arguments":{"query":"소방기본법","env":{"LAW_API_KEY":"caller-two"}}}}),
                )
            self.assertEqual([x.status_code for x in results], [200,200])
            self.assertEqual(seen, [("server-only-secret","server-only-secret")]*2)
            self.assertEqual(os.environ["LAW_API_KEY"], "server-only-secret")
        with patch.dict(os.environ, {"LAW_API_KEY":"server-only-secret"}):
            asyncio.run(exercise())

    def test_log_formatter_redacts_tracebacks(self):
        import logging
        import sys
        from src.config.settings import CredentialFormatter
        with patch.dict(os.environ, {"LAW_API_KEY":"server-secret-123", "LAWGOKR_OC":"alias-secret-456"}):
            try:
                raise RuntimeError("https://example.org/?OC=third-secret&target=law alias-secret-456")
            except RuntimeError:
                record = logging.LogRecord("lexguard-mcp", logging.ERROR, __file__, 1, "error %s", ("server-secret-123",), sys.exc_info())
            rendered = CredentialFormatter().format(record)
            for secret in ("server-secret-123","alias-secret-456","third-secret"):
                self.assertNotIn(secret, rendered)
            self.assertIn("target=law", rendered)

if __name__ == "__main__":
    unittest.main()
