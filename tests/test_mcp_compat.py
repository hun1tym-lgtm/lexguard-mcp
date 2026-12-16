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
        self.assertEqual(names, {"health","legal_qa_tool","document_issue_tool","search_admin_rule_tool","get_admin_rule_detail_tool","search_law_tool","list_law_names_tool","get_law_detail_tool","research_law_source_tool"})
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

    def test_research_exact_article_and_pages(self):
        from src.services.research_service import ResearchService, page_text
        source = {"법령":{"기본정보":{"법령명_한글":"소방기본법","시행일자":"20260903"},"조문":{"조문단위":[{"조문번호":"16","조문제목":"소방활동","조문내용":"가"*3000},{"조문번호":"16","조문가지번호":"2","조문내용":"다른 조문"}]},"별표":{"별표단위":{"별표번호":"0001","별표내용":"기준"}},"부칙":{"부칙내용":"시행일"}}}
        service = ResearchService()
        with patch.object(service,"fetch",side_effect=[{"LawSearch":{"law":[{"법령명한글":"소방기본법","법령일련번호":"123"}]}},source]):
            result = service.lookup("소방기본법", section="article", number="제16조")
        self.assertEqual(result["effective_date"],"20260903")
        self.assertGreater(result["total_pages"],1)
        original = source["법령"]["조문"]["조문단위"][0]
        combined = "".join(page_text(original,i)["source_text"] for i in range(1,result["total_pages"]+1))
        self.assertEqual(json.loads(combined),original)
        self.assertNotIn("다른 조문",combined)

    def test_research_refuses_fuzzy_match(self):
        from src.services.research_service import ResearchService
        service = ResearchService()
        with patch.object(service,"fetch",return_value={"LawSearch":{"law":[{"법령명한글":"소방기본법 시행령","법령일련번호":"123"}]}}):
            self.assertIn("error",service.lookup("소방기본법"))

    def test_long_legacy_detail_has_continuation(self):
        self.law.get_law_detail.return_value = {"law_name":"소방기본법","detail":{"text":"가"*10000}}
        result = self.rpc("tools/call",{"name":"get_law_detail_tool","arguments":{"law_name":"소방기본법"}}).json()["result"]
        self.assertTrue(result["structuredContent"]["detail_paginated"])
        self.assertGreater(result["structuredContent"]["total_pages"],1)

    def test_observed_nfpc_structure_and_attachments(self):
        from src.services.research_service import ResearchService
        name = "피난기구의 화재안전성능기준(NFPC 301)"
        source = {"AdmRulService":{"행정규칙기본정보":{"행정규칙명":name,"시행일자":"20260301","현행여부":"Y"},"조문내용":["제1조(목적) 원문","제2조(적용범위) 원문","제2조의2(예외) 다른 조문"],"첨부파일":{"첨부파일링크":["http://law.go.kr/flDownload.do?flSeq=159242577","http://law.go.kr/flDownload.do?flSeq=159242581"],"첨부파일명":["본문.hwp","본문.pdf"]}}}
        service = ResearchService()
        with patch.object(service,"fetch",return_value=source):
            result = service.lookup(name,kind="rule",section="article",number="제2조",version_id="2100000269698")
            self.assertEqual(json.loads(result["source_text"]),"제2조(적용범위) 원문")
            result = service.lookup(name,kind="rule",section="attachments",version_id="2100000269698")
            files = json.loads(result["source_text"])
            self.assertEqual([f["name"] for f in files],["본문.hwp","본문.pdf"])
            self.assertTrue(all(f["url"].startswith("https://law.go.kr/") for f in files))

    def test_observed_nftc_flat_text(self):
        from src.services.research_service import ResearchService
        name = "피난기구의 화재안전기술기준(NFTC 301)"
        body = "2.2 설치제외2.2.1 다음의 기준2.2.1.1 하위 조건2.2.2 다른 기준"
        source = {"AdmRulService":{"행정규칙기본정보":{"행정규칙명":name},"조문내용":body}}
        service = ResearchService()
        with patch.object(service,"fetch",return_value=source):
            result = service.lookup(name,kind="rule",section="article",number="2.2.1",version_id="2100000275090")
            self.assertEqual(json.loads(result["source_text"])["body"],"2.2.1 다음의 기준2.2.1.1 하위 조건")

    def test_history_candidates_and_attachment_security(self):
        from src.services.research_service import ResearchService, official_link
        service = ResearchService()
        source = {"LawSearch":{"totalCnt":"2","law":[{"법령명한글":"소방기본법","법령일련번호":"123","현행연혁코드":"연혁","시행일자":"20200101"},{"법령명한글":"소방기본법 시행령","법령일련번호":"456"}]}}
        with patch.object(service,"fetch",return_value=source) as fetch:
            result = service.lookup("소방기본법",section="history",page=2)
            self.assertEqual([v["version_id"] for v in result["versions"]],["123"])
            self.assertEqual(fetch.call_args.args[1]["page"],2)
        self.assertIsNone(official_link("https://example.org/file.pdf"))
        self.assertEqual(official_link("/flDownload.do?flSeq=123&OC=secret"),"https://www.law.go.kr/flDownload.do?flSeq=123")

    def test_final_page_and_ambiguous_technical_reference(self):
        from src.services.research_service import page_text, technical_subtree
        value = {"body":"가"*8000}
        first = page_text(value)
        self.assertFalse(first["complete"])
        last = page_text(value,first["total_pages"])
        self.assertTrue(last["complete"])
        self.assertIsNone(last["next_page"])
        self.assertIsNone(technical_subtree("2.2 제목2.2.1 조건 2.2 본문 인용2.3 다음", "2.2"))
        self.assertEqual(technical_subtree("2.2 제목2.2.1 조건2.3 다음","2.2"),"2.2 제목2.2.1 조건")

    def test_batch_and_cached_upstream(self):
        from src.services.research_service import ResearchService
        source = {"법령":{"기본정보":{"법령명_한글":"소방기본법","시행일자":"20200101"},"조문":{"조문단위":[{"조문번호":"16","조문내용":"원문"},{"조문번호":"17","조문내용":"다음"}]}}}
        service = ResearchService()
        with patch.object(service,"_fetch_uncached",return_value=source) as fetch:
            result = service.lookup("소방기본법",section="article",numbers=["16","17","18"],version_id="123")
            rows = json.loads(result["source_text"])
            self.assertEqual(rows[0]["article"]["조문내용"],"원문")
            self.assertIn("error",rows[2])
            self.assertIn("lsiSeq=123",result["source_url"])
            service.lookup("소방기본법",section="article",number="17",version_id="123")
            self.assertEqual(fetch.call_count,1)

    def test_research_metadata_and_request_limit(self):
        from src.services.research_service import ResearchService
        with patch.object(ResearchService,"get",new_callable=AsyncMock,return_value={"section":"article","source_text":"{}","complete":True}):
            result = self.rpc("tools/call",{"name":"research_law_source_tool","arguments":{"name":"소방기본법","section":"article","numbers":["16","17"]}}).json()["result"]
            self.assertFalse(result["isError"])
            self.assertTrue(result["structuredContent"]["success"])
            self.assertEqual(result["structuredContent"]["_meta"]["response_type"],"article")
        self.assertEqual(self.client.post("/mcp",content=b"x"*262145,headers={"Content-Type":"application/json"}).status_code,413)

    def test_reject_future_implicit_version_and_mismatched_version(self):
        from src.services.research_service import ResearchService
        service = ResearchService()
        search = {"LawSearch":{"law":[{"법령명한글":"소방기본법","법령일련번호":"123","시행일자":"20990101"}]}}
        with patch.object(service,"fetch",return_value=search):
            self.assertIn("error",service.lookup("소방기본법"))
        source = {"법령":{"기본정보":{"법령명_한글":"소방기본법","법령일련번호":"456"}}}
        with patch.object(service,"fetch",return_value=source):
            self.assertIn("error",service.lookup("소방기본법",version_id="123"))

