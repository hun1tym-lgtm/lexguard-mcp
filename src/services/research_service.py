"""Read-only legal research: preserve source data, never guess exact matches."""
import asyncio
import json
import re
import time
from threading import RLock
from collections import OrderedDict
from copy import deepcopy
from datetime import date
from urllib.parse import quote, urljoin, urlsplit, parse_qsl, urlencode, urlunsplit
import requests
from .source_integrity import digest, image_ids, technical_extract, verify_pages
from .attachment_extract import extract_attachment
from ..repositories.base import BaseLawRepository, LAW_API_BASE_URL, LAW_API_SEARCH_URL

def normalized(s):
    return re.sub(r"\s+", "", str(s)).replace("ㆍ", "·")

def seq(value):
    return value if isinstance(value, list) else [value] if isinstance(value, dict) else []

def page_text(value, page=1, verify=False, identity=None):
    # Page the serialized source without omission; each page is valid outer JSON.
    original = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    chunks = []
    buf = []
    size = 0
    for ch in original:
        n = len(ch.encode("utf-8"))
        if size + n > 6500:
            chunks.append("".join(buf))
            buf, size = [], 0
        buf.append(ch)
        size += n
    chunks.append("".join(buf))
    if not 1 <= page <= len(chunks):
        return {"error": "페이지 범위 초과", "total_pages": len(chunks)}
    sha = digest(original)
    result = {"source_sha256":sha,"page_sha256":digest(chunks[page-1]),
            "source_bytes":len(original.encode("utf-8")),"page_bytes":len(chunks[page-1].encode("utf-8")),
            "hash_encoding":"UTF-8; compact JSON; ensure_ascii=False; key order preserved",
            "source_text": chunks[page-1], "page": page, "total_pages": len(chunks),
            "complete": page==len(chunks), "next_page": page+1 if page<len(chunks) else None,
            "note": "source_text는 원문 JSON의 연속 부분입니다. 다음 페이지가 있으면 모두 조회하세요."}
    if verify:
        result["verification"] = {**verify_pages([{**(identity or {}),"page":i+1,"total_pages":len(chunks),"source_text":part,"source_sha256":sha,"page_sha256":digest(part)} for i,part in enumerate(chunks)]),"scope":"server_internal","client_receipt_verified":None}
    return result

def article_key(number, branch=None):
    m = re.fullmatch(r"(?:제)?\s*(\d+)\s*(?:조)?(?:\s*의\s*(\d+))?", str(number).strip())
    if not m:
        raise ValueError("invalid article")
    return int(m[1]), int(m[2] or branch or 0)

def official_link(value):
    if not isinstance(value,str) or not value:
        return None
    url = urlsplit(urljoin("https://www.law.go.kr/",value))
    if url.scheme not in ("https","http") or url.hostname not in ("law.go.kr","www.law.go.kr") or url.username or url.password:
        return None
    query = urlencode([(k,v) for k,v in parse_qsl(url.query) if k.lower() not in {"oc","api_key","law_api_key","lawgokr_oc"}])
    return urlunsplit(("https",url.hostname,url.path,query,""))

def attachments(value):
    out = []
    if isinstance(value,dict):
        links = value.get("첨부파일링크", [])
        names = value.get("첨부파일명", [])
        links = links if isinstance(links,list) else [links]
        names = names if isinstance(names,list) else [names]
        for i, link in enumerate(links):
            safe = official_link(link)
            if safe:
                out.append({"field":"첨부파일링크","name":names[i] if i<len(names) else None,"url":safe})
        for k,v in value.items():
            if k in ("첨부파일링크","첨부파일명"):
                continue
            if ("링크" in k or "파일" in k) and isinstance(v,str):
                link = official_link(v) if v.startswith(("/","https://","http://")) else None
                if link:
                    out.append({"field":k,"url":link})
            elif isinstance(v,(dict,list)):
                out.extend(attachments(v))
    elif isinstance(value,list):
        for item in value:
            out.extend(attachments(item))
    return out

