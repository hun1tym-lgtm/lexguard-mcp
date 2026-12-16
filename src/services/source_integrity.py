"""Conservative parsing of flattened technical standards and transport integrity."""
import hashlib
import json
import re
from collections import Counter

def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()

def image_ids(text):
    return list(dict.fromkeys(re.findall(r'<img\b[^>]*\bid\s*=\s*["\x27](\d+)["\x27]', text, re.I)))

def technical_extract(body, number):
    # A heading can follow Korean text, punctuation or an image tag without whitespace.
    # Do not treat decimals, a suffix of a longer number, or prose citations as headings.
    pattern = r'(?<!\d)(?<!\d\.)(\d+(?:\.\d+)+)\s+(?=[가-힣"“「(]|\d+(?:\.\d+)+\b)'
    candidates = []
    for m in re.finditer(pattern, body):
        pos = m.start()
        # Space-separated inline references are not reliable paragraph boundaries.
        # Explicit newline, start, or concatenated text is the observed API format.
        if pos and body[pos-1].isspace() and '\n' not in body[max(0,pos-8):pos]:
            continue
        candidates.append((tuple(map(int,m[1].split("."))),m))
    key = tuple(map(int,number.split(".")))
    hits = [(k,m) for k,m in candidates if k==key and m[1]==number]
    if not hits:
        return {"error":"기술기준 번호를 확인하지 못했습니다.","requested_number":number}
    def fallback(reason):
        return {"requested_number":number,"matched_number":None,"body":body,
                "extraction":"full_fallback","extraction_method":"ambiguous_flat_text",
                "extraction_complete":False,"child_numbers":[],"child_count":0,
                "extraction_start":None,"extraction_end":None,"related_tables":[],
                "unresolved_references":image_ids(body),"warnings":[reason],
                "note":"경계 불명확: 전체 원문 반환"}
    # An inline repetition of the requested number followed by prose may be
    # another heading lost in whitespace normalization. Fail closed.
    repeats = list(re.finditer(r'(?<!\d)(?<!\d\.)'+re.escape(number)+r'\s+(?=[가-힣"“「])',body))
    if len(repeats)>1 or len(hits)!=1:
        return fallback("동일 번호의 경계 후보가 여러 개입니다.")
    start = hits[0][1].start()
    previous = key
    children = []
    end = len(body)
    boundary = "document_end"
    for current,m in candidates:
        if m.start()<=start:
            continue
        # Require contiguous depth-first numbering; suspicious references/gaps fail closed.
        if current == previous+(1,):
            pass
        elif len(current)<=len(previous) and current[:-1]==previous[:len(current)-1] and current[-1]==previous[len(current)-1]+1:
            pass
        else:
            return fallback("번호 순서 또는 계층 경계가 불명확합니다.")
        if current[:len(key)]!=key:
            end=m.start()
            boundary="next_heading"
            break
        children.append(m[1])
        previous=current
    extracted=body[start:end]
    # Check heading-like unrecognized descendants; preserve the whole source if uncertain.
    for m in re.finditer(r'(?<!\d)(?<!\d\.)'+re.escape(number)+r'(?:\.\d+)+\s+(?=[가-힣"“「])', extracted):
        n=m.group().strip()
        if n not in children:
            return fallback("미분류 하위 번호 후보가 있습니다.")
    refs=list(dict.fromkeys(re.findall(r'표\s*(\d+(?:\.\d+)+)',extracted)))
    ids=image_ids(extracted)
    return {"requested_number":number,"matched_number":number,"body":extracted,
            "extraction":"subtree","extraction_method":"contiguous_hierarchy",
            "extraction_start":start,"extraction_end":end,"boundary":boundary,
            "child_numbers":children,"child_count":len(children),
            "extraction_complete":True,"related_tables":refs,
            "unresolved_references":ids,"warnings":["이미지 내용은 별도 확인 필요"] if ids else [],
            "note":"번호 계층 및 원문 범위 검증; 이미지 내용은 미검증"}

def verify_pages(pages, expected_hash=None):
    """Verify received envelopes, never imply upstream document/visual completeness."""
    if not pages:
        return {"source_complete":False,"checksum_verified":False,"json_valid":False,"missing_pages":[],"duplicate_pages":[]}
    first=pages[0]
    total=first.get("total_pages",0)
    if type(total) is not int or not 1<=total<=10000:
        return {"source_complete":False,"checksum_verified":False,"json_valid":False,"error":"invalid total_pages"}
    counts=Counter(p.get("page") for p in pages)
    missing=[i for i in range(1,total+1) if i not in counts]
    duplicates=[i for i,n in counts.items() if n>1]
    keys=("name","version_id","effective_date","section","total_pages","source_sha256")
    consistent=all(all(p.get(k)==first.get(k) for k in keys) for p in pages)
    ordered=all(type(i) is int and i in range(1,total+1) for i in counts) and not missing and not duplicates
    page_hashes_valid=all(isinstance(p.get("source_text"),str) and (not p.get("page_sha256") or digest(p["source_text"])==p["page_sha256"]) for p in pages)
    ordered=ordered and page_hashes_valid
    raw="".join(p.get("source_text","") for p in sorted(pages,key=lambda x:x["page"])) if ordered else ""
    actual=digest(raw) if ordered else None
    valid=False
    if ordered:
        try:
            json.loads(raw)
            valid=True
        except ValueError:
            pass
    expected=expected_hash or first.get("source_sha256")
    checksum=bool(expected and actual==expected and first.get("source_sha256")==expected)
    return {"total_pages":total,"retrieved_pages":len(pages),"missing_pages":missing,
            "duplicate_pages":duplicates,"version_consistent":consistent if all(first.get(k) is not None for k in ("name","version_id","effective_date")) else None,"json_valid":valid,
            "source_sha256":expected,"reconstructed_sha256":actual,"checksum_verified":checksum,
            "source_complete":bool(ordered and consistent and valid and checksum),"page_hashes_valid":page_hashes_valid,
            "unresolved_images":image_ids(raw.replace(r'\"','"')) if ordered else []}
