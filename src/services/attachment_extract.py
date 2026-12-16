"""Bounded official attachment retrieval; no guessed table values."""
import hashlib
import io
import re
import time
import zipfile
from urllib.parse import urlsplit, parse_qs
import requests
from defusedxml import ElementTree as ET

MAX_BYTES=12*1024*1024
MAX_EXPANDED=48*1024*1024

def download(url):
    u=urlsplit(url)
    if (u.scheme!="https" or u.hostname not in {"law.go.kr","www.law.go.kr"} or
        u.username or u.password or u.port not in (None,443) or
        u.path not in {"/flDownload.do","/LSW/flDownload.do"} or
        not re.fullmatch(r"\d{1,20}",parse_qs(u.query).get("flSeq",[""])[0]) or
        set(parse_qs(u.query))!={"flSeq"}):
        raise ValueError("unapproved attachment URL")
    start=time.monotonic()
    with requests.get(url,stream=True,timeout=(4,8),allow_redirects=False) as response:
        if response.status_code!=200:
            raise ValueError("attachment HTTP failure")
        data=bytearray()
        for chunk in response.iter_content(65536):
            data.extend(chunk)
            if len(data)>MAX_BYTES or time.monotonic()-start>20:
                raise ValueError("attachment limit exceeded")
    return bytes(data)

def local(tag):
    return tag.rsplit("}",1)[-1]

def descendants(node,tag):
    return [x for x in node.iter() if local(x.tag)==tag]

def text_of(node):
    return "".join(x.text or "" for x in descendants(node,"t"))

def parse_hwpx(data):
    tables=[]
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        entries=z.infolist()
        if len(entries)>1000 or sum(x.file_size for x in entries)>MAX_EXPANDED:
            raise ValueError("archive limit exceeded")
        for x in entries:
            if x.flag_bits&1 or x.file_size>MAX_BYTES or x.filename.startswith("/") or ".." in x.filename.split("/") or "\\" in x.filename:
                raise ValueError("unsafe archive member")
        sections=sorted((x for x in entries if re.fullmatch(r"Contents/section\d+\.xml",x.filename)),key=lambda x:int(re.search(r"(\d+)\.xml",x.filename)[1]))
        if not sections:
            raise ValueError("HWPX sections absent")
        for entry in sections:
            root=ET.fromstring(z.read(entry))
            preceding=""
            for p in descendants(root,"p"):
                direct_tables=[t for t in p.iter() if local(t.tag)=="tbl"]
                if not direct_tables:
                    preceding=text_of(p) or preceding
                    continue
                for tbl in direct_tables:
                    # Nested tables are not silently flattened into a parent cell.
                    if len(descendants(tbl,"tbl"))!=1:
                        continue
                    rows=[]
                    for tr in (x for x in tbl if local(x.tag)=="tr"):
                        row=[]
                        for tc in (x for x in tr if local(x.tag)=="tc"):
                            addr=next(iter(descendants(tc,"cellAddr")),None)
                            span=next(iter(descendants(tc,"cellSpan")),None)
                            row.append({"paragraphs":[text_of(x) for x in descendants(tc,"p")],
                                        "address":dict(addr.attrib) if addr is not None else None,
                                        "span":dict(span.attrib) if span is not None else None})
                        rows.append(row)
                    tables.append({"section":entry.filename,"preceding_text":preceding,
                                   "attributes":dict(tbl.attrib),"rows":rows,
                                   "caption":text_of(next(iter(descendants(tbl,"caption")),ET.Element("empty"))),
                                   "verification":"structural_only"})
    return tables

def extract_attachment(url,filename):
    result={"url":url,"filename":filename,"status":"unresolved","accuracy_verified":False,"manual_review":True}
    try:
        data=download(url)
        result.update(file_sha256=hashlib.sha256(data).hexdigest(),file_bytes=len(data))
        if filename.lower().endswith(".hwpx"):
            result.update(method="hwpx_xml",tables=parse_hwpx(data))
            result["status"]="extracted" if result["tables"] else "unresolved"
        elif filename.lower().endswith(".pdf"):
            from pypdf import PdfReader
            reader=PdfReader(io.BytesIO(data),strict=True)
            if len(reader.pages)>100:
                raise ValueError("PDF page limit")
            result.update(method="pdf_text",pages=[{"page":i+1,"text":p.extract_text() or ""} for i,p in enumerate(reader.pages)],table_structure_verified=False)
            result["status"]="partial"
        else:
            result.update(method="unsupported",warning="이미지 및 HWP 판독 미지원")
    except Exception:
        result.update(status="unresolved",warning="공식 파일 다운로드 또는 구조 분석 실패")
    return result