def technical_subtree(body, number):
    result = technical_extract(body, number)
    return result.get("body") if result.get("extraction_complete") else None

class ResearchService(BaseLawRepository):
    def __init__(self):
        super().__init__()
        self._cache = OrderedDict()
        self._lock = RLock()

    def fetch(self, url, params):
        key = (url, tuple(sorted(params.items())))
        # Serialize cache misses; bounded TTL prevents indefinite stale data.
        with self._lock:
            now = time.monotonic()
            cached = self._cache.get(key)
            if cached and now - cached[0] < 60:
                self._cache.move_to_end(key)
                return deepcopy(cached[1])
            result = self._fetch_uncached(url, dict(params))
            if isinstance(result, dict) and "error" not in result:
                self._cache[key] = (time.monotonic(), deepcopy(result))
                self._cache.move_to_end(key)
                while len(self._cache) > 32:
                    self._cache.popitem(last=False)
            return result

    def _fetch_uncached(self, url, params):
        _, error = self.attach_api_key(params, None, url)
        if error:
            return error
        for attempt in range(3):
            try:
                response = requests.get(url, params=params, timeout=(3,7), allow_redirects=False)
                if response.status_code in (429,500,502,503,504) and attempt<2:
                    time.sleep(0.25*2**attempt)
                    continue
                if 300 <= response.status_code < 400:
                    return {"error":"공식 API 리디렉션 거부"}
                error = self.validate_drf_response(response)
                if error:
                    return error
                response.raise_for_status()
                return response.json()
            except (requests.Timeout, requests.ConnectionError):
                if attempt==2:
                    return {"error":"공식 API 연결 시간 초과 또는 연결 실패","recovery_guide":"잠시 후 동일 버전으로 재조회하세요."}
                time.sleep(0.25*2**attempt)

    def lookup(self, name, kind="law", section="index", number=None, page=1, version_id=None, numbers=None, verify=False, expected_sha256=None, attachment_id=None, annex_item=None):
        try:
            target = "law" if kind=="law" else "admrul"
            explicit_version = bool(version_id)
            if numbers is not None and (section != "article" or kind != "law" or number is not None or not isinstance(numbers, list) or not 1 <= len(numbers) <= 10 or not all(isinstance(n, str) for n in numbers)):
                return {"error":"다중 조문은 법령 article에서 numbers 1~10개로 조회하세요."}
            if section=="history":
                if kind!="law":
                    return {"error":"행정규칙 연혁 검색은 아직 지원하지 않습니다."}
                data = self.fetch(LAW_API_SEARCH_URL, {"target":"eflaw","type":"JSON","query":name,"display":50,"page":page,"nw":1,"sort":"efdes"})
                if "error" in data:
                    return data
                root = data.get("LawSearch", {})
                rows = seq(root.get("law"))
                matches = [row for row in rows if normalized(row.get("법령명한글",""))==normalized(name)]
                return {"name":name,"section":"history","search_page":page,"total_search_results":root.get("totalCnt"),"versions":[{"version_id":row.get("법령일련번호"),"effective_date":row.get("시행일자"),"promulgation_date":row.get("공포일자"),"promulgation_number":row.get("공포번호"),"status":row.get("현행연혁코드"),"revision_type":row.get("제개정구분명")} for row in matches],"note":"검색 API의 연혁 후보입니다. 현행 여부 및 시행일은 원문 조회로 재확인하세요. 검색 페이지에 정확 일치가 없을 수도 있습니다."}
            if not version_id:
                data = self.fetch(LAW_API_SEARCH_URL, {"target":target,"type":"JSON","query":name,"display":100,"page":1})
                if "error" in data:
                    return data
                root = data.get("LawSearch", {}) if kind=="law" else (data.get("AdmRulSearch") or data.get("AdmrulSearch") or {})
                rows = seq(root.get("law" if kind=="law" else "admrul"))
                name_keys = ("법령명한글","법령명","lawNm") if kind=="law" else ("행정규칙명","admrulNm")
                matches = [row for row in rows if any(normalized(row.get(k,""))==normalized(name) for k in name_keys)]
                today = date.today().strftime("%Y%m%d")
                matches = [row for row in matches if str(row.get("시행일자") or "00000000") <= today and str(row.get("현행연혁코드") or "") not in ("연혁", "시행예정") and str(row.get("현행여부") or "") != "N"]
                if len(matches)!=1:
                    return {"error":"정확한 현행 명칭을 하나로 확인하지 못했습니다. 검색 결과를 확인하세요.","match_count":len(matches)}
                version_id = matches[0].get("법령일련번호" if kind=="law" else "행정규칙일련번호") or matches[0].get("admrulSeq")
                if not version_id:
                    return {"error":"원문 일련번호를 확인하지 못했습니다."}
            data = self.fetch(LAW_API_BASE_URL, {"target":target,"type":"JSON",("MST" if kind=="law" else "ID"):str(version_id)})
            if "error" in data:
                return data
            root = data.get("법령") if kind=="law" else (data.get("AdmRulService") or data.get("행정규칙"))
            if not isinstance(root, dict):
                return {"error":"지원되는 원문 구조를 확인하지 못했습니다."}
            info = root.get("기본정보", root.get("행정규칙기본정보", {}))
            actual = info.get("법령명_한글") or info.get("행정규칙명") or root.get("행정규칙명")
            if not actual or normalized(actual)!=normalized(name):
                return {"error":"원문 명칭 검증 실패","actual_name":actual}
            effective = str(info.get("시행일자") or "")
            actual_version = info.get("법령일련번호") if kind == "law" else info.get("행정규칙일련번호")
            if actual_version and str(actual_version) != str(version_id):
                return {"error":"원문 일련번호 불일치"}
            if not explicit_version and (effective > date.today().strftime("%Y%m%d") or info.get("현행여부") == "N"):
                return {"error":"현행 원문 검증 실패"}
            articles = seq(root.get("조문",{}).get("조문단위")) if isinstance(root.get("조문"),dict) else seq(root.get("조문"))
            annexes = seq(root.get("별표",{}).get("별표단위")) if isinstance(root.get("별표"),dict) else seq(root.get("별표"))
            if section=="article" and kind=="rule":
                body = root.get("조문내용")
                if isinstance(body,list):
                    key = article_key(number)
                    selected = []
                    for entry in body:
                        if isinstance(entry,str):
                            m = re.match(r"^제\s*\d+\s*조(?:\s*의\s*\d+)?",entry.strip())
                            if m and article_key(m.group())==key:
                                selected.append(entry)
                    if len(selected)!=1:
                        return {"error":"행정규칙 조문을 정확히 확인하지 못했습니다."}
                    value = selected[0]
                elif isinstance(body,str):
                    if not number or not re.fullmatch(r"\d+(?:\.\d+)+",number):
                        return {"error":"기술기준은 2.2.1 같은 번호를 입력하세요."}
                    value = technical_extract(body, number)
                    if "error" in value:
                        return value
                else:
                    return {"error":"행정규칙 본문 구조 미지원"}
            elif section=="article":
                if numbers is not None:
                    keys = [article_key(n) for n in numbers]
                    value = []
                    for n, key in zip(numbers, keys):
                        matches = [a for a in articles if a.get("조문여부","조문")=="조문" and a.get("조문번호") and article_key(a["조문번호"],a.get("조문가지번호"))==key]
                        value.append({"number":n,"article":matches[0]} if len(matches)==1 else {"number":n,"error":"조문을 정확히 확인하지 못했습니다."})
                    return {"name":actual,"version_id":str(version_id),"section":section,"effective_date":effective,"source_url":"https://www.law.go.kr/LSW/lsInfoP.do?lsiSeq="+str(version_id),**self.source_page(value,page,verify,expected_sha256,{"name":actual,"version_id":str(version_id),"effective_date":effective,"section":section})}
                key = article_key(number)
                selected = [a for a in articles if a.get("조문여부","조문")=="조문" and a.get("조문번호") and article_key(a["조문번호"],a.get("조문가지번호"))==key]
                if len(selected)!=1:
                    return {"error":"해당 조문을 정확하게 확인하지 못했습니다."}
                value = selected[0]
            elif section=="annex":
                value = [a for a in annexes if not number or str(a.get("별표번호","")).lstrip("0")==str(number).lstrip("0")]
                if not value:
                    return {"error":"해당 별표를 확인하지 못했습니다."}
            elif section=="attachment_content":
                files = attachments({"별표":root.get("별표"),"첨부파일":root.get("첨부파일")})
                selected = [f for f in files if parse_qsl(urlsplit(f["url"]).query)==[("flSeq",str(attachment_id))]]
                if len(selected)!=1:
                    return {"error":"해당 버전의 공식 첨부파일 ID를 확인하지 못했습니다."}
                item = selected[0]
                value = extract_attachment(item["url"],item.get("name") or "")
            elif section=="attachments":
                value = attachments({"별표":root.get("별표"),"첨부파일":root.get("첨부파일")})
                if not value:
                    return {"error":"원문에서 공식 첨부파일 링크를 확인하지 못했습니다."}
            elif section=="supplement":
                value = root.get("부칙")
            elif section=="revision":
                value = {"개정문":root.get("개정문"),"제개정이유":root.get("제개정이유")}
            elif section=="index":
                value = {"articles":[{k:a.get(k) for k in ("조문번호","조문가지번호","조문제목")} for a in articles],"annexes":[{k:a.get(k) for k in ("별표번호","별표가지번호","별표제목")} for a in annexes],"sections":list(root),"rule_body_type":type(root.get("조문내용")).__name__ if kind=="rule" else None}
            else:
                value = root
            if annex_item is not None:
                if section!="annex" or len(value)!=1:
                    return {"error":"별표 하나를 지정해야 합니다."}
                lines=value[0].get("별표내용")
                if not isinstance(lines,list):
                    return {"error":"별표 본문 구조 미지원"}
                flat=[line for group in lines for line in (group if isinstance(group,list) else [group])]
                markers=[(i,int(m[1])) for i,line in enumerate(flat) if isinstance(line,str) and (m:=re.match(r"^\s*(\d+)\.\s+",line))]
                hits=[i for i,n in markers if n==annex_item]
                if len(hits)!=1:
                    return {"error":"별표 항목 경계 불명확"}
                start=hits[0]
                end=next((i for i,n in markers if i>start),len(flat))
                value={"annex_item":annex_item,"lines":flat[start:end],"boundary_verified":False,"note":"번호 경계 후보에 따른 추출; 전체 별표와 대조 필요"}
            if value is None:
                return {"error":"원문에 요청한 항목이 없습니다."}
            result = self.source_page(value,page,verify,expected_sha256,{"name":actual,"version_id":str(version_id),"effective_date":effective,"section":section})
            return {"name":actual,"version_id":str(version_id),"section":section,"effective_date":info.get("시행일자"),"promulgation_date":info.get("공포일자") or info.get("발령일자"),"source_url":("https://www.law.go.kr/LSW/lsInfoP.do?lsiSeq="+str(version_id)) if kind=="law" else ("https://www.law.go.kr/행정규칙/"+quote(actual)),**result}
        except (requests.RequestException, ValueError, TypeError, KeyError, AttributeError):
            return {"error":"공식 원문 조회 또는 구조 검증 실패. 명칭과 조회 조건을 확인하세요."}

    @staticmethod
    def source_page(value, page, verify, expected_sha256, identity=None):
        result = page_text(value, page, verify, identity)
        if expected_sha256 and result.get("source_sha256") != expected_sha256:
            return {"error":"원문 해시 불일치: 첫 페이지부터 다시 조회하세요.","checksum_verified":False}
        return result

    async def get(self, **kwargs):
        return await asyncio.to_thread(self.lookup, **kwargs)
