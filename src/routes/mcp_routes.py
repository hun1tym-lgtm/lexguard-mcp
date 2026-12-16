"""Stateless MCP Streamable HTTP transport; REST routes remain independent."""
import json
import logging
import os
import re
from urllib.parse import quote, quote_plus
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from pydantic import ValidationError
from ..models import SearchLawRequest, ListLawNamesRequest, GetLawDetailRequest, SearchAdministrativeRuleRequest, GetAdminRuleDetailRequest
from ..services.administrative_rule_service import AdministrativeRuleService
from ..services.law_service import LawService
from ..services.health_service import HealthService
from ..services.smart_search_service import SmartSearchService
from ..services.situation_guidance_service import SituationGuidanceService
from ..utils.response_truncator import shrink_response_bytes
from ..utils.response_formatter import format_mcp_response
from ..services.research_service import ResearchService, page_text

logger = logging.getLogger("lexguard-mcp")
VERSIONS = {"2025-03-26", "2025-06-18", "2025-11-25"}
DEFAULT_VERSION = "2025-06-18"

def redact(value, extra_secrets=()):
    secrets = [os.getenv("LAW_API_KEY", ""), os.getenv("LAWGOKR_OC", ""), *extra_secrets]
    tokens = {encoded for secret in secrets if isinstance(secret, str) and secret.strip()
              for encoded in (secret, secret.strip(), quote(secret, safe=""), quote_plus(secret))}
    def clean(obj):
        if isinstance(obj, dict):
            return {k: ("[REDACTED]" if str(k).lower() in {"oc", "law_api_key", "lawgokr_oc", "api_key"} and isinstance(v, str) else clean(v)) for k, v in obj.items()}
        if isinstance(obj, list):
            return [clean(v) for v in obj]
        if isinstance(obj, str):
            obj = re.sub(r"(?i)([?&](?:oc|law_api_key|lawgokr_oc|api_key)=)[^&#\s\"<>]+", r"\1[REDACTED]", obj)
            for token in sorted(tokens, key=len, reverse=True):
                obj = obj.replace(token, "[REDACTED]")
        return obj
    return clean(value)