class SourceIntegrityTests(unittest.TestCase):
    def fixtures(self):
        from pathlib import Path
        return json.loads((Path(__file__).parent/"fixtures/fire_rules_20261216.json").read_text(encoding="utf-8"))

    def test_actual_nftc605(self):
        from src.services.source_integrity import technical_extract
        body=self.fixtures()["지하구의 화재안전기술기준(NFTC 605)"]["AdmRulService"]["조문내용"]
        result=technical_extract(body,"2.8")
        self.assertTrue(result["extraction_complete"],result.get("warnings"))
        self.assertEqual(result["body"],body[body.index("2.8 통합감시시설"):])
        self.assertEqual(result["child_numbers"],["2.8.1","2.8.1.1","2.8.1.2","2.8.1.3"])
        self.assertEqual(result["related_tables"],["2.8.1.3"])
        self.assertEqual(result["unresolved_references"],["166843413","166843415","166843417"])
        self.assertTrue(technical_extract(body,"2.8.1.3")["extraction_complete"])
        for n in ("1.4","1.5"):
            self.assertTrue(technical_extract(body,n)["extraction_complete"])
        self.assertIn("error",technical_extract(body,"9.99"))

    def test_actual_nftc301(self):
        from src.services.source_integrity import technical_extract
        body=self.fixtures()["피난기구의 화재안전기술기준(NFTC 301)"]["AdmRulService"]["조문내용"]
        result=technical_extract(body,"2.2")
        self.assertTrue(result["extraction_complete"],result.get("warnings"))
        self.assertEqual(result["body"],body[body.index("2.2 설치제외"):body.index("2.3 피난기구 설치의 감소")])
        self.assertEqual(result["child_count"],17)

    def test_integrity_failures(self):
        from src.services.research_service import page_text
        from src.services.source_integrity import verify_pages
        value={"text":"가"*9000}
        first=page_text(value,verify=True)
        pages=[{**page_text(value,i),"name":"법","version_id":"1","effective_date":"20200101","section":"full"} for i in range(1,first["total_pages"]+1)]
        self.assertTrue(verify_pages(pages)["source_complete"])
        self.assertFalse(verify_pages(pages[1:])["source_complete"])
        self.assertFalse(verify_pages(pages+[pages[0]])["source_complete"])
        self.assertFalse(verify_pages([dict(pages[0],version_id="2")]+pages[1:])["source_complete"])
        self.assertFalse(verify_pages([dict(pages[0],source_text="changed")]+pages[1:])["source_complete"])
        self.assertFalse(verify_pages(pages,"0"*64)["checksum_verified"])
        self.assertTrue(first["verification"]["checksum_verified"])
        self.assertIsNone(first["verification"]["client_receipt_verified"])

    def test_annex2_actual(self):
        from pathlib import Path
        from src.services.research_service import ResearchService
        data=json.loads((Path(__file__).parent/"fixtures/annex2_20261216.json").read_text(encoding="utf-8"))
        name="소방시설 설치 및 관리에 관한 법률 시행령"
        root={"법령":{"기본정보":{"법령명_한글":name,"시행일자":"20261002"},"별표":{"별표단위":data["annex"]}}}
        s=ResearchService()
        with patch.object(s,"fetch",return_value=root):
            result=s.lookup(name,section="annex",number="2",annex_item=28,version_id=data["version"],verify=True)
        lines=json.loads(result["source_text"])["lines"]
        flat=[line for group in data["annex"][0]["별표내용"] for line in (group if isinstance(group,list) else [group])]
        start=next(i for i,x in enumerate(flat) if x.strip().startswith("28. 지하구"))
        end=next(i for i,x in enumerate(flat) if x.strip().startswith("29. 국가유산"))
        self.assertEqual(lines,flat[start:end])

    def test_hwpx_structure_and_download_failure(self):
        import io,zipfile
        from src.services.attachment_extract import parse_hwpx,extract_attachment,download
        buf=io.BytesIO()
        with zipfile.ZipFile(buf,"w") as z:
            z.writestr("Contents/section0.xml",'<section><p><t>표 2.8.1.3</t></p><p><tbl rowCnt="1" colCnt="2"><tr><tc><cellAddr rowAddr="0" colAddr="0"/><cellSpan rowSpan="1" colSpan="2"/><p><t>원문</t></p></tc></tr></tbl></p></section>')
        tables=parse_hwpx(buf.getvalue())
        self.assertEqual(tables[0]["rows"][0][0]["span"]["colSpan"],"2")
        self.assertEqual(tables[0]["rows"][0][0]["paragraphs"],["원문"])
        with self.assertRaises(ValueError):
            download("https://example.org/flDownload.do?flSeq=1")
        with patch("src.services.attachment_extract.download",side_effect=ValueError):
            self.assertEqual(extract_attachment("https://law.go.kr/flDownload.do?flSeq=1","a.hwpx")["status"],"unresolved")

    def test_retry_timeout(self):
        import requests
        from src.services.research_service import ResearchService
        with patch.dict(os.environ,{"LAW_API_KEY":"test-secret-123"}),patch("src.services.research_service.requests.get",side_effect=requests.Timeout) as get,patch("src.services.research_service.time.sleep"):
            result=ResearchService()._fetch_uncached("https://www.law.go.kr/DRF/lawSearch.do",{})
        self.assertIn("error",result)
        self.assertEqual(get.call_count,3)

if __name__ == "__main__":
    unittest.main()
