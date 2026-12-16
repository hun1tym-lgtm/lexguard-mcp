"""Read-only legal research: preserve source data, never guess exact matches."""
import asyncio
import json
import re
from urllib.parse import quote, urljoin, urlsplit, parse_qsl, urlencode, urlunsplit
import requests
from ..repositories.base import BaseLawRepository, LAW_API_BASE_URL, LAW_API_SEARCH_URL

def normalized(s):
    return re.sub(r"\s+", "", str(s)).replace("ㆍ", "·")

def seq(value):
    return value if isinstance(value, list) else [value] if isinstance(value, dict) else []

def page_text(value, page=1):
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
    return {"source_text": chunks[page-1], "page": page, "total_pages": len(chunks),
            "complete": len(chunks)==1, "next_page": page+1 if page<len(chunks) else None,
            "note": "source_text는 원문 JSON의 연속 부분입니다. 다음 페이지가 있으면 모두 조회하세요."}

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

class ResearchService(BaseLawRepository):
    def fetch(self, url, params):
        _, error = self.attach_api_key(params, None, url)
        if error:
            return error
        response = requests.get(url, params=params, timeout=15)
        error = self.validate_drf_response(response)
        if error:
            return error
        response.raise_for_status()
        return response.json()

    def lookup(self, name, kind="law", section="index", number=None, page=1, version_id=None):
        try:
            target = "law" if kind=="law" else "admrul"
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
                    # Flattened technical text has no reliable paragraph delimiters.
                    # Preserve full body and identify the requested literal marker; never guess its end.
                    if not re.search(r"(?<![\d.])"+re.escape(number)+r"(?![\d.])",body):
                        return {"error":"기술기준 번호를 확인하지 못했습니다."}
                    value = {"requested_number":number,"body":body,"note":"원문에 줄바꿈이 없어 전체 본문을 반환합니다. 해당 번호와 하위 조건을 확인하세요."}
                else:
                    return {"error":"행정규칙 본문 구조 미지원"}
            elif section=="article":
                key = article_key(number)
                selected = [a for a in articles if a.get("조문여부","조문")=="조문" and a.get("조문번호") and article_key(a["조문번호"],a.get("조문가지번호"))==key]
                if len(selected)!=1:
                    return {"error":"해당 조문을 정확하게 확인하지 못했습니다."}
                value = selected[0]
            elif section=="annex":
                value = [a for a in annexes if not number or str(a.get("별표번호","")).lstrip("0")==str(number).lstrip("0")]
                if not value:
                    return {"error":"해당 별표를 확인하지 못했습니다."}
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
            if value is None:
                return {"error":"원문에 요청한 항목이 없습니다."}
            result = page_text(value,page)
            return {"name":actual,"version_id":str(version_id),"section":section,"effective_date":info.get("시행일자"),"promulgation_date":info.get("공포일자") or info.get("발령일자"),"source_url":"https://www.law.go.kr/"+("법령/" if kind=="law" else "행정규칙/")+quote(actual),**result}
        except (requests.RequestException, ValueError, TypeError, KeyError, AttributeError):
            return {"error":"공식 원문 조회 또는 구조 검증 실패. 명칭과 조회 조건을 확인하세요."}

    async def get(self, **kwargs):
        return await asyncio.to_thread(self.lookup, **kwargs)