def register_mcp_routes(api: FastAPI, law_service: LawService, health_service: HealthService):
    smart = SmartSearchService()
    situation = SituationGuidanceService()
    admin = AdministrativeRuleService()
    tools_list = [
                        {
                            "name": "legal_qa_tool",
                            "priority": 1,
                            "category": "integrated",
                            "description": """법률 질문에 대한 법적 근거의 실마리를 제공합니다. 법령, 판례, 행정해석, 위원회 결정례 등을 통합 검색합니다.

답변 형식 (A 타입, 반드시 준수):
1) 한 줄 방향 제시 (예: 문제가 될 가능성이 있는 사안입니다)
2) 체크리스트 3개 이하 (판단 포인트)
3) 관련 법령/판례 방향만 언급 (조문 전체 인용 금지)
4) 판단 유보 문장 (본 답변은 법적 판단을 대신하지 않으며...)
5) 추가 정보 요청

금지: 이모지, 타이틀(법률 상담 결과 등), 조문 전체 인용, 단정적 결론, API 링크 노출""",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "query": {
                                        "type": "string",
                                        "description": "사용자의 법률 질문 (예: '프리랜서 근로자성 판례', '최근 5년 부당해고 판례', '개인정보보호법 해석')"
                                    },
                                    "max_results_per_type": {
                                        "type": "integer",
                                        "description": "타입당 최대 결과 수",
                                        "default": 3,
                                        "minimum": 1,
                                        "maximum": 10
                                    }
                                },
                                "required": ["query"]
                            },
                            "outputSchema": {
                                "type": "object",
                                "properties": {
                                    "success": {"type": "boolean"},
                                    "success_transport": {"type": "boolean"},
                                    "success_search": {"type": "boolean"},
                                    "has_legal_basis": {"type": "boolean"},
                                    "query": {"type": "string"},
                                    "domain": {"type": "string"},
                                    "detected_intent": {"type": "string"},
                                    "results": {"type": "object"},
                                    "sources_count": {"type": "object"},
                                    "total_sources": {"type": "integer"},
                                    "missing_reason": {"type": ["string", "null"]},
                                    "elapsed_seconds": {"type": "number"},
                                    "pipeline_version": {"type": "string"}
                                }
                            }
                        },
                        {
                            "name": "document_issue_tool",
                            "priority": 1,
                            "category": "document",
                            "description": """계약서나 약관 텍스트를 분석하여 조항별 이슈와 법적 근거의 실마리를 제공합니다.

답변 형식 (A 타입, 반드시 준수):
1) 한 줄 평가 (예: [당사자]에게 불리할 수 있는 조항들이 있습니다)
2) 주요 쟁점 조항 나열 (제○조: 문제점 2-3개)
3) 관련 법령/판례 방향만 언급
4) 판단 유보 문장
5) 추가 정보 요청

금지: 이모지, 타이틀(검토 결과 등), 심각도 표시(중대한/심각한), 조문 전체 인용, 단정적 조언""",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "document_text": {
                                        "type": "string",
                                        "description": "계약서/약관 등 문서 텍스트"
                                    },
                                    "auto_search": {
                                        "type": "boolean",
                                        "description": "조항별 추천 검색어로 자동 검색 수행 여부",
                                        "default": True
                                    },
                                    "max_clauses": {
                                        "type": "integer",
                                        "description": "자동 검색할 조항 수 제한",
                                        "default": 3,
                                        "minimum": 1,
                                        "maximum": 10
                                    },
                                    "max_results_per_type": {
                                        "type": "integer",
                                        "description": "타입당 최대 결과 수",
                                        "default": 3,
                                        "minimum": 1,
                                        "maximum": 10
                                    }
                                },
                                "required": ["document_text"]
                            },
                            "outputSchema": {
                                "type": "object",
                                "properties": {
                                    "success": {"type": "boolean"},
                                    "success_transport": {"type": "boolean"},
                                    "success_search": {"type": "boolean"},
                                    "auto_search": {"type": "boolean"},
                                    "analysis_success": {"type": "boolean"},
                                    "has_legal_basis": {"type": "boolean"},
                                    "document_analysis": {"type": "object"},
                                    "evidence_results": {"type": "array"},
                                    "missing_reason": {"type": ["string", "null"]},
                                    "legal_basis_block": {"type": "object"}
                                }
                            }
                        },
                        {
                            "name": "health",
                            "priority": 2,
                            "category": "utility",
                            "description": "서버 상태 확인. probe_api=true인 경우 공식 API 실제 연결을 확인합니다.",
                            "inputSchema": {
                                "type": "object",
                                "properties":{"probe_api":{"type":"boolean","default":false}},
                                "additionalProperties": False
                            },
                            "outputSchema": {
                                "type": "object",
                                "properties": {
                                    "success": {"type": "boolean"},
                                    "status": {"type": "string"},
                                    "environment": {"type": "object"},
                                    "message": {"type": "string"},
                                    "server": {"type": "string"},
                                    "api_ready": {"type": "boolean"},
                                    "api_status": {"type": "string"}
                                }
                            }
                        },
                        {
                            "name": "search_admin_rule_tool",
                            "priority": 3,
                            "category": "law",
                            "description": "행정규칙(훈령, 예규, 고시, 지침 등)을 검색합니다.",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "query": {"type": "string", "description": "행정규칙 검색어"},
                                    "page": {"type": "integer", "description": "페이지 번호 (기본값: 1)"},
                                    "per_page": {"type": "integer", "description": "페이지당 결과 수 (기본값: 10, 최대: 100)"}
                                },
                                "required": ["query"]
                            }
                        },
                        {
                            "name": "get_admin_rule_detail_tool",
                            "priority": 3,
                            "category": "law",
                            "description": "특정 행정규칙의 상세 정보를 조회합니다.",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "rule_name": {"type": "string", "description": "조회할 행정규칙의 이름 (예: '공무원 여비 규정')"}
                                },
                                "required": ["rule_name"]
                            }
                        }
                    , 
                        {"name": "search_law_tool", "description": "법령명 또는 키워드로 법령 검색", "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}, "page": {"type": "integer", "minimum": 1, "default": 1}, "per_page": {"type": "integer", "minimum": 1, "maximum": 100, "default": 10}}, "required": ["query"]}},
                        {"name": "list_law_names_tool", "description": "법령명 목록 조회", "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}, "page": {"type": "integer", "minimum": 1, "default": 1}, "per_page": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50}}}},
                        {"name": "get_law_detail_tool", "description": "정확한 법령명으로 법령 상세 및 조문 조회", "inputSchema": {"type": "object", "properties": {"law_name": {"type": "string"}}, "required": ["law_name"]}}
                    ]
    tools_list.append({"name":"research_law_source_tool","description":"정확한 법령/행정규칙 원문 조회. 질문에서 관련 법령을 검색한 후 정확한 명칭을 사용. index로 조문과 별표를 확인하고 article, annex, supplement, revision, attachments, history, full로 원문을 조회. NFPC/NFTC는 kind=rule. next_page가 있으면 계속 조회. 과거 버전은 공식 검색으로 확인한 일련번호 version_id를 명시. 개인정보 전송 금지.","inputSchema":{"type":"object","properties":{"name":{"type":"string"},"kind":{"type":"string","enum":["law","rule"],"default":"law"},"section":{"type":"string","enum":["index","article","annex","supplement","revision","attachments","attachment_content","history","full"],"default":"index"},"number":{"type":"string"},"attachment_id":{"type":"string","pattern":"^[0-9]{1,20}$"},"annex_item":{"type":"integer","minimum":1},"verify":{"type":"boolean","description":"서버 내부 전체 JSON 재조립 검증","default":false},"expected_sha256":{"type":"string","pattern":"^[a-f0-9]{64}$"},"numbers":{"type":"array","items":{"type":"string"},"minItems":1,"maxItems":10,"description":"법령의 여러 조문을 한 번에 조회"},"page":{"type":"integer","minimum":1,"default":1},"version_id":{"type":"string","pattern":"^[0-9]+$"}},"required":["name"],"additionalProperties":False}})
    research = ResearchService()
    # Standard annotations only; all tools are read-only.
    public_tools = [
        {**{k: v for k, v in tool.items() if k in {"name", "description", "inputSchema"}},
         "annotations": {"readOnlyHint": True, "openWorldHint": True}}
        for tool in tools_list
    ]
    tool_names = {tool["name"] for tool in public_tools}
    async def dispatch(name, args):
        if name == "research_law_source_tool":
            if set(args) - {"name","kind","section","number","numbers","page","version_id","verify","expected_sha256","attachment_id","annex_item"}:
                raise ValueError("unknown argument")
            if not isinstance(args.get("name"),str) or not args["name"].strip():
                raise ValueError("invalid name")
            if args.get("kind","law") not in ("law","rule") or args.get("section","index") not in ("index","article","annex","supplement","revision","attachments","attachment_content","history","full"):
                raise ValueError("invalid selector")
            if type(args.get("page",1)) is not int or args.get("page",1)<1:
                raise ValueError("invalid page")
            if "version_id" in args and (not isinstance(args["version_id"],str) or not args["version_id"].isdigit()):
                raise ValueError("invalid version")
            if len(args["name"]) > 300:
                raise ValueError("name too long")
            if type(args.get("verify",False)) is not bool or ("expected_sha256" in args and (not isinstance(args["expected_sha256"],str) or not re.fullmatch(r"[a-f0-9]{64}",args["expected_sha256"]))):
                raise ValueError("invalid verification argument")
            if "attachment_id" in args and (args.get("section")!="attachment_content" or not isinstance(args["attachment_id"],str) or not re.fullmatch(r"[0-9]{1,20}",args["attachment_id"])):
                raise ValueError("invalid attachment ID")
            if "annex_item" in args and (args.get("section")!="annex" or type(args["annex_item"]) is not int or args["annex_item"]<1):
                raise ValueError("invalid annex item")
            return await research.get(**args)
        if name == "health":
            return await health_service.check_health(probe_api=args.get("probe_api",False))
        if name == "search_law_tool":
            req = SearchLawRequest(**args)
            return await law_service.search_law(req, arguments=req.model_dump(exclude_none=True))
        if name == "list_law_names_tool":
            req = ListLawNamesRequest(**args)
            return await law_service.list_law_names(req, arguments=req.model_dump(exclude_none=True))
        if name == "get_law_detail_tool":
            req = GetLawDetailRequest(**args)
            return await law_service.get_law_detail(req, arguments=req.model_dump(exclude_none=True))
        if name == "search_admin_rule_tool":
            req = SearchAdministrativeRuleRequest(**args)
            return await admin.search_administrative_rule(req, arguments=req.model_dump(exclude_none=True))
        if name == "get_admin_rule_detail_tool":
            req = GetAdminRuleDetailRequest(**args)
            return await admin.get_administrative_rule_detail(req, arguments=req.model_dump(exclude_none=True))
        if name == "legal_qa_tool":
            return await smart.comprehensive_search_v2(args["query"], args.get("max_results_per_type", 3))
        if name == "document_issue_tool":
            return await situation.document_issue_analysis(args["document_text"], args.get("auto_search", True), args.get("max_clauses", 3), args.get("max_results_per_type", 3))
        raise ValueError("Unknown tool")

    @api.get("/mcp", include_in_schema=False)
    @api.delete("/mcp", include_in_schema=False)
    async def unsupported_stream():
        return Response(status_code=405, headers={"Allow": "POST"})

    @api.post("/mcp", include_in_schema=False)
    async def mcp_streamable_http(request: Request):
        # Optional explicit browser origin allowlist; reject untrusted origins.
        origin = request.headers.get("origin")
        allowed = {x.strip() for x in os.getenv("MCP_ALLOWED_ORIGINS", "https://chatgpt.com,https://chat.openai.com").split(",")}
        if origin and origin not in allowed:
            return Response(status_code=403)
        version = request.headers.get("mcp-protocol-version")
        if version and version not in VERSIONS:
            return Response(status_code=400)
        accept = request.headers.get("accept", "*/*")
        if not any(t in accept for t in ("application/json", "text/event-stream", "*/*")):
            return Response(status_code=406)
        if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            return Response(status_code=415)
        def reply(payload, status=200):
            if "application/json" not in accept and "text/event-stream" in accept and status == 200:
                return Response("data: " + json.dumps(payload, ensure_ascii=False) + "\n\n", media_type="text/event-stream")
            return JSONResponse(payload, status_code=status)
        def error(code, message, rid=None, status=200):
            return reply({"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}, status)
        try:
            body = bytearray()
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > 262144:
                    return error(-32600, "Request too large", status=413)
            data = json.loads(body)
        except Exception:
            return error(-32700, "Parse error", status=400)
        if not isinstance(data, dict) or data.get("jsonrpc") != "2.0" or not isinstance(data.get("method"), str):
            return error(-32600, "Invalid request", status=400)
        rid, method = data.get("id"), data["method"]
        params = data.get("params", {})
        if "id" not in data:
            return Response(status_code=202)
        if not isinstance(params, dict):
            return error(-32602, "Invalid params", rid)
        if method == "initialize":
            requested = params.get("protocolVersion")
            result = {"protocolVersion": requested if isinstance(requested,str) and requested in VERSIONS else DEFAULT_VERSION, "capabilities": {"tools": {}}, "serverInfo": {"name": "lexguard-mcp", "version": "1.2.1"}}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": public_tools}
        elif method == "tools/call":
            name, args = params.get("name"), params.get("arguments", {})
            if not isinstance(name, str) or name not in tool_names or not isinstance(args, dict):
                return error(-32602, "Unknown tool or invalid arguments", rid)
            schema = next(t["inputSchema"] for t in public_tools if t["name"] == name)
            if any(k not in args for k in schema.get("required", [])):
                return error(-32602, "Missing required argument", rid)
            try:
                raw = await dispatch(name, args)
                safe = redact(raw)
                if name == "research_law_source_tool" and "source_sha256" in raw and safe != raw:
                    safe = {"error":"원문에 보호 대상 정보가 포함되어 무결성을 유지한 반환이 불가능합니다."}
                if name in {"get_law_detail_tool","get_admin_rule_detail_tool"} and "detail" in safe and len(json.dumps(safe,ensure_ascii=False).encode("utf-8"))>6500:
                    safe = {**{k:v for k,v in safe.items() if k!="detail"}, "detail": None, "detail_paginated": True, "next_tool":"research_law_source_tool", **page_text(safe["detail"])}
                if name == "research_law_source_tool":
                    safe["success"] = "error" not in safe
                    safe["_meta"] = {"response_type": safe.get("section", "error"), "fields": sorted(k for k in safe if k != "_meta")}
                    result = {"content":[{"type":"text","text":json.dumps(safe,ensure_ascii=False)}],"structuredContent":safe,"isError":not safe["success"]}
                else:
                    result = redact(format_mcp_response(safe, name))
                if len(json.dumps(result,ensure_ascii=False).encode("utf-8"))>22000:
                    result = {"content":[{"type":"text","text":"응답이 너무 큽니다. 검색 범위를 좁히거나 research_law_source_tool로 조문/페이지 단위 조회하세요."}],"isError":True}
            except (ValidationError, KeyError, TypeError, ValueError):
                return error(-32602, "Invalid tool arguments", rid)
            except Exception:
                logger.error("MCP tool execution failed: %s", name)
                result = {"content": [{"type": "text", "text": "Tool execution failed"}], "isError": True}
        else:
            return error(-32601, "Method not found", rid)
        return reply({"jsonrpc": "2.0", "id": rid, "result": result})
