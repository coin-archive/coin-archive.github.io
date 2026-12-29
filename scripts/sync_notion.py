#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""할인 아카이브: 노션 → 공개 data.js 동기화

GitHub Actions '노션 → 사이트 업데이트' 버튼(workflow_dispatch)에서 실행한다.
- 표준 라이브러리만 사용(urllib.request)
- 환경변수 NOTION_TOKEN: 저장소 Actions Secret. 값은 출력하거나 파일에 쓰지 않는다.
- 제품DB·할인 이력DB를 읽어 공개용 필드만 data.js 로 만든다.
  (로컬 build_data.py 의 변환·정렬·가격 규칙을 그대로 따른다)
- 기존 data.js 와 작품·이력 내용이 같으면 파일을 그대로 둔다(빈 커밋 방지).
- 개인정보·계정 식별 토큰이 나오면 data.js 를 쓰지 않고 실패(exit 1)한다.

사용: python scripts/sync_notion.py [출력경로=data.js]
"""
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib import error, request

API_BASE = "https://api.notion.com"

# 노션 '할인 아카이브' 페이지 아래 두 데이터베이스
SOURCES = {
    "products": {
        "label": "제품DB",
        "data_source_id": "4340a4ec-512f-8023-8f48-000b1b0f1a99",
        "database_id": "4340a4ec-512f-80ed-aaf7-ce6abb438921",
    },
    "history": {
        "label": "할인 이력DB",
        "data_source_id": "4340a4ec-512f-803c-a51a-000bdfb593b5",
        "database_id": "4340a4ec-512f-808d-8fe8-e2bac4b03f9c",
    },
}

KST = timezone(timedelta(hours=9))
SITE_ORDER = {"레진": 0, "봄툰": 1, "리디": 2, "미블": 3}
WON_BRANDS = {"리디", "미블"}

# 공개되면 안 되는 개인 식별 토큰은 원문 대신 SHA-256 해시로만 둔다.
_PRIVATE_TOKEN_SHA256 = {
    "1df55bc076d6634e7b0c12f43852b3d41ac07b032e2c33eed51d76bb79733032",
    "69a0d1521830adc6ab267a91240993ee98f002166dd2e9933d6cec1333b012ef",
    "68d745bef778cede0defafaa995ab6c5379a93a951375acd5cc0f87a9df5d1c2",
    "35632d2bf82df6b078f40e02987d5299254a7838c51ca23707739f92da970579",
    "e91246f11ce99f19a927291b47b14b79801184628854d4a4a4d1e0302cedf4d4",
}
_PRIVATE_TOKEN_LENGTHS = sorted({3, 4, 7, 8})
_BLOCKED_WORDS = ("notion", "last_edited", "created_by", "created_time")
# 이메일 주소 모양(예: someone@example.com). 작품명 앞의 '@'(예: @퍼피 러브)는 통과시킨다.
_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+")


class NotionError(RuntimeError):
    def __init__(self, status, code, message):
        super().__init__("HTTP %s %s: %s" % (status, code, message))
        self.status = status
        self.code = code
        self.message = message


def _post_json(url, version, token, body):
    data = json.dumps(body).encode("utf-8")
    req = request.Request(url, data=data, method="POST")
    req.add_header("Authorization", "Bearer " + token)
    req.add_header("Notion-Version", version)
    req.add_header("Content-Type", "application/json")
    last = None
    for attempt in range(5):
        try:
            with request.urlopen(req, timeout=60) as res:
                return json.loads(res.read().decode("utf-8"))
        except error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            try:
                payload = json.loads(raw)
            except Exception:
                payload = {}
            status = e.code
            code = payload.get("code", "")
            msg = payload.get("message", "")
            last = (status, code, msg)
            if status in (429, 500, 502, 503, 504):
                try:
                    wait = float(e.headers.get("Retry-After") or 0)
                except Exception:
                    wait = 0
                time.sleep(min(wait or (2 ** attempt), 30))
                continue
            raise NotionError(status, code, msg)
        except error.URLError as e:
            last = (0, "network", str(getattr(e, "reason", e)))
            time.sleep(2 ** attempt)
    raise NotionError(last[0], last[1], last[2])


def _query_pages(token, version, url):
    out = []
    cursor = None
    while True:
        body = {"page_size": 100}
        if cursor:
            body["start_cursor"] = cursor
        res = _post_json(url, version, token, body)
        out.extend(res.get("results") or [])
        if res.get("has_more") and res.get("next_cursor"):
            cursor = res["next_cursor"]
        else:
            break
    return out


def query_all(token, spec):
    """데이터소스 API(2025-09-03) 우선, 실패하면 데이터베이스 API(2022-06-28)로 조회."""
    attempts = [
        ("data_sources", "2025-09-03",
         "%s/v1/data_sources/%s/query" % (API_BASE, spec["data_source_id"])),
        ("databases", "2022-06-28",
         "%s/v1/databases/%s/query" % (API_BASE, spec["database_id"])),
    ]
    errors = []
    for mode, version, url in attempts:
        try:
            return _query_pages(token, version, url), mode
        except NotionError as e:
            errors.append("%s: %s" % (mode, e))
            if e.status in (401, 403):
                raise
            print("  · %s %s 방식 실패(%s) → 다른 방식 시도" % (spec["label"], mode, e), flush=True)
    raise NotionError(0, "query_failed", " / ".join(errors))


# ---------------------------------------------------------------- 노션 응답 정리
# 노션 REST API 속성값을 notion CLI 조회 결과와 같은 단순한 모양으로 바꾼다.
# (page id) 와 (properties) 외의 필드는 일부러 버린다 — 편집자·계정 정보가 섞이지 않게.

def _plain_text(items):
    parts = []
    for item in items or []:
        if isinstance(item, dict):
            t = item.get("plain_text")
            if t is None:
                t = (item.get("text") or {}).get("content", "")
            parts.append(t or "")
        elif isinstance(item, str):
            parts.append(item)
    return "".join(parts)


def _date_value(d):
    if not d:
        return None
    return {"start": d.get("start"), "end": d.get("end"), "time_zone": d.get("time_zone")}


def _norm_value(prop):
    if not isinstance(prop, dict):
        return prop
    t = prop.get("type")
    if t in ("title", "rich_text"):
        return _plain_text(prop.get(t))
    if t == "number":
        return prop.get("number")
    if t == "checkbox":
        return bool(prop.get("checkbox"))
    if t == "url":
        return prop.get("url")
    if t == "select":
        sel = prop.get("select")
        return sel.get("name") if sel else ""
    if t == "multi_select":
        return [x.get("name") for x in (prop.get("multi_select") or [])]
    if t == "status":
        st = prop.get("status")
        return st.get("name") if st else ""
    if t == "date":
        return _date_value(prop.get("date"))
    if t == "formula":
        f = prop.get("formula") or {}
        ft = f.get("type")
        if ft == "string":
            return f.get("string") or ""
        if ft == "number":
            return f.get("number")
        if ft == "boolean":
            return bool(f.get("boolean"))
        if ft == "date":
            return _date_value(f.get("date"))
        return None
    if t == "rollup":
        r = prop.get("rollup") or {}
        rt = r.get("type")
        if rt == "number":
            return {"type": "number", "number": r.get("number"), "function": r.get("function")}
        if rt == "date":
            return {"type": "date", "date": _date_value(r.get("date")), "function": r.get("function")}
        if rt == "array":
            return [_norm_value(x) for x in (r.get("array") or [])]
        return None
    if t == "relation":
        return [x.get("id") for x in (prop.get("relation") or []) if isinstance(x, dict) and x.get("id")]
    if t == "created_time":
        return prop.get("created_time")
    return None


def flatten_page(page):
    props = {}
    for name, prop in (page.get("properties") or {}).items():
        props[name] = _norm_value(prop)
    return {"id": page.get("id"), "properties": props}


# ---------------------------------------------------------------- data.js 만들기

def _dt(s):
    if not s:
        return None
    return datetime.fromisoformat(s)


def _ms(d):
    return int(d.timestamp() * 1000) if d else None


def _unit_of(brand):
    parts = [x.strip() for x in str(brand).split("·") if x.strip()]
    return "원" if parts and all(p in WON_BRANDS for p in parts) else "코인"


def _fmt_range(start, end):
    s, e = _dt(start), _dt(end)
    return "%s ~ %s" % (s.strftime("%y/%m/%d"), e.strftime("%y/%m/%d %H:%M"))


def _clean_text(v):
    if v is None:
        return ""
    return str(v).strip()


def build_products(raw_prod, raw_hist, now):
    """build_data.py 와 같은 규칙으로 공개 작품 목록(list)을 만든다."""
    def P(r):
        return r["properties"]

    hb = {r["id"]: r for r in raw_hist}

    def hist_obj(h, active_ids):
        hp = P(h)
        st = hp["할인 시작일"]["start"]
        en = hp["할인 종료일"]["start"]
        site = _clean_text(hp.get("할인 사이트명"))
        o = {
            "site": site,
            "cat": _clean_text(hp.get("카테고리")),
            "unit": _unit_of(site),
            "orig": hp.get("정상 가격(원)"),
            "disc": hp.get("할인 가격(원)"),
            "s": _ms(_dt(st)),
            "e": _ms(_dt(en)),
            "range": _fmt_range(st, en),
            "low": bool(_clean_text(hp.get("최저가 표시"))),
            "a": h["id"] in active_ids,
        }
        memo = _clean_text(hp.get("메모"))
        if memo:
            o["memo"] = memo
        url = hp.get("작품 URL")
        if url:
            o["url"] = url
        return o

    products = []
    skipped = 0
    for r in raw_prod:
        p = P(r)
        rel = [x for x in (p.get("할인 이력DB") or []) if x in hb]
        hs = [hb[x] for x in rel]
        if not hs:
            skipped += 1
            continue

        def start_of(h):
            return _dt(P(h)["할인 시작일"]["start"])

        active = [h for h in hs if start_of(h) <= now <= _dt(P(h)["할인 종료일"]["start"])]
        active_ids = {h["id"] for h in active}
        latest = sorted(hs, key=lambda h: start_of(h))[-1]

        # 노션 수식과 같은 규칙:
        #   정가 표시 = 가장 늦게 시작한 이력의 정상 가격
        #   할인가 표시 = 진행 중 이력들의 할인가(중복 제거), 없으면 가장 늦은 이력의 할인가
        orig = P(latest).get("정상 가격(원)")
        if active:
            vals = [P(h).get("할인 가격(원)") for h in active]
        else:
            vals = [P(latest).get("할인 가격(원)")]
        disc = []
        for v in vals:
            if v not in disc:
                disc.append(v)

        if active:
            end_h = min(active, key=lambda h: _dt(P(h)["할인 종료일"]["start"]))
        else:
            end_h = latest
        start_h = max(hs, key=start_of)

        brand = _clean_text(p.get("브랜드 표시")) or _clean_text(p.get("브랜드"))
        brand_raw = _clean_text(p.get("브랜드"))
        units = {_unit_of(brand)}
        if brand != brand_raw:
            units.add(_unit_of(brand_raw))
        unit = "원" if units == {"원"} else "코인"

        hlist = [hist_obj(h, active_ids) for h in hs]
        hlist.sort(key=lambda o: (-o["s"], -o["e"], SITE_ORDER.get(o["site"], 9), o["range"]))

        o = {
            "id": len(products) + 1,
            "name": _clean_text(p.get("작품명")),
            "brand": brand,
            "cat": _clean_text(p.get("카테고리")),
            "unit": unit,
            "orig": orig,
            "disc": disc,
            "low": bool(_clean_text(p.get("최저가 표시"))),
            "active": bool(p.get("진행 중")),
            "hc": (p.get("할인 기록 수") or {}).get("number")
                  if isinstance(p.get("할인 기록 수"), dict) else p.get("할인 기록 수"),
            "min": p.get("역대 최저가") if not isinstance(p.get("역대 최저가"), dict)
                   else (p.get("역대 최저가") or {}).get("number"),
            "s": _ms(_dt(P(start_h)["할인 시작일"]["start"])),
            "e": _ms(_dt(P(end_h)["할인 종료일"]["start"])),
            "range": _fmt_range(P(start_h)["할인 시작일"]["start"], P(end_h)["할인 종료일"]["start"]),
            "h": hlist,
        }
        url = p.get("제품 페이지 URL")
        if url:
            o["url"] = url
        alias = _clean_text(p.get("검색어"))
        if alias:
            o["alias"] = alias
        products.append(o)
    return products, skipped


def js_text(payload):
    return (
        "/* 할인 아카이브 — 작품·할인 공개 필드 스냅샷 (개인정보·계정 정보 없음) */\n"
        "window.DISCOUNT_ARCHIVE = "
        + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        + ";\n"
    )


def load_existing(path):
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        return None
    idx = text.find("window.DISCOUNT_ARCHIVE")
    if idx < 0:
        return None
    eq = text.find("=", idx)
    if eq < 0:
        return None
    body = text[eq + 1:].strip()
    if body.endswith(";"):
        body = body[:-1].rstrip()
    try:
        return json.loads(body)
    except Exception:
        return None


def privacy_scan(text):
    """공개되면 안 되는 토큰이 있으면 종류별 건수를 돌려준다(값 자체는 돌려주지 않는다)."""
    counts = {}
    hex_hits = sum(1 for _ in re.finditer(r"[0-9a-f]{32}", text))
    if hex_hits:
        counts["hex32"] = hex_hits
    low = text.lower()
    word_hits = sum(low.count(w) for w in _BLOCKED_WORDS)
    email_hits = sum(1 for _ in _EMAIL.finditer(text))
    if word_hits + email_hits:
        counts["금지어"] = word_hits + email_hits
    private_hits = 0
    for L in _PRIVATE_TOKEN_LENGTHS:
        n = len(text) - L + 1
        for i in range(max(n, 0)):
            if hashlib.sha256(text[i:i + L].encode("utf-8")).hexdigest() in _PRIVATE_TOKEN_SHA256:
                private_hits += 1
    if private_hits:
        counts["개인식별자"] = private_hits
    return counts


def main():
    out_path = sys.argv[1] if len(sys.argv) > 1 else "data.js"
    token = os.environ.get("NOTION_TOKEN", "").strip()
    if not token:
        print("오류: NOTION_TOKEN 환경변수(저장소 Secret)가 비어 있습니다.", flush=True)
        return 1

    raw = {}
    for key in ("products", "history"):
        spec = SOURCES[key]
        rows, mode = query_all(token, spec)
        mode_kr = "데이터소스 API 2025-09-03" if mode == "data_sources" else "데이터베이스 API 2022-06-28"
        print("· %s: %d행 조회 (%s)" % (spec["label"], len(rows), mode_kr), flush=True)
        raw[key] = [flatten_page(r) for r in rows]

    now = datetime.now(KST)
    products, skipped = build_products(raw["products"], raw["history"], now)
    total = len(products)
    histories = sum(len(o["h"]) for o in products)
    active = sum(1 for o in products if o["active"])
    print("총 작품 수: {:,} / 총 이력 수: {:,} / 진행 중: {:,}".format(total, histories, active), flush=True)
    if skipped:
        print("이력이 없어 건너뛴 작품: %d건" % skipped, flush=True)

    # 안전장치: 0건이거나 기존 data.js 대비 절반 아래로 줄면 중단
    if total == 0 or histories == 0:
        print("중단: 노션에서 읽은 작품 또는 이력이 0건입니다. data.js를 바꾸지 않았습니다.", flush=True)
        return 1
    existing = load_existing(out_path)
    if existing and isinstance(existing.get("products"), list) and existing["products"]:
        ex_total = len(existing["products"])
        ex_hist = sum(len(p.get("h") or []) for p in existing["products"])
        if ex_total >= 50 and total < ex_total * 0.5:
            print("중단: 작품 수가 기존 %d건에서 %d건으로 절반 아래로 줄었습니다. data.js를 바꾸지 않았습니다." % (ex_total, total), flush=True)
            return 1
        if ex_hist >= 50 and histories < ex_hist * 0.5:
            print("중단: 이력 수가 기존 %d건에서 %d건으로 절반 아래로 줄었습니다. data.js를 바꾸지 않았습니다." % (ex_hist, histories), flush=True)
            return 1

    payload = {
        "generatedAt": now.strftime("%Y-%m-%d %H:%M"),
        "generatedAtIso": now.isoformat(),
        "products": products,
    }
    js = js_text(payload)

    hits = privacy_scan(js)
    if hits:
        print("개인정보 검사 실패: " + ", ".join("%s %d건" % (k, v) for k, v in hits.items())
              + " — data.js를 쓰지 않고 중단합니다.", flush=True)
        return 1
    print("개인정보 검사 통과", flush=True)

    if existing is not None:
        old_s = json.dumps(existing.get("products"), ensure_ascii=False, separators=(",", ":"))
        new_s = json.dumps(products, ensure_ascii=False, separators=(",", ":"))
        if old_s == new_s:
            print("기존 data.js와 내용이 같아 파일을 그대로 둡니다(커밋할 변경 없음).", flush=True)
            return 0

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    tmp = out_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(js)
    os.replace(tmp, out_path)
    print("data.js 갱신 완료 → %s (%.0f KB)" % (out_path, len(js.encode("utf-8")) / 1024), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
