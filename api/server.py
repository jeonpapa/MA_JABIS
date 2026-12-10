"""
대쉬보드 검색 API 서버 (Flask)
- 대쉬보드에서 약제명 검색 시 해외 약가 실시간 조회
- 국내 약가 DB 검색도 제공
- 국내 약가 변동 이력 및 변동 사유 제공
- 로컬 전용 (127.0.0.1)
"""

import asyncio
import json
import logging
import re
import sqlite3
import sys
import time
from pathlib import Path

from flask import Flask, jsonify, request, send_file, send_from_directory
from flask_cors import CORS

# 프로젝트 루트를 sys.path에 추가
BASE_DIR = Path(__file__).parent.parent
sys.path.insert(0, str(BASE_DIR))

from agents.db import DrugPriceDB
from agents.db.users import UsersDB
from agents.foreign_price_agent import ForeignPriceAgent, AVAILABLE_COUNTRIES
from agents.market_intelligence import MarketIntelligenceAgent, MI_RULES_TEXT
from agents.review_agent import ReviewAgent
from agents.drug_enrichment_agent import DrugEnrichmentAgent
from api.auth import build_auth_blueprint, require_auth
from agents.ingest.market_share import ingest as ingest_market_share
from agents import media_intelligence as _media_intel
from agents import editable_factors as _editable_factors

app = Flask(__name__)
CORS(
    app,
    resources={r"/api/*": {"origins": ["http://localhost:3000", "http://127.0.0.1:3000"]}},
    supports_credentials=False,
)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

db = DrugPriceDB(BASE_DIR / "data" / "db" / "drug_prices.db")
foreign_agent = ForeignPriceAgent(BASE_DIR)
users_db = UsersDB(BASE_DIR / "data" / "db" / "users.db")
app.register_blueprint(build_auth_blueprint(users_db))
# Durable Aside queue: accepting a request never launches a browser in Flask.
from api.price_request_routes import build_price_request_blueprint
app.register_blueprint(build_price_request_blueprint(db.db_path, foreign_agent))
try:  # 급여 기준 화면 (심평원 항암 공고·일반약제 고시·KCD) — agents/rules/hira_criteria_rules.md
    from api.hira_criteria_routes import build_hira_criteria_blueprint
    app.register_blueprint(build_hira_criteria_blueprint())
except Exception as _hc_e:  # pragma: no cover
    logging.getLogger(__name__).warning("급여 기준 엔드포인트 비활성 (%s)", _hc_e)
try:  # Stakeholder & Verbatim (sv_*) — 모듈 미탑재 시 해당 엔드포인트만 비활성 (service_requests 선례)
    from api.stakeholder_routes import build_stakeholder_blueprint
    app.register_blueprint(build_stakeholder_blueprint())
except Exception as _sv_e:  # pragma: no cover
    logging.getLogger(__name__).warning("stakeholder 엔드포인트 비활성 (%s)", _sv_e)

# 플랫폼 스모크(scripts/smoke.py, 매일 07:50)가 모든 요청에 붙이는 헤더. 스모크의 목적은 읽기 판정(상태·JSON)이지 데이터 생성이
# 아니다 — GET 라우트의 부수효과(검색 로그 INSERT·캐시 미스 동기 크롤)만 이 요청에서 건너뛴다(P1.5 fix C).
# (칸반 만료 purge 는 더 이상 GET 의 부수효과가 아니다 — scheduler.daily_mailing_health_job 으로 이동.)
# 누구나 붙일 수 있지만 건너뛰는 것이 분석용 로그·정리 작업뿐이라 권한 문제가 아니다. 값은 scripts/smoke.py 와 같아야 한다.
SMOKE_HEADER = "X-MA-Smoke"


def _is_smoke_request() -> bool:
    return request.headers.get(SMOKE_HEADER) == "1"


def _check_calibration_age() -> None:
    """서버 시작 시 마지막 캘리브레이션 경과일 확인. 90일 초과면 경고."""
    try:
        from datetime import datetime
        from agents.media_calibrator import load_latest_calibration
        cal = load_latest_calibration()
        if cal is None:
            logger.warning(
                "[MediaCalibrator] 초기 보정 미실행. "
                "POST /api/admin/calibrate-media 또는 "
                "bash scripts/run_calibration.sh 를 실행하세요."
            )
            return
        cal_dt   = datetime.fromisoformat(cal["calibrated_at"])
        days_ago = (datetime.now() - cal_dt).days
        if days_ago >= 90:
            logger.warning(
                "[MediaCalibrator] 마지막 보정 %d일 전 (%s) — 분기 재보정 권장",
                days_ago, cal["calibrated_at"][:10]
            )
        else:
            logger.info("[MediaCalibrator] 최근 보정 %s (%d일 전)", cal["calibrated_at"][:10], days_ago)
    except Exception as e:
        logger.debug("[MediaCalibrator] 상태 확인 실패: %s", e)


_check_calibration_age()


# ──────────────────────────────────────────────────────────────────────────────
# 국내 약가 검색
# ──────────────────────────────────────────────────────────────────────────────

@app.get("/api/domestic/search")
def domestic_search():
    """
    국내 약가 검색
    GET /api/domestic/search?q=키트루다&limit=20
    """
    query = request.args.get("q", "").strip()
    limit = min(int(request.args.get("limit", 50)), 200)
    if not query:
        return jsonify({"error": "검색어(q)를 입력하세요."}), 400

    results = db.search_drug(query, limit=limit)
    return jsonify({"query": query, "count": len(results), "results": results})


@app.get("/api/domestic/history/<insurance_code>")
def domestic_history(insurance_code: str):
    """
    보험코드별 국내 약가 이력
    GET /api/domestic/history/652902770
    """
    results = db.get_price_history(insurance_code)
    return jsonify({"insurance_code": insurance_code, "count": len(results), "results": results})


@app.get("/api/domestic/stats")
def domestic_stats():
    return jsonify(db.get_stats())


# ──────────────────────────────────────────────────────────────────────────────
# 국내 약가 변동 이력
# ──────────────────────────────────────────────────────────────────────────────

_NAME_RE = re.compile(r"^([^(（]+)")          # 브랜드명
_ING_RE  = re.compile(r"\(([^)]+)\)")         # 첫 번째 괄호 = 주성분
_DOSE_RE = re.compile(r"_\(([^)]+)\)\s*$")   # 말미 _(...) = 제형


def _normalize_brand(name: str) -> str:
    """
    제품명을 정규화하여 병합 키로 사용.
    예:
      '자누비아정100mg'                                              → '자누비아정100mg'
      '자누비아정100밀리그램(인산시타글립틴일수화물)'                 → '자누비아정100mg'
      '자누비아정100밀리그램(시타글립틴인산염수화물)_(0.1289g/1정)'    → '자누비아정100mg'
      '리피토정10밀리그람(아토르바스타틴칼슘)'                         → '리피토정10mg'

    규칙:
      1) 뒤쪽 _(...) 제형/함량 suffix 제거
      2) 남은 괄호(...) 성분명 변형 제거
      3) 용량 단위 통일: 밀리그램/밀리그람 → mg, 마이크로그램 → mcg,
         밀리리터 → ml, 그램(단독) → g
      4) 공백·후행 underscore 제거
    """
    if not name:
        return ""
    s = re.sub(r"_\([^)]*\)\s*$", "", name)      # 제형 suffix
    s = re.sub(r"\([^)]*\)", "", s)              # 성분 괄호
    s = s.rstrip("_").strip()
    s = s.replace("밀리그램", "mg").replace("밀리그람", "mg")
    s = s.replace("마이크로그램", "mcg").replace("마이크로그람", "mcg")
    s = s.replace("밀리리터", "ml").replace("밀리리타", "ml")
    # '그램'은 '밀리그램/마이크로그램' 치환 후에만 단독 g 처리
    s = re.sub(r"(\d+)\s*그램", r"\1g", s)
    # 공백 전체 제거 (HIRA는 공백 변형 많음)
    s = re.sub(r"\s+", "", s)
    return s.strip()


def _strength_suffix_key(rp: dict) -> str:
    """제품명 suffix 의 '총량/용량'(예: 0.12g/2.4mL) → 'NNNmg' 키. 정제 '0.1289g/1정' 처럼 총량/용량이 아니면 ''
    (표기만 다른 같은 정제가 갈라지지 않도록 — 분리는 주사·액제의 총량 표기에서만)."""
    m = _VIAL_TOTAL_RE.search((rp.get("dosage_form") or "").strip())
    if not m:
        return ""
    mg = float(m.group(1)) * (1000.0 if m.group(2).lower() == "g" else 1.0)
    return f"{mg:g}mg"


def _strength_split_keys(raw_products: list[dict]) -> dict:
    """병합 키 안에 서로 다른 함량 suffix 가 2개 이상인 그룹만 함량별 키('정규화명|suffix')를 돌려준다.
    suffix 없는 코드는 현재가가 가장 가까운 함량 쪽에 붙인다. 반환: insurance_code → group_key."""
    groups: dict[str, list[dict]] = {}
    for rp in raw_products:
        nk = _normalize_brand(rp.get("product_name") or "")
        if nk:
            groups.setdefault(nk, []).append(rp)
    out: dict = {}
    for nk, rows in groups.items():
        variants: dict[str, list[dict]] = {}
        for rp in rows:
            k = _strength_suffix_key(rp)
            if k:
                variants.setdefault(k, []).append(rp)
        if len(variants) < 2:
            continue
        label = {k: (v[0].get("dosage_form") or k) for k, v in variants.items()}
        for k, v in variants.items():
            for rp in v:
                out[rp["insurance_code"]] = f"{nk}|{label[k]}"
        for rp in rows:
            if _strength_suffix_key(rp):
                continue
            price = rp.get("current_price") or 0
            best = min(variants, key=lambda k: abs((variants[k][0].get("current_price") or 0) - price))
            out[rp["insurance_code"]] = f"{nk}|{label[best]}"
    return out


def _is_injection_product(p: dict) -> bool:
    """국내 제품이 주사제인지 — 제품명 '…주', '…주사', '…주(', 프리필드/시린지/펜, 또는 suffix 가 mL 용량."""
    name = p.get("product_name") or ""
    base = re.sub(r"_\([^)]*\)\s*$", "", name)
    base = re.sub(r"\([^)]*\)", "", base).strip()
    if re.search(r"(주|주사|주사액|주사제)$", base) or re.search(r"프리필드|시린지|펜주|주사", base):
        return True
    return bool(re.search(r"\d\s*m[lL]\b|mL", p.get("dosage_form") or ""))


def _parse_product(name: str) -> dict:
    """product_name_kr 에서 브랜드명·주성분·제형을 추출."""
    brand_m = _NAME_RE.search(name)
    brand   = brand_m.group(1).strip() if brand_m else name

    # 괄호 목록 전부 추출 → 첫 번째가 주성분 (단, 숫자만이면 농도표기이므로 건너뜀)
    all_parens = re.findall(r"\(([^)]+)\)", name)
    ingredient = ""
    for p in all_parens:
        if not re.match(r"^[\d%\.]+$", p):   # 순수 숫자/% 아닌 것
            ingredient = p
            break

    dose_m  = _DOSE_RE.search(name)
    dosage_form = dose_m.group(1) if dose_m else ""

    return {"brand": brand, "ingredient": ingredient, "dosage_form": dosage_form}


def _extract_dose_unit(product_name: str) -> str:
    """product_name_kr 에서 제형 단위를 추출.
    예) '키트루다주' → '주', '글리벡정' → '정', '자누비아캡슐' → '캡슐'.
    실패 시 빈 문자열 반환.
    """
    if not product_name:
        return ""
    m = re.search(r"(정|주|캡슐|시럽|액|연고|겔|패취|산|과립|분무제|분말|필름|좌제)", product_name)
    return m.group(1) if m else ""


def _build_price_changes(rows: list) -> list:
    """
    DB rows(apply_date 순 정렬) → 가격이 바뀐 시점만 추출.
    반환: [{"date", "price", "price_change", "delta_pct",
           "base_price_change_rate", "change_type", "is_first"}, ...]
      - price_change            : 직전 대비 절대 변동액 (원). 최초는 0.
      - delta_pct               : 직전 대비 변동률 (%). 최초는 None.
      - base_price_change_rate  : 최초 등재가 대비 누적 변동률 (%). 최초는 0.
      - change_type             : '최초' / '인상' / '인하'
    """
    changes = []
    prev_price = None
    base_price = None
    for row in rows:
        price = row["max_price"]
        if price is None:
            continue
        if prev_price is None:
            base_price = price
            changes.append({
                "date": row["apply_date"],
                "price": price,
                "price_change": 0,
                "delta_pct": None,
                "base_price_change_rate": 0.0,
                "change_type": "최초",
                "is_first": True,
            })
        elif price != prev_price:
            abs_delta = price - prev_price
            delta_pct = round(abs_delta / prev_price * 100, 2)
            base_rate = round((price - base_price) / base_price * 100, 2) if base_price else 0.0
            changes.append({
                "date": row["apply_date"],
                "price": price,
                "price_change": abs_delta,
                "delta_pct": delta_pct,
                "base_price_change_rate": base_rate,
                "change_type": "인상" if abs_delta > 0 else "인하",
                "is_first": False,
            })
        prev_price = price
    return changes


@app.get("/api/domestic/price-changes")
def price_changes():
    """
    약제명·주성분명으로 검색 → 보험코드별 가격 변동 이력 반환.
    GET /api/domestic/price-changes?q=키트루다

    반환 구조:
    {
      "query": "...",
      "products": [
        {
          "insurance_code": "...",
          "product_name": "...",
          "brand_name": "...",
          "ingredient": "...",
          "dosage_form": "...",
          "company": "...",
          "first_date": "...",
          "current_price": 0,
          "price_history": [{"date","price","delta_pct","is_first"}, ...]
        }
      ],
      "dosage_forms": ["0.1g/4mL", ...]   // 복수일 때만 필터 활성화
    }
    """
    query = request.args.get("q", "").strip()
    if not query:
        return jsonify({"error": "검색어(q)를 입력하세요."}), 400

    # 1) 키워드로 최신 레코드 검색 → 보험코드 목록 확보
    matches = db.search_drug(query, limit=200)
    if not matches:
        return jsonify({"query": query, "products": [], "dosage_forms": []})

    # 보험코드 중복 제거 (최신 레코드 기준)
    code_map: dict = {}
    for m in matches:
        code = m["insurance_code"]
        if code not in code_map or m["apply_date"] > code_map[code]["apply_date"]:
            code_map[code] = m

    # 2) 보험코드별 상품 조립
    raw_products = []
    for code, latest in code_map.items():
        history_rows = db.get_price_history(code)
        if not history_rows:
            continue

        parsed = _parse_product(latest["product_name_kr"])
        changes = _build_price_changes(history_rows)
        if not changes:
            continue

        raw_products.append({
            "insurance_code": code,
            "product_name": latest["product_name_kr"],
            "brand_name": parsed["brand"],
            "ingredient": parsed["ingredient"],
            # HIRA 영문 `주성분명` 원문 — generic-key 매칭용 (enrichment 상속 경로)
            "hira_ingredient": latest.get("ingredient") or "",
            "dosage_strength": latest.get("dosage_strength") or "",
            "dosage_form": parsed["dosage_form"],
            "company": latest["company"],
            "first_date": changes[0]["date"],
            "current_price": changes[-1]["price"],
            "price_history": changes,
            "_apply_date": latest.get("apply_date", ""),
        })

    # 3) 동일 제품 병합 — _normalize_brand() 단일 키로 통합
    #    브랜드명+용량만 일치하면 (회사·코드·성분표기·제형 suffix 무시) 같은 제품으로 간주.
    #    예: '자누비아정100mg' / '자누비아정100밀리그램(인산시타글립틴일수화물)' /
    #        '자누비아정100밀리그램(시타글립틴인산염수화물)_(0.1289g/1정)' → 모두 '자누비아정100mg'
    #    2026-11-03 (개선 요청 6): 함량이 제품명 suffix 에만 있는 주사제(임핀지주 0.12g / 0.5g)는 정규화 키가 같아
    #    서로 다른 함량이 한 행으로 합쳐졌다(120mg 이름에 500mg 가격·이력). 같은 키 안에 서로 다른 함량 suffix 가
    #    2개 이상이면 함량별로 나눈다. suffix 가 없는 옛 코드는 가격이 가장 가까운 함량 쪽에 붙인다.
    split_keys = _strength_split_keys(raw_products)
    merge_map: dict = {}
    for rp in raw_products:
        norm_key = _normalize_brand(rp["product_name"])
        if not norm_key:  # 정규화 실패 — 원본 코드로 개별 유지
            merge_map[f"__single__::{rp['insurance_code']}"] = rp
            continue
        group_key = split_keys.get(rp["insurance_code"], norm_key)
        if group_key != norm_key:
            sfx = group_key.split("|", 1)[1]
            rp["brand_name"] = f"{rp.get('brand_name') or norm_key} {sfx}"
        if group_key not in merge_map:
            rp["normalized_name"] = norm_key
            merge_map[group_key] = rp
            continue
        norm_key = group_key
        # 병합
        existing = merge_map[norm_key]
        by_date: dict = {h["date"]: h for h in existing["price_history"]}
        for h in rp["price_history"]:
            prev = by_date.get(h["date"])
            if not prev or (h.get("price") or 0) > (prev.get("price") or 0):
                by_date[h["date"]] = h
        merged_hist = sorted(by_date.values(), key=lambda x: x["date"])
        synth_rows = [{"apply_date": h["date"], "max_price": h["price"]} for h in merged_hist]
        existing["price_history"] = _build_price_changes(synth_rows)
        existing["first_date"]    = existing["price_history"][0]["date"]
        existing["current_price"] = existing["price_history"][-1]["price"]
        # 대표 메타 = 최신 apply_date 레코드
        if rp["_apply_date"] > existing.get("_apply_date", ""):
            existing["insurance_code"] = rp["insurance_code"]
            existing["product_name"]   = rp["product_name"]
            existing["company"]        = rp["company"]
            existing["ingredient"]     = rp["ingredient"] or existing["ingredient"]
            existing["dosage_form"]    = rp["dosage_form"] or existing["dosage_form"]
            existing["_apply_date"]    = rp["_apply_date"]
        # 이력 메타
        existing.setdefault("merged_codes", [])
        if rp["insurance_code"] not in existing["merged_codes"]:
            existing["merged_codes"].append(rp["insurance_code"])
        existing.setdefault("merged_companies", [])
        if rp["company"] and rp["company"] not in existing["merged_companies"]:
            existing["merged_companies"].append(rp["company"])

    products = list(merge_map.values())

    # 4) 대표 코드도 merged_codes에 포함되도록 보정 + status 산출
    from datetime import datetime as _dt
    today = _dt.now()
    for p in products:
        p.setdefault("merged_codes", [])
        if p["insurance_code"] not in p["merged_codes"]:
            p["merged_codes"].insert(0, p["insurance_code"])
        p.setdefault("merged_companies", [])
        if p["company"] and p["company"] not in p["merged_companies"]:
            p["merged_companies"].insert(0, p["company"])
        # 최신 가격 상태 판정: None/0 또는 마지막 apply_date > 12개월 경과 시 delisted 의심
        last = p["price_history"][-1] if p["price_history"] else None
        status = "active"
        status_detail = ""
        if last:
            try:
                last_dt = _dt.strptime(last["date"], "%Y.%m.%d")
                gap_days = (today - last_dt).days
            except Exception:
                gap_days = 0
            if last.get("price") in (None, 0):
                status = "delisted_probable"
                status_detail = "최신 레코드에 약가 정보 없음 — 급여기준 삭제 또는 제품명 변경 가능성"
            elif gap_days > 365:
                status = "stale"
                status_detail = f"마지막 약가 갱신 이후 {gap_days//30}개월 경과 — 급여 삭제 가능성 검토 필요"
        p["status"]        = status
        p["status_detail"] = status_detail
        p.pop("_apply_date", None)

    # 5) drug_enrichment LEFT JOIN — 허가일·용법용량·투약비 계산
    _enrich_products(products)

    # 제형 기준 정렬
    products.sort(key=lambda x: x["dosage_form"])

    dosage_forms = sorted({p["dosage_form"] for p in products if p["dosage_form"]})

    return jsonify({
        "query": query,
        "products": products,
        "dosage_forms": dosage_forms,
    })


_GENERIC_FIRST_WORD_RE = re.compile(r"^([a-zA-Z][a-zA-Z\-]+)")
# salt/ester 접미사가 주인공 generic 뒤에 오는 경우가 많아 첫 영단어만으로 매칭 (sitagliptin phosphate hydrate vs sitagliptin hydrochloride hydrate → 모두 'sitagliptin')

_GENERIC_ALL_WORDS_RE = re.compile(r"(?:^|[\s,;])([a-zA-Z][a-zA-Z\-]{3,})")
# 복합제의 모든 영문 generic 후보 추출 (예: 'metformin hydrochloride 0.5g, sitagliptin' → ['metformin', 'hydrochloride', 'sitagliptin'])
# salt/form 단어 (hydrochloride, sulfate, calcium 등) 는 _SALT_WORDS 로 제외
_SALT_WORDS = {
    "hydrochloride", "hydrate", "dihydrate", "trihydrate", "monohydrate", "anhydrous",
    "phosphate", "sulfate", "sulphate", "citrate", "maleate", "fumarate", "tartrate",
    "succinate", "mesylate", "tosylate", "besylate", "acetate", "propanediol",
    "calcium", "sodium", "potassium", "magnesium", "zinc", "iron", "lithium",
    "as", "at", "of", "and", "or", "the", "to", "for", "with", "in", "on",
}
_STRENGTH_MG_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:밀리그램|mg|㎎)", re.IGNORECASE)


def _extract_generic_key(ingredient: str | None) -> str:
    """HIRA `주성분명` 첫 영단어 generic 키 — 대표용. _extract_generic_candidates 도 함께 사용."""
    if not ingredient:
        return ""
    m = _GENERIC_FIRST_WORD_RE.match(ingredient.strip())
    if not m:
        return ""
    return m.group(1).strip().lower()


def _extract_generic_candidates(ingredient: str | None) -> list[str]:
    """복합제 대응 — ingredient 에서 가능한 모든 generic 후보를 순서대로 반환.

    예: 'metformin hydrochloride 0.5g, sitagliptin phosphate 50mg' → ['metformin', 'sitagliptin']
        'dapagliflozin propanediol hydrate (as dapagliflozin 10mg), sitagliptin ...' → ['dapagliflozin', 'sitagliptin']
    salt/form/hydrate 단어는 제외. donor 탐색 시 첫 매칭 generic 사용.
    """
    if not ingredient:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for m in _GENERIC_ALL_WORDS_RE.finditer(ingredient):
        w = m.group(1).strip().lower()
        if w in _SALT_WORDS or w in seen:
            continue
        seen.add(w)
        out.append(w)
    return out


def _extract_strength_mg(text: str | None) -> float | None:
    """'자누비아정100mg' / '100밀리그램' → 100.0 (mg 단위)."""
    if not text:
        return None
    m = _STRENGTH_MG_RE.search(text)
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


# ────────────────────────────────────────────────────────────────────────────
# 체중·BSA 기반 dosing 표준 환자 기준 (HIRA 약제 평가기준)
#   성인 평균체중 60kg / 체표면적 1.7m² (DuBois 공식 기준 60kg, 165cm)
#   소아 평균체중 40kg
#   DuBois: BSA(cm²) = (W^0.425 × H^0.725) × 0.007184
# ────────────────────────────────────────────────────────────────────────────
_ADULT_WEIGHT_KG = 60.0
_ADULT_BSA_M2 = 1.7
_PEDI_WEIGHT_KG = 40.0

_DOSE_PER_KG_RE = re.compile(
    r"(?:체중\s*1?\s*kg\s*당|/\s*kg|kg\s*당)\s*(\d+(?:\.\d+)?)\s*mg|"
    r"(\d+(?:\.\d+)?)\s*mg\s*/\s*kg",
    re.IGNORECASE,
)
_DOSE_PER_M2_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*mg\s*/\s*m\s*[²2\^]|"
    r"체표면적\s*m[²2\^]?\s*당\s*(\d+(?:\.\d+)?)\s*mg",
    re.IGNORECASE,
)
_INTERVAL_WEEK_RE = re.compile(
    r"매?\s*(\d+)\s*주\s*(?:마다|간격|에)|q\s*(\d+)\s*w",
    re.IGNORECASE,
)
_INTERVAL_DAY_RE = re.compile(
    r"매?\s*(\d+)\s*일\s*(?:마다|간격|에)",
    re.IGNORECASE,
)


# 용법용량(투여방법) 패턴 — 다음 중 하나 이상 매치되면 진짜 용법 텍스트로 판정.
# 적응증·효능 텍스트 ("절제 불가능 비소세포폐암 환자 치료") 와 구분하기 위함.
_DOSING_PATTERN = re.compile(
    r"(?:1\s*일\s*\d|매\s*\d+\s*주|"          # "1일 N회" / "매 N주마다"
    r"\d+\s*주\s*(?:마다|간격|에)|"           # "N주 간격으로"
    r"\d+\s*일\s*(?:마다|간격|에)|"           # "N일 간격으로"
    r"q\s*\d+\s*[whWH]|"                      # "q3w" / "q12h"
    r"\d+\s*mg\s*/\s*kg|kg\s*당\s*\d+|"       # "mg/kg" / "kg당 mg"
    r"\d+\s*mg\s*/\s*m\s*[²2\^]|"             # "mg/m²"
    r"\d+\s*(?:mg|g)\s*(?:을|를)?\s*"          # "200mg 을" "1200mg 을"
    r"\s*(?:매|q|주|회|일|투여|복용|주사|점적))",
    re.IGNORECASE,
)


def _is_dosing_text(text: str | None) -> bool:
    """텍스트가 '실제 투여방법' 인지 '효능·적응증' 인지 휴리스틱 판정.

    True → 용법용량 패턴 (mg/kg, q3w, 매 N주, 1일 N회 등) 1개 이상 매치
    False → 적응증/효능 서술 (예: '백금 기반 CCRT 후 진행되지 않은 ... 환자 치료')
    """
    if not text or len(text) < 10:
        return False
    return bool(_DOSING_PATTERN.search(text))


def _compute_weight_bsa_daily_cost(
    usage_text: str,
    vial_mg: float,
    current_price: float,
) -> dict | None:
    """체중(mg/kg) · BSA(mg/m²) 기반 dosing → 표준 환자(60kg / 1.7m²) 일일투약비용.

    Returns: {"daily_cost": int, "method": "weight"|"bsa", "rationale": str, ...} or None
    """
    if not usage_text or not vial_mg or vial_mg <= 0 or current_price <= 0:
        return None

    # ── Maintenance dose 우선 — chronic dosing 의 daily_cost 가 의미있음 ──
    # 패턴: "초기 4mg/kg, 이후 3주마다 2mg/kg" / "loading 4, maintenance 2"
    # 모든 mg/kg / mg/m² 매치를 list 로 수집 후 maintenance 우선 선택:
    #   1. "이후" / "유지" / "maintenance" 키워드 뒤의 매치 → 우선
    #   2. 여러 매치 중 가장 작은 값 (loading 은 보통 더 큼)
    #   3. 마지막 매치 (전형적으로 maintenance 가 뒤에 서술)
    all_kg = list(_DOSE_PER_KG_RE.finditer(usage_text))
    all_m2 = list(_DOSE_PER_M2_RE.finditer(usage_text))

    def _pick_maintenance(matches: list[re.Match]) -> tuple[float, str] | None:
        """매치 리스트에서 maintenance dose 추정. Returns (mg, rationale_hint)."""
        if not matches:
            return None
        keys = ("이후", "유지", "maintenance", "지속", "장기")
        for m in matches:
            # "이후" 등 키워드와 같은 문장/근접 위치 확인 (앞 50자 내)
            window_start = max(0, m.start() - 50)
            window = usage_text[window_start:m.start()]
            if any(k in window for k in keys):
                val = next(float(g) for g in m.groups() if g)
                return val, f"maintenance dose ('이후/유지' 키워드 매치)"
        # fallback: 가장 작은 값 (loading > maintenance 일반적)
        candidates = []
        for m in matches:
            v = next(float(g) for g in m.groups() if g)
            candidates.append(v)
        if candidates:
            picked = min(candidates)
            if len(candidates) > 1:
                return picked, f"maintenance 추정 (loading 후보 {sorted(candidates, reverse=True)[0]:.0f} 제외, 최소값 {picked:.0f} 사용)"
            return picked, "단일 매치"
        return None

    weight_pick = _pick_maintenance(all_kg)
    bsa_pick = _pick_maintenance(all_m2)
    if not weight_pick and not bsa_pick:
        return None

    week_m = _INTERVAL_WEEK_RE.search(usage_text)
    day_m = _INTERVAL_DAY_RE.search(usage_text)
    if week_m:
        weeks_grp = next((g for g in week_m.groups() if g), None)
        interval_days = int(weeks_grp) * 7 if weeks_grp else None
    elif day_m:
        interval_days = int(day_m.group(1))
    else:
        return None
    if not interval_days or interval_days <= 0:
        return None

    if weight_pick:
        per_kg_mg, hint = weight_pick
        per_dose_mg = per_kg_mg * _ADULT_WEIGHT_KG
        method = "weight"
        rationale = (
            f"{per_kg_mg}mg/kg × 60kg(성인 평균체중 표준) = {per_dose_mg:.0f}mg/dose, "
            f"q{interval_days // 7}w 간격 → 일평균 {per_dose_mg / interval_days:.2f}mg "
            f"[{hint}]"
        )
    else:
        per_m2_mg, hint = bsa_pick  # type: ignore[misc]
        per_dose_mg = per_m2_mg * _ADULT_BSA_M2
        method = "bsa"
        rationale = (
            f"{per_m2_mg}mg/m² × 1.7m²(DuBois BSA 성인 표준 60kg/165cm) = "
            f"{per_dose_mg:.0f}mg/dose, q{interval_days // 7}w → 일평균 {per_dose_mg / interval_days:.2f}mg "
            f"[{hint}]"
        )

    daily_mg = per_dose_mg / interval_days
    price_per_mg = current_price / vial_mg
    daily_cost = int(round(daily_mg * price_per_mg))
    return {
        "daily_cost": daily_cost,
        "daily_mg": daily_mg,
        "per_dose_mg": per_dose_mg,
        "interval_days": interval_days,
        "vial_mg": vial_mg,
        "method": method,
        "rationale": rationale,
    }


# ── 고정용량 주기 요법 (2026-10-17 사용자 테스트) ───────────────────────────────────────────────
# 키트루다 100mg 바이알이 drug_enrichment(doses_per_cycle=1) 로 '1바이알/21일'(₩100,026/일) 로 계산됐다.
# 허가 용법은 200 mg Q3W = 100 mg 바이알 2개. 1회 용량(mg) ÷ 바이알 총량(mg) 을 올림해 바이알 수를 구한다.
# 바이알 총량은 'N g|mg / V mL' (총량/부피) 표기에서만 읽는다 — '25mg/mL' 농도는 분모로 쓰지 않는다(CLAUDE.md 금지).
_VIAL_TOTAL_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(mg|g|밀리그램|밀리그람)\s*/\s*\d+(?:\.\d+)?\s*m[lLℓ]", re.IGNORECASE)
_FIXED_DOSE_CYCLE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*mg\s*(?:을|를)?\s*매\s*(\d+)\s*주\s*마다")


def _domestic_vial_total_mg(p: dict) -> float | None:
    """주사제 바이알 1개 총량 mg — '키트루다주(...)_(0.1g/4mL)' → 100. 총량/부피 표기가 없으면 None."""
    for text in (p.get("dosage_form"), p.get("product_name"), p.get("hira_ingredient")):
        m = _VIAL_TOTAL_RE.search(text or "")
        if m:
            val = float(m.group(1))
            return val * 1000.0 if m.group(2).lower() == "g" else val
    return None


def _fixed_dose_cycle_cost(p: dict, current_price: float, usage_text: str | None) -> dict | None:
    """고정용량 주기 요법 일일비용 = 상한금액 × 바이알 수 ÷ 주기일.
    용법 출처: ① foreign_drug_dosing(수동 관리 성분별 대표 용법, cycle_days ≥ 7) → ② 용법용량 원문의
    첫 'N mg을 매 K주마다'. 바이알 총량을 모르면 None (추정 금지)."""
    import math
    if not current_price or current_price <= 0:
        return None
    vial_mg = _domestic_vial_total_mg(p)
    if not vial_mg or vial_mg <= 0:
        return None
    dose_mg = cycle_days = None
    source = ""
    keys = _extract_generic_candidates(p.get("hira_ingredient"))
    if keys:
        try:
            with db._connect() as conn:
                for k in keys:
                    r = conn.execute(
                        "SELECT dose_per_cycle_mg, cycle_days FROM foreign_drug_dosing WHERE ingredient_key = ?",
                        (k,),
                    ).fetchone()
                    if r and r[0] and r[1] and int(r[1]) >= 7:
                        dose_mg, cycle_days, source = float(r[0]), int(r[1]), "foreign_drug_dosing"
                        break
        except Exception as ex:
            logger.debug("foreign_drug_dosing 조회 실패: %s", ex)
    if dose_mg is None and usage_text:
        m = _FIXED_DOSE_CYCLE_RE.search(usage_text)
        if m and int(m.group(2)) > 0:
            dose_mg, cycle_days, source = float(m.group(1)), int(m.group(2)) * 7, "usage_text"
    if not dose_mg or not cycle_days:
        return None
    vials = max(1, math.ceil(dose_mg / vial_mg - 1e-9))
    fmt = lambda v: f"{v:g}"
    sched = f"Q{cycle_days // 7}W" if cycle_days % 7 == 0 else f"{cycle_days}일마다"
    return {
        "daily_cost": int(round(current_price * vials / cycle_days)),
        "assumption": f"{fmt(dose_mg)} mg {sched} = {fmt(vial_mg)} mg 바이알 {vials}개 / {cycle_days}일",
        "vials_per_cycle": vials,
        "cycle_days": cycle_days,
        "dose_mg": dose_mg,
        "vial_mg": vial_mg,
        "source": source,
    }


def _enrich_products(products: list[dict]) -> None:
    """각 product 에 drug_enrichment + coverage_start 를 붙인다.

    추가 필드:
      - approval_date      (drug_enrichment.approval_date)
      - usage_text         (drug_enrichment.usage_text)
      - coverage_start     (drug_prices.coverage_start 의 earliest non-null, 없으면 first_date)
      - daily_cost         (int | None, 계산식 아래 참고)
      - monthly_cost       (= daily_cost * 30, 있을 때만)
      - yearly_cost        (= daily_cost * 365, 있을 때만)
      - enrichment_confidence (text)

    daily_cost 계산:
      - schedule='continuous' & daily_dose_units: price * daily_dose_units
      - schedule='cycle' & cycle_days & doses_per_cycle:
          cost_per_cycle = price * doses_per_cycle  → daily = cost_per_cycle / cycle_days
      - 기타: None
    """
    if not products:
        return
    norm_keys = {p.get("normalized_name") for p in products if p.get("normalized_name")}
    if not norm_keys:
        for p in products:
            p.update({"approval_date": None, "usage_text": None, "coverage_start": None,
                      "daily_cost": None, "monthly_cost": None, "yearly_cost": None,
                      "enrichment_confidence": None})
        return

    enrich_map: dict[str, dict] = {}
    try:
        placeholders = ",".join(["?"] * len(norm_keys))
        with db._connect() as conn:
            rows = conn.execute(
                f"SELECT normalized_name, approval_date, usage_text, daily_dose_units, "
                f"       dose_schedule, cycle_days, doses_per_cycle, confidence, "
                f"       is_rsa, rsa_type, rsa_note "
                f"FROM drug_enrichment WHERE normalized_name IN ({placeholders})",
                tuple(norm_keys),
            ).fetchall()
            for r in rows:
                enrich_map[r[0]] = {
                    "approval_date":   r[1],
                    "usage_text":      r[2],
                    "daily_dose_units": r[3],
                    "schedule":        r[4],
                    "cycle_days":      r[5],
                    "doses_per_cycle": r[6],
                    "confidence":      r[7],
                    "is_rsa":          r[8],
                    "rsa_type":        r[9],
                    "rsa_note":        r[10],
                }
            # coverage_start: 보험코드별 earliest non-null
            all_codes = []
            for p in products:
                all_codes.extend(p.get("merged_codes") or [p["insurance_code"]])
            if all_codes:
                cov_placeholders = ",".join(["?"] * len(all_codes))
                cov_rows = conn.execute(
                    f"SELECT insurance_code, MIN(coverage_start) FROM drug_prices "
                    f"WHERE insurance_code IN ({cov_placeholders}) "
                    f"AND coverage_start IS NOT NULL AND coverage_start != '' "
                    f"GROUP BY insurance_code",
                    tuple(all_codes),
                ).fetchall()
                coverage_by_code = {r[0]: r[1] for r in cov_rows}
            else:
                coverage_by_code = {}
    except Exception as e:
        logger.warning("enrichment join 실패: %s", e)
        enrich_map = {}
        coverage_by_code = {}

    # ── 동일 generic 상속 맵 — 복합제 대응을 위해 multi-candidate 등록 ─────────────
    #    enriched 제품의 모든 generic 후보를 donor 맵에 기록 (sitagliptin 외 metformin 등도).
    generic_donor: dict[str, tuple[str, dict]] = {}  # generic → (donor_norm, donor_enrich)
    for p in products:
        norm = p.get("normalized_name")
        if not norm:
            continue
        donor = enrich_map.get(norm)
        if not donor:
            continue
        for gk in _extract_generic_candidates(p.get("hira_ingredient")):
            generic_donor.setdefault(gk, (norm, donor))

    # 전역 donor 보강 — drug_enrichment 에 존재하지만 이번 검색결과 products 에 없는 generic 도 커버.
    # 예: '시타글립틴' 으로 검색 시 자누비아 100mg 는 보통 포함되지만, '메트포르민' 검색 시 combo 에서만
    #     sitagliptin 매칭이 필요할 수 있음. 이 경우를 위해 drug_enrichment 전체를 로드하진 않고
    #     이번 products 범위 내 donor 만 사용 (안전한 기본값).

    for p in products:
        norm = p.get("normalized_name")
        e = enrich_map.get(norm) if norm else None
        donor_norm: str | None = None
        if not e:
            for gk in _extract_generic_candidates(p.get("hira_ingredient")):
                if gk in generic_donor:
                    donor_norm, e = generic_donor[gk]
                    break
        current_price = p.get("current_price") or 0

        # ── 1차 권위 소스: 식약처 의약품 제품 허가정보 API ────────────────────
        # 결과 있으면 approval_date / usage_text 를 MFDS 실측으로 override.
        # drug_enrichment(Perplexity) 는 보조 소스로 dose_schedule/daily_dose_units 등 산출에만 활용.
        mfds_permit = None
        # ok | stale | miss | error — 'miss'(API 가 답했고 품목 없음) 와 'error'(API 실패) 는 다른 뜻. UI 가 '허가 없음' 으로
        # 오해하지 않도록 product 에 mfds_permit_status 로 올린다. 실패는 캐시에 기록되지 않는다(kr_mfds_permit 규칙).
        mfds_permit_status = "error"
        try:
            from agents.scrapers.kr_mfds_permit import has_permit_data, lookup_permit, permit_status
            mfds_query = p.get("product_name") or p.get("brand_name") or ""
            mfds_permit = lookup_permit(
                mfds_query,
                ingredient=p.get("ingredient"),
                edi_code=p.get("insurance_code"),
            )
            mfds_permit_status = permit_status(mfds_permit)
            if not has_permit_data(mfds_permit):
                mfds_permit = None
        except Exception as ex:
            logger.debug("MFDS 허가 API 실패 [%s]: %s", p.get("insurance_code"), ex)
            mfds_permit = None
            mfds_permit_status = "error"

        # 기본은 drug_enrichment 결과 → MFDS permit 가 있으면 우선
        approval_date = e["approval_date"] if e else None
        usage_text = e["usage_text"] if e else None
        # 필드별 출처 플래그 (date_source 원칙): mfds_official=식약처 공공데이터 실측, estimate=LLM 보강 추정
        approval_date_source = "estimate" if approval_date else None
        usage_text_source = "estimate" if usage_text else None
        if mfds_permit:
            if mfds_permit.get("permit_date"):
                approval_date = mfds_permit["permit_date"]
                approval_date_source = "mfds_official"
            if mfds_permit.get("usage_text"):
                usage_text = mfds_permit["usage_text"]
                usage_text_source = "mfds_official"

        daily_cost = None
        if e and current_price > 0:
            sched = (e.get("schedule") or "").lower()
            if sched == "continuous" and e.get("daily_dose_units"):
                units = float(e["daily_dose_units"])
                # 동일 generic 상속 시 per-strength 스케일 — 일일 총 mg 보존 (monotherapy 한정)
                # 복합제(제품명에 "/" 포함)는 각 성분 함량이 독립 → 단순 스케일 불가.
                # 복합제 ↔ monotherapy 간 상속은 1 tablet/day 로 가정 (scaled=False 로 표시).
                is_combo = bool(norm and "/" in norm)
                donor_is_combo = bool(donor_norm and "/" in donor_norm)
                scaled = False
                if donor_norm and not is_combo and not donor_is_combo:
                    donor_mg = _extract_strength_mg(donor_norm) or _extract_strength_mg(p.get("dosage_strength"))
                    this_mg = _extract_strength_mg(norm) or _extract_strength_mg(p.get("dosage_strength"))
                    if donor_mg and this_mg and this_mg > 0:
                        units = units * (donor_mg / this_mg)
                        scaled = True
                # 복합제 상속은 unit price 추정 (1정/일). enrichment_source 로 투명화.
                daily_cost = int(round(current_price * units))
                # combo 상속 표시 플래그 (없어도 donor_norm 로 식별 가능하지만 명시적으로)
                if donor_norm and (is_combo or donor_is_combo) and not scaled:
                    p.setdefault("_combo_inherited", True)
            elif sched == "cycle" and e.get("cycle_days") and e.get("doses_per_cycle"):
                # cycle 은 strength 별 바이알 수가 처방 프로토콜에 따라 달라 단순 스케일 부적합
                # → 같은 normalized_name 에 대한 직접 enrichment 있을 때만 산출 (donor 상속 시 skip)
                if not donor_norm:
                    per_cycle = current_price * float(e["doses_per_cycle"])
                    try:
                        daily_cost = int(round(per_cycle / float(e["cycle_days"])))
                    except ZeroDivisionError:
                        daily_cost = None

        # ── usage_text 가 진짜 '투여방법' 인지, 효능·적응증 인지 휴리스틱 판정 ──
        # 임핀지 등 일부 약제는 Perplexity 가 effect_text(효능) 를 usage_text 로 잘못 채움.
        # mg/kg, q3w, 매 N주, 1일 N회 등 dosing 패턴 미포함 시 → 적응증으로 간주.
        usage_is_dosing = _is_dosing_text(usage_text)

        # ── 체중·BSA 기반 dosing 보정 (옵디보·키트루다 등 주사제 mg/kg, mg/m² 패턴) ──
        # 진짜 용법 텍스트일 때만 적용. 적응증 텍스트는 mg/kg 미포함이라 자연 skip 되긴 하지만 명시 분기.
        bsa_calc = None
        if usage_is_dosing and current_price > 0:
            vial_mg = _extract_strength_mg(norm) or _extract_strength_mg(p.get("dosage_strength"))
            if vial_mg:
                bsa_calc = _compute_weight_bsa_daily_cost(usage_text, vial_mg, current_price)
                if bsa_calc:
                    daily_cost = bsa_calc["daily_cost"]
                    p["_bsa_calc"] = bsa_calc  # UI 투명화용

        # ── 고정용량 주기 요법 (키트루다 200 mg Q3W = 100 mg 바이알 2개) — 큐레이션 용법은 체중/BSA 추정보다 우선,
        #    원문 파싱은 체중/BSA 산출이 없을 때만. 가정은 dosing_assumption 으로 UI 에 그대로 표시한다.
        fixed_calc = None
        if current_price > 0:
            fixed_calc = _fixed_dose_cycle_cost(p, current_price, usage_text if usage_is_dosing else None)
            if fixed_calc and (fixed_calc["source"] == "foreign_drug_dosing" or not bsa_calc):
                daily_cost = fixed_calc["daily_cost"]
                bsa_calc = None
                p.pop("_bsa_calc", None)
            else:
                fixed_calc = None
        p["dosing_assumption"] = fixed_calc["assumption"] if fixed_calc else None

        # 전혀 매칭되지 않은 경우 — heuristic fallback. 단 usage_text 가 적응증 텍스트면
        # daily_cost 산출 자체가 신뢰 불가 → unit price 보존하되 `usage_unverified` 마킹.
        _heuristic_used = False
        # 2026-11-03 (개선 요청 6): 주사제는 용법을 확정하지 못하면 약가를 일치료비로 쓰지 않는다(빈 칸 + '용법 미확정').
        dosing_unconfirmed = False
        if daily_cost is None and current_price > 0:
            if _is_injection_product(p):
                dosing_unconfirmed = True
            else:
                daily_cost = current_price
                _heuristic_used = True
        if _heuristic_used and not usage_text:
            usage_text = "용법 미확정 · 1정/일 추정 — 정확한 용법은 조사 필요"

        # 용법 미확정 플래그 — usage_text 가 있는데 dosing 패턴 미포함 (= 적응증 가능성)
        usage_unverified = bool(usage_text) and not usage_is_dosing and not bsa_calc and not fixed_calc

        monthly_cost = daily_cost * 30 if daily_cost is not None else None
        yearly_cost  = daily_cost * 365 if daily_cost is not None else None

        # coverage_start: merged_codes 중 earliest non-null, 없으면 first_date
        cov = None
        for code in (p.get("merged_codes") or [p["insurance_code"]]):
            if code in coverage_by_code:
                cov = coverage_by_code[code] if cov is None or coverage_by_code[code] < cov else cov
        if not cov:
            cov = p.get("first_date")

        p["approval_date"]          = approval_date
        p["approval_date_source"]   = approval_date_source
        p["usage_text"]             = usage_text
        p["usage_text_source"]      = usage_text_source
        p["coverage_start"]         = cov
        p["daily_cost"]             = daily_cost
        p["monthly_cost"]           = monthly_cost
        p["yearly_cost"]            = yearly_cost
        p["enrichment_confidence"]  = e.get("confidence") if e else None
        # RSA(위험분담제) — registry 우선 적용 (skill ground-truth), Perplexity 추정값은 fallback
        from agents.kr_rsa_registry import lookup_rsa
        rsa_reg = lookup_rsa(p.get("brand_name") or p.get("product_name") or "")
        if rsa_reg:
            p["is_rsa"]    = rsa_reg["is_rsa"]
            p["rsa_type"]  = rsa_reg["rsa_type"]
            p["rsa_note"]  = rsa_reg["rsa_note"]
            p["rsa_source"] = rsa_reg["source"]
        else:
            p["is_rsa"]    = e.get("is_rsa") if e else None
            p["rsa_type"]  = e.get("rsa_type") if e else None
            p["rsa_note"]  = (e.get("rsa_note") or "") if e else ""
            p["rsa_source"] = "drug_enrichment (Perplexity)" if e else None
        # 상속 근거 투명화: 공백 값이 아닌 상속 결과임을 UI 가 구분할 수 있도록 표시
        p["enrichment_source"]      = (
            "direct" if (e and not donor_norm) else
            ("inherited_generic:" + donor_norm) if donor_norm else
            "default_heuristic" if _heuristic_used else
            "dosing_unconfirmed" if dosing_unconfirmed else
            None
        )
        p["dosing_unconfirmed"] = dosing_unconfirmed
        # BSA/체중 기반 dosing 산출 결과 expose (UI 가 표준 환자 기준 명시 가능)
        if bsa_calc:
            p["bsa_calc"] = {
                "daily_cost": bsa_calc["daily_cost"],
                "method":     bsa_calc["method"],
                "rationale":  bsa_calc["rationale"],
                "interval_days": bsa_calc["interval_days"],
                "per_dose_mg":   bsa_calc["per_dose_mg"],
            }
        # 용법 미확정 플래그 — UI 가 daily_cost 신뢰도 낮음을 표시
        p["usage_unverified"] = usage_unverified

        # ── MFDS 허가정보 메타 (UI 노출용) ───────────────────────────────────
        if mfds_permit:
            p["mfds_permit"] = {
                "item_seq":       mfds_permit.get("item_seq"),
                "item_eng_name":  mfds_permit.get("item_eng_name"),
                "permit_holder":  mfds_permit.get("entp_name"),
                "permit_date":    mfds_permit.get("permit_date"),
                "cancel_status":  mfds_permit.get("cancel_status"),
                "etc_otc":        mfds_permit.get("etc_otc"),
                "atc_code":       mfds_permit.get("atc_code"),
                "main_ingr":      mfds_permit.get("main_ingr"),
                "main_ingr_eng":  mfds_permit.get("main_ingr_eng"),
                "material_name":  mfds_permit.get("material_name"),
                "chart":          mfds_permit.get("chart"),
                "pack_unit":      mfds_permit.get("pack_unit"),
                "valid_term":     mfds_permit.get("valid_term"),
                "storage_method": mfds_permit.get("storage_method"),
                "rare_drug_yn":   mfds_permit.get("rare_drug_yn"),
                "newdrug_class":  mfds_permit.get("newdrug_class"),
                "reexam_target":  mfds_permit.get("reexam_target"),
                "reexam_date":    mfds_permit.get("reexam_date"),
                "change_date":    mfds_permit.get("change_date"),
                "permit_kind":    mfds_permit.get("permit_kind"),
                "effect_text":    (mfds_permit.get("effect_text") or "")[:2000],
                "caution_text":   (mfds_permit.get("caution_text") or "")[:2000],
                "ud_doc_url":     mfds_permit.get("ud_doc_url"),
                "ee_doc_url":     mfds_permit.get("ee_doc_url"),
                "nb_doc_url":     mfds_permit.get("nb_doc_url"),
                "source":         mfds_permit.get("source"),
            }
            # enrichment_source 갱신: MFDS 가 우선 소스이면 라벨에 명시
            existing_src = p.get("enrichment_source") or ""
            if existing_src in (None, "", "default_heuristic"):
                p["enrichment_source"] = "mfds_permit"
            elif "mfds" not in existing_src:
                p["enrichment_source"] = f"mfds_permit + {existing_src}"
        else:
            p["mfds_permit"] = None
        p["mfds_permit_status"] = mfds_permit_status

        # ── 특허 상태 — 1차: MFDS 공공데이터 API (실측), 2차: loe_pattern 가격 history 추정 ──
        # 권위 소스: 식약처 의약품 특허정보 (data.go.kr MdcinPatentInfoService2)
        try:
            from agents.scrapers.kr_mfds_patent import lookup_patent
            # item_name 은 product_name 우선, 부족하면 brand_name 으로 fallback
            mfds_query_name = p.get("product_name") or p.get("brand_name") or ""
            mfds_result = lookup_patent(mfds_query_name, ingredient=p.get("ingredient"))
            mfds_status = mfds_result.get("status")  # '유효' / '만료' / 'unknown'
        except Exception as ex:
            logger.debug("MFDS 특허 API 실패 [%s]: %s", p.get("insurance_code"), ex)
            mfds_result = None
            mfds_status = None

        if mfds_status in ("유효", "만료"):
            p["patent_status"] = mfds_status
            p["patent_expiry_date"] = mfds_result.get("expiry_date")
            p["patent_loe_date_inferred"] = None
            p["patent_source"] = "mfds_api"
            p["patent_source_note"] = (
                f"MFDS 의약품 특허정보 API 실측 — 물질특허 {mfds_result.get('active_substance_count')}건 활성 / "
                f"{mfds_result.get('expired_substance_count')}건 만료 (판정 근거: {mfds_result.get('judgment_basis')})"
            )
            p["patent_substance_patents"] = mfds_result.get("substance_patents", [])
        else:
            # API 데이터 없음 → loe_pattern fallback
            try:
                from agents.market_intelligence.loe_pattern import detect_loe_stage
                history = db.get_price_history(p["insurance_code"])
                history_dates = sorted({h.get("apply_date") for h in history if h.get("apply_date")})
                patent_status = "유효"
                patent_loe_date = None
                for date in history_dates:
                    det = detect_loe_stage(history, date)
                    if det.matched and det.kr_rule == "KR-RULE-009":
                        patent_status = "만료"
                        patent_loe_date = det.anchor_date
                        break
                p["patent_status"] = patent_status
                p["patent_loe_date_inferred"] = patent_loe_date
                p["patent_expiry_date"] = None
                p["patent_source"] = "price_history"
                p["patent_source_note"] = (
                    "가격 history 추정 (KR-RULE-009 stage). MFDS API 미매칭 — "
                    "정확한 만료일은 nedrug.mfds.go.kr/searchPatent 직접 조회"
                )
                p["patent_substance_patents"] = []
            except Exception as ex:
                logger.debug("patent_status fallback 실패 [%s]: %s", p.get("insurance_code"), ex)
                p["patent_status"] = None
                p["patent_expiry_date"] = None
                p["patent_loe_date_inferred"] = None
                p["patent_source"] = None
                p["patent_substance_patents"] = []


# ──────────────────────────────────────────────────────────────────────────────
# 엑셀/CSV 다운로드 (가격 변동 이력 · 약가 정보)
# ──────────────────────────────────────────────────────────────────────────────

def _export_rows(
    rows: list[dict],
    columns: list[tuple[str, str]],
    filename_base: str,
    fmt: str,
):
    """
    rows: list of dicts
    columns: [(key, header_label), ...]  — 출력 순서·헤더명
    fmt: 'csv' | 'xlsx'
    """
    import io
    from flask import Response
    from datetime import datetime
    from urllib.parse import quote

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_base = re.sub(r"[^\w\-]", "_", filename_base)[:60] or "export"

    if fmt == "xlsx":
        try:
            from openpyxl import Workbook
            from openpyxl.styles import Font, PatternFill, Alignment
        except ImportError:
            return jsonify({"error": "openpyxl 미설치 — pip install openpyxl"}), 500
        wb = Workbook()
        ws = wb.active
        ws.title = "export"
        header_font = Font(bold=True, color="FFFFFF")
        header_fill = PatternFill("solid", fgColor="1A56DB")
        ws.append([label for _, label in columns])
        for cell in ws[1]:
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = Alignment(horizontal="center")
        for r in rows:
            ws.append([r.get(k, "") for k, _ in columns])
        # 컬럼 폭 자동
        for col_idx, (k, _) in enumerate(columns, start=1):
            max_len = max(
                [len(str(r.get(k, ""))) for r in rows] + [len(columns[col_idx-1][1])]
            ) + 2
            ws.column_dimensions[ws.cell(1, col_idx).column_letter].width = min(max_len, 40)
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        fname = f"{safe_base}_{stamp}.xlsx"
        return Response(
            buf.read(),
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(fname)}"},
        )

    # CSV (엑셀 한글 호환 BOM 추가)
    import csv as _csv
    buf = io.StringIO()
    buf.write("\ufeff")
    writer = _csv.writer(buf)
    writer.writerow([label for _, label in columns])
    for r in rows:
        writer.writerow([r.get(k, "") for k, _ in columns])
    fname = f"{safe_base}_{stamp}.csv"
    return Response(
        buf.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(fname)}"},
    )


@app.get("/api/domestic/analogues")
def domestic_analogues():
    """동일 성분(일반명) 비교약제(아날로그) 후보 조회.

    GET /api/domestic/analogues?ingredient=<일반명>&exclude=<기준 보험코드>
    검색결과 배열에 의존하지 않고 drug_latest 에서 동일 ingredient 직접 조회 →
    국내약가 '약제 비교' 아날로그 선택 활성화. 응답은 프론트 DomesticAnalogue 매핑형.
    """
    ingredient = request.args.get("ingredient", "").strip()
    exclude = request.args.get("exclude", "").strip()
    if not ingredient:
        return jsonify({"analogues": []})
    try:
        rows = db.search_by_ingredient(ingredient, exclude_code=exclude, limit=80)
    except Exception as e:
        logger.warning("[analogues] 조회 실패: %s", e)
        return jsonify({"analogues": []})

    out, seen = [], set()
    for r in rows:
        name = r.get("product_name_kr") or ""
        parsed = _parse_product(name)
        norm = _normalize_brand(name)
        key = norm or r.get("insurance_code")
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "insurance_code": r.get("insurance_code"),
            "product_name": name,
            "brand_name": parsed["brand"],
            "ingredient": parsed["ingredient"] or ingredient,
            "company": r.get("company"),
            "current_price": r.get("max_price"),
            "normalized_name": norm,
        })
    return jsonify({"analogues": out})


@app.get("/api/domestic/price-changes/export")
def price_changes_export():
    """
    가격 변동 이력을 엑셀/CSV 로 다운로드.
    GET /api/domestic/price-changes/export?q=키트루다&format=xlsx
    format: 'csv' | 'xlsx' (default 'xlsx')
    """
    query = request.args.get("q", "").strip()
    fmt   = (request.args.get("format", "xlsx") or "xlsx").lower()
    if fmt not in ("csv", "xlsx"):
        return jsonify({"error": "format 은 csv 또는 xlsx 여야 합니다."}), 400
    if not query:
        return jsonify({"error": "검색어(q)를 입력하세요."}), 400

    # /api/domestic/price-changes 와 동일 로직 재사용
    with app.test_request_context(f"/api/domestic/price-changes?q={query}"):
        payload = price_changes().get_json()
    products = payload.get("products", [])
    if not products:
        return jsonify({"error": f"'{query}' 검색 결과 없음"}), 404

    rows = []
    for p in products:
        base = {
            "product_name":   p.get("product_name", ""),
            "brand_name":     p.get("brand_name", ""),
            "ingredient":     p.get("ingredient", ""),
            "dosage_form":    p.get("dosage_form", ""),
            "company":        p.get("company", ""),
            "insurance_code": p.get("insurance_code", ""),
            "status":         p.get("status", ""),
        }
        for h in p.get("price_history", []):
            rows.append({
                **base,
                "date":      h.get("date", ""),
                "price":     h.get("price", ""),
                "delta_pct": ("" if h.get("is_first") else h.get("delta_pct", "")),
                "is_first":  "등재" if h.get("is_first") else "변동",
            })

    columns = [
        ("date",           "변동일"),
        ("is_first",       "구분"),
        ("price",          "상한금액(원)"),
        ("delta_pct",      "변동률(%)"),
        ("product_name",   "제품명"),
        ("brand_name",     "브랜드"),
        ("ingredient",     "주성분"),
        ("dosage_form",    "규격"),
        ("company",        "업체명"),
        ("insurance_code", "보험코드"),
        ("status",         "상태"),
    ]
    return _export_rows(rows, columns, f"price_history_{query}", fmt)


@app.get("/api/domestic/search/export")
def domestic_search_export():
    """
    약가 정보(최신 레코드)를 엑셀/CSV 로 다운로드.
    GET /api/domestic/search/export?q=키트루다&format=xlsx
    """
    query = request.args.get("q", "").strip()
    fmt   = (request.args.get("format", "xlsx") or "xlsx").lower()
    if fmt not in ("csv", "xlsx"):
        return jsonify({"error": "format 은 csv 또는 xlsx 여야 합니다."}), 400
    if not query:
        return jsonify({"error": "검색어(q)를 입력하세요."}), 400

    results = db.search_drug(query, limit=500)
    if not results:
        return jsonify({"error": f"'{query}' 검색 결과 없음"}), 404

    # DB 레코드 키 그대로 사용 (존재하는 키만 노출)
    sample = results[0]
    preferred = [
        ("apply_date",      "적용일"),
        ("product_name_kr", "제품명(한글)"),
        ("ingredient_kr",   "주성분"),
        ("company",         "업체명"),
        ("insurance_code",  "보험코드"),
        ("max_price",       "상한금액(원)"),
        ("dosage_form",     "제형/규격"),
        ("atc_code",        "ATC코드"),
        ("remark",          "비고"),
    ]
    columns = [(k, label) for k, label in preferred if k in sample]
    # 추가 키가 있으면 뒤에 붙임
    for k in sample.keys():
        if k not in {c[0] for c in columns}:
            columns.append((k, k))
    return _export_rows(results, columns, f"drug_info_{query}", fmt)


# ──────────────────────────────────────────────────────────────────────────────
# 가격 변동 사유 조회 (MarketIntelligenceAgent — 의학전문지 + 기전 분석)
# ──────────────────────────────────────────────────────────────────────────────

_mi_agent = MarketIntelligenceAgent(
    cache_dir=BASE_DIR / "data" / "dashboard" / "reason_cache"
)
_review_agent = ReviewAgent()
_enrichment_agent = DrugEnrichmentAgent(db)


# ──────────────────────────────────────────────────────────────────────────────
# 약제 부가정보 (RSA · 허가일 · 용법용량 · 치료비)
# ──────────────────────────────────────────────────────────────────────────────

@app.get("/api/domestic/enrichment")
def domestic_enrichment():
    """
    GET /api/domestic/enrichment
        ?normalized_name=자누비아정100mg
        &code=498900030
        &product_name=자누비아정100밀리그램(인산시타글립틴일수화물)
        &ingredient=시타글립틴인산염수화물
        &current_price=866
        &codes=498900030,498900031      (병합 코드 목록)
        &refresh=0
    """
    normalized_name = request.args.get("normalized_name", "").strip()
    code            = request.args.get("code", "").strip()
    product_name    = request.args.get("product_name", "").strip()
    ingredient      = request.args.get("ingredient", "").strip()
    codes_raw       = request.args.get("codes", "").strip()
    codes           = [c.strip() for c in codes_raw.split(",") if c.strip()]
    force_refresh   = request.args.get("refresh", "0") == "1"
    try:
        current_price = float(request.args.get("current_price", "") or 0) or None
    except ValueError:
        current_price = None

    if not normalized_name:
        return jsonify({"error": "normalized_name 파라미터가 필요합니다."}), 400

    try:
        data = _enrichment_agent.get(
            normalized_name,
            representative_code=code,
            insurance_codes=codes,
            product_name=product_name,
            ingredient=ingredient,
            current_price=current_price,
            force_refresh=force_refresh,
        )
        return jsonify(data)
    except Exception as e:
        logger.error("enrichment 조회 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.post("/api/domestic/enrichment-bulk")
def domestic_enrichment_bulk():
    """POST /api/domestic/enrichment-bulk
    Body: {"items": [{"normalized_name": "...", "product_name": "...", "ingredient": "...",
                      "current_price": 866, "code": "...", "codes": [...]}, ...]}

    선택된 기준약제 + 비교약제들을 한 번에 enrich (캐시 우선).
    허가일·용법·정확한 일일투약비를 비동기로 채우기 위해 사용. 최대 10건.
    """
    from concurrent.futures import ThreadPoolExecutor

    data = request.get_json() or {}
    items = data.get("items") or []
    if not isinstance(items, list):
        return jsonify({"error": "items 는 list 여야 함"}), 400
    items = items[:10]

    def _one(item: dict):
        norm = (item.get("normalized_name") or "").strip()
        if not norm:
            return None, None
        try:
            price = item.get("current_price")
            price_val = float(price) if price is not None else None
            r = _enrichment_agent.get(
                norm,
                representative_code=item.get("code", "") or "",
                insurance_codes=item.get("codes") or [],
                product_name=item.get("product_name", "") or "",
                ingredient=item.get("ingredient", "") or "",
                current_price=price_val,
            )
            return norm, r
        except Exception as e:
            logger.warning("[bulk enrich] %s 실패: %s", norm, e)
            return norm, {"error": str(e)}

    results: dict = {}
    with ThreadPoolExecutor(max_workers=5) as ex:
        for norm, res in ex.map(_one, items):
            if norm is not None:
                results[norm] = res
    return jsonify({"enrichments": results})


@app.get("/api/domestic/change-reason")
def change_reason():
    """
    약가 변동 사유 조회.
    MarketIntelligenceAgent가 PubMed + HIRA/NECA + MA 전문지를 검색하고
    한국 약가 사후관리 4대 기전(적응증 확대/특허 만료/사용량-연동/실거래가 연동)
    프레임으로 GPT-4o가 분석한다. 결과는 JSON 캐시로 저장된다.

    GET /api/domestic/change-reason
        ?drug=키트루다주
        &drug_en=Keytruda
        &date=2022.03.01
        &ingredient=펨브롤리주맙,유전자재조합
        &ingredient_en=pembrolizumab
        &delta_pct=-25.61
        &refresh=0   (1이면 캐시 무시 재분석)
    """
    drug         = request.args.get("drug", "").strip()
    drug_en      = request.args.get("drug_en", "").strip()
    change_date  = request.args.get("date", "").strip()
    ingredient   = request.args.get("ingredient", "").strip()
    ingredient_en = request.args.get("ingredient_en", "").strip()
    insurance_code = request.args.get("insurance_code", "").strip()
    force_refresh = request.args.get("refresh", "0") == "1"

    try:
        delta_pct = float(request.args.get("delta_pct", "0") or "0") or None
    except ValueError:
        delta_pct = None

    if not drug or not change_date:
        return jsonify({"error": "drug, date 파라미터가 필요합니다."}), 400

    # insurance_code 미제공 시 drug 명에서 자동 lookup (LOE 산수 분석에 필요)
    if not insurance_code:
        try:
            matches = db.search_drug(drug, limit=5)
            if matches:
                insurance_code = matches[0].get("insurance_code", "") or ""
        except Exception:
            pass

    # ── 영구 캐시 우선 (자동저장 재사용) ───────────────────────────────────────
    #   사유분석은 MI 분석 + ReviewAgent 모두 LLM(시간·비용↑). 과거에 분석+리뷰까지
    #   끝난 건(review 키 보유)은 LLM 없이 저장값을 즉시 반환한다. refresh=1 시만 재분석.
    if not force_refresh:
        full_cached = _mi_agent.get_cached(drug, change_date)
        if full_cached and full_cached.get("review"):
            # 약평위 교차검증은 결정적·저비용(DB) → 캐시 응답에도 적용(idempotent dedup)해
            # 최신 약평위 통과 데이터를 항상 반영. LLM 은 호출하지 않음.
            full_cached = _mi_agent._apply_committee_evidence(full_cached, drug, change_date)
            full_cached["served_from"] = "cache"
            full_cached["cached"] = True  # 이 응답은 저장값 재사용 → '캐시' 배지 정확화
            return jsonify(full_cached)

    result = _mi_agent.analyze_price_change(
        drug_ko=drug,
        drug_en=drug_en or drug,
        ingredient_ko=ingredient,
        ingredient_en=ingredient_en,
        change_date=change_date,
        delta_pct=delta_pct,
        force_refresh=force_refresh,
        insurance_code=insurance_code,
    )

    # ── ReviewAgent 게이트: 결과가 요청·룰에 부합하는지 최종 검증 (최대 1회 재시도) ──
    req_ctx = {"drug": drug, "date": change_date, "delta_pct": delta_pct,
               "ingredient": ingredient}
    verdict = _review_agent.review_price_change_reason(req_ctx, result, MI_RULES_TEXT)
    if not verdict.get("approved", False):
        logger.info("[Review] 1차 거부 — %s", verdict.get("final_verdict", ""))
        # 재시도: 캐시 무시 + corrective_actions 반영
        retry = _mi_agent.analyze_price_change(
            drug_ko=drug, drug_en=drug_en or drug,
            ingredient_ko=ingredient, ingredient_en=ingredient_en,
            change_date=change_date, delta_pct=delta_pct,
            force_refresh=True,
            insurance_code=insurance_code,
        )
        verdict2 = _review_agent.review_price_change_reason(req_ctx, retry, MI_RULES_TEXT)
        if verdict2.get("approved", False):
            result = retry
            verdict = verdict2
        else:
            # 재시도 후 거부 시 분기:
            #  (a) refs ≥ 3 + Tier A 매체 1건 이상 + mechanism 비-unknown
            #      → 분석 자체는 충분 근거 — confidence 만 medium 으로 강등 (기전·reason 유지)
            #  (b) 그 외 — 기존처럼 unknown/low 강제 + reason 추정형 재포장
            result = retry
            refs = result.get("references") or []
            tier_a = sum(1 for r in refs if (r.get("weight") or 0) >= 2.5)
            mech = (result.get("mechanism") or "unknown").lower()
            sufficient = (
                len(refs) >= 3
                and tier_a >= 1
                and mech not in ("unknown", "")
            )
            if sufficient:
                logger.info(
                    "[Review] 재시도 거부했으나 refs=%d(Tier A=%d) · mech=%s — "
                    "confidence=medium 강등하고 분석 유지",
                    len(refs), tier_a, mech,
                )
                result["confidence"] = "medium"
                result["notes"] = (
                    (result.get("notes", "") + " · ReviewAgent 거부 (근거 충분 → confidence 강등) — "
                     + verdict2.get("final_verdict", "")).strip(" ·")
                )
            else:
                logger.info("[Review] 재시도 거부 + 근거 부족 → unknown 하향")
                result["mechanism"] = "unknown"
                result["mechanism_label"] = "미분류"
                result["confidence"] = "low"
                win = result.get("window", {}) or {}
                win_txt = f"{win.get('from','')}~{win.get('to','')}"
                original_reason = (result.get("reason") or "").strip()
                result["reason"] = (
                    f"추정: 변동 시점 윈도우({win_txt}) 내 공개 보도에서 단일 기전을 확정할 수 없음. "
                    f"패널 리뷰어(OpenAI·Gemini)가 근거 부족 또는 윈도우 정합성 불일치로 거부함. "
                    + (f"1차 분석 요지: {original_reason[:160]}…" if original_reason else "")
                ).strip()
                result["notes"] = (
                    (result.get("notes", "") + " · ReviewAgent 거부 — "
                     + verdict2.get("final_verdict", "")).strip(" ·")
                )
            verdict = verdict2

    result["review"] = verdict

    # RSA 자산 — registry 우선 (skill ground-truth) → drug_enrichment fallback.
    # RSA 면 confidence 자동 강등 + reason 본문에 ⚠ 경고 prepend.
    try:
        from agents.kr_rsa_registry import lookup_rsa
        rsa_info = lookup_rsa(drug)
        if not (rsa_info and rsa_info.get("is_rsa") == 1):
            row = _enrichment_agent.db.get_enrichment(drug)
            if row and row.get("is_rsa"):
                rsa_info = {
                    "is_rsa": row.get("is_rsa"),
                    "rsa_type": row.get("rsa_type"),
                    "rsa_note": row.get("rsa_note") or "",
                    "source": "drug_enrichment (Perplexity)",
                }
        if rsa_info and rsa_info.get("is_rsa") == 1:
            existing_conf = (result.get("confidence") or "").lower()
            if existing_conf == "high":
                result["confidence"] = "medium"
            warning = (
                "⚠ 위험분담제(RSA) 자산 — 표시가 ≠ 실제가. "
                "정부와의 RSA 계약 하 표시가는 부분 조정만 노출되며 환급·총액제한 차액은 비공개. "
                "표시가 변동률만으로 mechanism 을 단정할 수 없음.\n\n"
            )
            existing_reason = (result.get("reason") or "").strip()
            if not existing_reason.startswith("⚠"):
                result["reason"] = warning + existing_reason
            result["is_rsa"] = rsa_info.get("is_rsa")
            result["rsa_type"] = rsa_info.get("rsa_type")
            result["rsa_note"] = rsa_info.get("rsa_note") or ""
            result["rsa_source"] = rsa_info.get("source")
    except Exception as e:
        logger.debug("RSA 강등 처리 실패: %s", e)

    # ── 최종 결과(분석 + ReviewAgent 리뷰 + RSA)를 영구 캐시에 저장 ──────────────
    #   다음 동일 (drug, date) 조회는 위 early-return 으로 LLM 없이 즉시 반환된다.
    result["served_from"] = "fresh"
    try:
        _mi_agent.save_cache(drug, change_date, result)
    except Exception as e:
        logger.debug("change-reason 최종 캐시 저장 실패: %s", e)

    return jsonify(result)


@app.get("/api/domestic/media-leaderboard")
def media_leaderboard():
    """매체 신뢰도 리더보드 조회 (캘리브레이션 날짜 포함)."""
    return jsonify(_mi_agent.get_media_leaderboard())


# ──────────────────────────────────────────────────────────────────────────────
# 매체 신뢰도 캘리브레이션 (분기 1회 권장)
# ──────────────────────────────────────────────────────────────────────────────

@app.post("/api/admin/calibrate-media")
def calibrate_media():
    """
    MediaCalibrator 실행 — 10개 기준 약제로 매체 신뢰도 재측정.
    dry_run=true이면 기사 수집만 하고 저장하지 않음.

    POST /api/admin/calibrate-media
    Body: {"dry_run": false}

    주의: 실행에 5~10분 소요됨 (DuckDuckGo 검색 + GPT-4o 평가).
    """
    import threading

    body    = request.get_json(silent=True) or {}
    dry_run = body.get("dry_run", False)

    def _run():
        from agents.media_calibrator import run_calibration
        try:
            result = run_calibration(dry_run=dry_run)
            logger.info("[Calibrator] 완료: %s", result.get("saved_path", "dry-run"))
            # 완료 후 에이전트 가중치 즉시 갱신
            if not dry_run:
                from agents.market_intelligence import _apply_calibrated_weights
                _apply_calibrated_weights()
        except Exception as e:
            logger.error("[Calibrator] 실패: %s", e, exc_info=True)

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()

    return jsonify({
        "status": "started",
        "message": "캘리브레이션이 백그라운드에서 실행 중입니다. "
                   "완료까지 5~10분 소요됩니다.",
        "dry_run": dry_run,
    })


@app.get("/api/admin/rsa-registry")
def rsa_registry_list():
    """RSA registry 전체 조회 (admin 전용 → 추후 auth gate 추가 가능)."""
    from agents.kr_rsa_registry import list_all
    reg = list_all()
    return jsonify({
        "count": len(reg),
        "entries": [
            {"brand_key": k, **v}
            for k, v in sorted(reg.items())
        ],
    })


@app.post("/api/admin/rsa-registry")
def rsa_registry_upsert():
    """RSA registry 추가/수정.

    Body: {"brand_key":"신약X", "is_rsa":1, "rsa_type":"refund", "rsa_note":"...", "source":"user_added"}
    """
    from agents.kr_rsa_registry import add_or_update_rsa
    data = request.get_json(silent=True) or {}
    try:
        entry = add_or_update_rsa(
            brand_key=(data.get("brand_key") or "").strip(),
            is_rsa=int(data.get("is_rsa", 1)),
            rsa_type=data.get("rsa_type") or None,
            rsa_note=data.get("rsa_note") or "",
            source=data.get("source") or "user_added (admin endpoint)",
        )
        return jsonify({"ok": True, "entry": entry})
    except (ValueError, TypeError) as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.delete("/api/admin/rsa-registry/<path:brand_key>")
def rsa_registry_delete(brand_key: str):
    """RSA registry entry 제거."""
    from agents.kr_rsa_registry import remove_rsa
    removed = remove_rsa(brand_key)
    return jsonify({"ok": removed, "brand_key": brand_key})


@app.get("/api/admin/calibration-status")
def calibration_status():
    """가장 최근 캘리브레이션 결과 요약 조회."""
    from agents.media_calibrator import load_latest_calibration
    cal = load_latest_calibration()
    if not cal:
        return jsonify({"status": "미보정", "message": "캘리브레이션 결과 없음"})
    return jsonify({
        "status": "완료",
        "calibrated_at": cal["calibrated_at"],
        "drug_count":    cal["drug_count"],
        "updated_media": len(cal.get("weight_updates", {})),
        "top_media": sorted(
            [
                {"media": name, "new_weight": info["new_weight"],
                 "old_weight": info["old_weight"]}
                for name, info in cal.get("weight_updates", {}).items()
            ],
            key=lambda x: -x["new_weight"]
        )[:5],
    })


@app.get("/dashboard/")
@app.get("/dashboard")
def serve_dashboard_index():
    """메인 대쉬보드 (통합 탭 뷰)."""
    return send_from_directory(str(BASE_DIR / "data" / "dashboard"), "index.html")


@app.get("/dashboard/<path:filename>")
def serve_dashboard(filename: str):
    """대쉬보드 파일 서빙."""
    return send_from_directory(str(BASE_DIR / "data" / "dashboard"), filename)


# ──────────────────────────────────────────────────────────────────────────────
# React SPA 서빙 (frontend/out — vite build 산출물)
# 프로덕션 단일 origin: SPA 와 /api 가 같은 Flask 에서 서빙 → CORS·프록시 불필요.
# /api/* /dashboard/* 외 모든 GET 은 SPA 로 fallback (react-router 클라이언트 라우팅).
# ──────────────────────────────────────────────────────────────────────────────

_SPA_DIR = BASE_DIR / "frontend" / "out"



@app.get("/")
def serve_spa_index():
    if (_SPA_DIR / "index.html").exists():
        return send_from_directory(str(_SPA_DIR), "index.html")
    return jsonify({"service": "MA AI Dossier API", "spa": "not built — run `npm run build` in frontend/"}), 200


@app.get("/<path:spa_path>")
def serve_spa(spa_path: str):
    # API/구형 대쉬보드는 위 라우트가 우선 처리 — 여기 도달한 /api/* 는 404 가 정답
    if spa_path.startswith(("api/", "dashboard/")):
        return jsonify({"error": "not found"}), 404
    candidate = _SPA_DIR / spa_path
    if candidate.is_file():
        return send_from_directory(str(_SPA_DIR), spa_path)
    # SPA fallback (login, /domestic-pricing 등 클라이언트 라우트 새로고침 대응)
    if (_SPA_DIR / "index.html").exists():
        return send_from_directory(str(_SPA_DIR), "index.html")
    return jsonify({"error": "SPA not built"}), 404


# ──────────────────────────────────────────────────────────────────────────────
# 해외 약가 검색
# ──────────────────────────────────────────────────────────────────────────────

# ── 해외 약가 라이브 스크레이핑 백그라운드 잡 레지스트리 ──────────────────────
# 라이브 스크레이핑(수 분)을 요청 스레드에서 동기 실행하면 프록시/워커 타임아웃으로
# 브라우저에 "Failed to fetch" 가 뜬다. → job 으로 분리해 즉시 202 반환, 프론트가 폴링.
# (단일 Werkzeug 프로세스 전제. gunicorn 다중워커로 가면 공유 저장소 필요.)
import uuid as _uuid
import time as _time
import threading as _threading

_foreign_jobs: dict = {}
_foreign_jobs_lock = _threading.Lock()


def _prune_foreign_jobs():
    cutoff = _time.time() - 3600
    for jid in [j for j, v in _foreign_jobs.items() if v.get("_ts", 0) < cutoff]:
        _foreign_jobs.pop(jid, None)


@app.get("/api/foreign/resolve")
def foreign_resolve():
    """자유 텍스트 → 확정 약제 후보(brand+INN). 타입어헤드용.
    GET /api/foreign/resolve?q=keytru
    → { query, candidates: [{slug, brand, inn, display, matched_as, source}, ...] }
    """
    from agents.drug_identity import resolve_identity
    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify({"query": q, "candidates": []})
    try:
        cands = resolve_identity(q)
    except Exception as e:
        logger.warning("resolve 실패(빈 후보 반환): %s", e)
        cands = []
    return jsonify({"query": q, "candidates": cands})


@app.post("/api/foreign/search")
def foreign_search():
    """
    해외 약가 실시간 검색 (스크레이핑 실행)
    POST /api/foreign/search
    Body: {"query": "Keytruda", "countries": ["JP"], "use_cache": false}

    - use_cache=true: DB에 저장된 이전 결과 반환 (스크레이핑 없음, 동기)
    - use_cache=false: 백그라운드 스크레이핑 잡 시작 → {job_id, status:"running"} (202).
      진행 상태는 GET /api/foreign/search/status/<job_id> 로 폴링. 완료 후 DB 캐시 갱신.
    """
    body = request.get_json(silent=True) or {}
    query = body.get("query", "").strip()
    countries = body.get("countries") or AVAILABLE_COUNTRIES
    use_cache = body.get("use_cache", False)
    identity = body.get("identity") or None

    if not query:
        return jsonify({"error": "검색어(query)를 입력하세요."}), 400

    # 지원하지 않는 국가 필터링
    unsupported = [c for c in countries if c not in AVAILABLE_COUNTRIES]
    supported = [c for c in countries if c in AVAILABLE_COUNTRIES]

    if use_cache:
        # 캐시된 결과만 반환
        cached = foreign_agent.get_cached_results(query)
        return jsonify({
            "query": query,
            "mode": "cache",
            "results": cached,
            "unsupported_countries": unsupported,
        })

    if not supported:
        return jsonify({
            "error": "현재 구현된 국가가 없습니다.",
            "available": AVAILABLE_COUNTRIES,
            "requested": countries,
        }), 422

    # ── 백그라운드 잡으로 라이브 스크레이핑 시작 (동기 대기 금지) ──
    norm = query.strip().lower()
    with _foreign_jobs_lock:
        _prune_foreign_jobs()
        # 같은 query 가 이미 진행 중이면 중복 스크레이핑 대신 그 job 재사용
        for jid, v in _foreign_jobs.items():
            if v.get("status") == "running" and v.get("norm") == norm:
                return jsonify({"job_id": jid, "status": "running", "mode": "live",
                                "query": query, "reused": True}), 202
        job_id = _uuid.uuid4().hex
        _foreign_jobs[job_id] = {
            "status": "running", "query": query, "norm": norm,
            "countries": supported, "identity": identity, "error": None,
            "coverage_notes": {}, "country_results": {}, "_ts": _time.time(),
        }

    def _run(job_id: str, query: str, supported: list, identity=None):
        loop = asyncio.new_event_loop()
        try:
            results = loop.run_until_complete(
                foreign_agent.search_all(query, countries=supported, identity=identity)
            )
            notes = _compute_coverage_notes(query, supported, results)
            country_results = _compute_country_results(query, supported, results)
            with _foreign_jobs_lock:
                job = _foreign_jobs.get(job_id)
                if job is not None:
                    job.update(status="done", coverage_notes=notes,
                               country_results=country_results, _ts=_time.time())
            logger.info("해외 약가 라이브 검색 완료: %s", query)
        except Exception as e:
            logger.error("해외 약가 검색 오류: %s", e, exc_info=True)
            with _foreign_jobs_lock:
                job = _foreign_jobs.get(job_id)
                if job is not None:
                    job.update(status="error", error=str(e), _ts=_time.time())
        finally:
            loop.close()

    _threading.Thread(target=_run, args=(job_id, query, supported, identity), daemon=True).start()
    return jsonify({"job_id": job_id, "status": "running", "mode": "live", "query": query}), 202


@app.get("/api/foreign/search/status/<job_id>")
def foreign_search_status(job_id):
    """라이브 스크레이핑 잡 상태 폴링. status ∈ running|done|error|unknown."""
    with _foreign_jobs_lock:
        job = _foreign_jobs.get(job_id)
        if job is None:
            return jsonify({"job_id": job_id, "status": "unknown",
                            "error": "작업을 찾을 수 없습니다(서버 재시작 또는 만료)."}), 404
        return jsonify({
            "job_id": job_id,
            "status": job["status"],
            "query": job["query"],
            "error": job.get("error"),
            "coverage_notes": job.get("coverage_notes") or {},
            "country_results": job.get("country_results") or {},
        })


def _compute_coverage_notes(query: str, countries: list, results) -> dict:
    """국가별로 결과가 비어있으면 country_coverage 의 정책 메타 반환."""
    from agents.scrapers.country_coverage import lookup_policy
    slug = (query or "").strip().lower()
    notes: dict = {}
    # results 가 list 이면 {country: [...]} 구조가 아닐 수 있어 방어적 처리
    if isinstance(results, dict):
        for cc in countries:
            rows = results.get(cc, []) or []
            has_price = any(
                isinstance(r, dict) and r.get("local_price") is not None for r in rows
            )
            if not has_price:
                policy = lookup_policy(cc, slug)
                if policy:
                    notes[cc] = policy
    return notes


def _compute_country_results(query: str, countries: list, results) -> dict:
    """국가별 명시적 검색 결과 — 프론트가 성공/무결과/실패를 구분하게 한다.

    각 국가: {status: priced|no_result|scraper_error, has_price, count, priced_count, reason?, policy?, error_class?, error_label?, error?}
    - no_result: reason 은 정책 메타(policy=True — 제도상 비공개/미등재) 또는 generic(policy=False).
    - scraper_error: search_all 의 .errors(P1.6) — 정책 문구를 쓰지 않는다. 로그인이 깨진 것은 제도상 공백이 아니다.
    """
    from agents.foreign_price_agent import SCRAPE_ERROR_LABEL_KR, SCRAPE_WARNING_LABEL_KR
    from agents.scrapers.country_coverage import describe_empty_result, lookup_policy
    slug = (query or "").strip().lower()
    out: dict = {}
    rows_by_cc = results if isinstance(results, dict) else {}
    errors = getattr(results, "errors", None) or {}
    warnings = getattr(results, "warnings", None) or {}
    for cc in countries:
        rows = rows_by_cc.get(cc, []) or []
        priced = [r for r in rows
                  if isinstance(r, dict) and r.get("local_price") is not None]
        entry: dict = {
            "has_price": bool(priced),
            "count": len(rows),
            "priced_count": len(priced),
        }
        if warnings.get(cc):
            # 결과는 있으나 알아야 할 사실(구 캐시 사용·채널 일부 실패) — status 는 그대로, 라벨은 서버 한 곳에서
            entry["warnings"] = [{
                "warning_class": str(w.get("warning_class") or "other"),
                "warning_label": SCRAPE_WARNING_LABEL_KR.get(str(w.get("warning_class") or ""), str(w.get("warning_class") or "경고")),
                "channel": w.get("channel"),
                "message": str(w.get("message") or "")[:300],
            } for w in warnings[cc] if isinstance(w, dict)]
        if priced:
            entry["status"] = "priced"
        elif cc in errors:
            err = errors[cc] or {}
            cls = str(err.get("error_class") or "other")
            label = SCRAPE_ERROR_LABEL_KR.get(cls, cls)
            entry.update(status="scraper_error", error_class=cls, error_label=label, error=str(err.get("message") or "")[:300],
                         reason=f"수집 실패({label}): {str(err.get('message') or '')[:200]}")
        else:
            entry.update(status="no_result", policy=lookup_policy(cc, slug) is not None,
                         reason=describe_empty_result(cc, slug))
        out[cc] = entry
    return out


@app.get("/api/foreign/cached")
def foreign_cached():
    """
    해외 약가 결과 조회
    GET /api/foreign/cached?q=Keytruda[&use_cache=false]

    use_cache=false: 실시간 스크래이핑 실행 후 최신 데이터 반환
    use_cache=true (기본): DB 캐시된 데이터만 반환
    """
    query = request.args.get("q", "").strip()
    use_cache = request.args.get("use_cache", "true").lower() != "false"

    if not query:
        return jsonify({"error": "검색어(q)를 입력하세요."}), 400

    # use_cache=false 일 때: 실시간 스크래이핑 실행 (동기 경로). SearchResults.errors/warnings 를 버리지 않는다 —
    # 국가별 status/error_label/warnings 를 country_results 로, 원문 분류를 search_errors 로 싣는다(P1.6 Item 6).
    country_results = None
    search_errors = None
    if not use_cache:
        logger.info("[API] 실시간 재검색 시작: %s", query)
        try:
            results = asyncio.run(foreign_agent.search_all(query))
            logger.info("[API] 실시간 검색 완료: %s (%d개 국가)", query, len(results))
        except Exception as e:
            logger.error("[API] 실시간 검색 실패: %s", e, exc_info=True)
            return jsonify({"error": f"실시간 검색 실패: {str(e)}"}), 500
        country_results = _compute_country_results(query, AVAILABLE_COUNTRIES, results)
        search_errors = dict(getattr(results, "errors", None) or {})
        for cc, err in search_errors.items():
            logger.warning("[API] 실시간 검색 국가 실패 %s: %s — %s", cc, err.get("error_class"), err.get("message"))

    # DB에서 최신 데이터 조회 (실시간 검색했으면 방금 저장된 데이터)
    cached = foreign_agent.get_cached_results(query)

    # 검색 이력 기록 — 스모크 요청은 남기지 않는다(매일 search_log 에 'keytruda' 행이 쌓였다)
    if not _is_smoke_request():
        try:
            total = sum(len(v) if isinstance(v, list) else 0 for v in cached.values())
            db.log_search(query, "foreign_price", result_count=total)
        except Exception:
            pass

    coverage_notes = _compute_coverage_notes(query, AVAILABLE_COUNTRIES, cached)
    # 제형(formulation)별 그룹 — 대시보드 제형 탭용. results(국가별)는 호환 위해 보존.
    try:
        formulations = foreign_agent.get_formulation_groups(query, by_country=cached)
    except Exception as e:
        logger.warning("[Formulation] %s 그룹핑 실패: %s", query, e)
        formulations = {}
    payload = {
        "query": query,
        "results": cached,
        "formulations": formulations,
        "refreshed": not use_cache,
        "coverage_notes": coverage_notes,
    }
    if country_results is not None:
        payload["country_results"] = country_results
        payload["search_errors"] = search_errors
    return jsonify(payload)


@app.post("/api/foreign/report/export")
def foreign_report_export():
    """A8 약가 비교 리포트 다운로드 (xlsx | hwpx).

    POST /api/foreign/report/export?query=keytruda&format=xlsx
    body: {applied_price_display, applied_price_actual}  (국내 신청가 — 비율 계산용)
    """
    from urllib.parse import quote
    from flask import Response
    query = request.args.get("query", "").strip()
    fmt = (request.args.get("format", "xlsx") or "xlsx").lower()
    if not query:
        return jsonify({"error": "query 필요"}), 400
    if fmt not in ("xlsx", "hwpx", "flex"):
        return jsonify({"error": "format 은 xlsx · hwpx · flex(약가유연계약 서식)"}), 400
    body = request.get_json(silent=True) or {}
    # 선택(제형 탭) — ?formulation=<formulation_key>&formulation_label=<표시명>. 있으면 그 제형 행만으로 리포트를 만들고
    # 파일명에 제형을 넣는다 (IV 100mg 과 SC 395mg 가 한 리포트에 섞이지 않게).
    form_key = (request.args.get("formulation", "") or "").strip()
    form_label = (request.args.get("formulation_label", "") or "").strip()
    try:
        from agents import foreign_report
        cached = foreign_agent.get_cached_results(query)
        if form_key:
            # get_formulation_groups 와 같은 키 규칙 (formulation_key 미배정 행은 '강도|제형' 대체키)
            def _fk(r: dict) -> str:
                return r.get("formulation_key") or f"{(r.get('dosage_strength') or '기타')}|{r.get('form_type') or 'unknown'}"
            cached = {c: [r for r in (rows or []) if _fk(r) == form_key] for c, rows in cached.items()}
        data, mime, fname = foreign_report.generate(
            query, fmt, cached,
            applied_display=body.get("applied_price_display"),
            applied_actual=body.get("applied_price_actual"),
            product_label=" ".join(x for x in [str(body.get("product_label") or "").strip()[:80], form_label] if x),
        )
        if form_key:
            tag = re.sub(r"[^\w가-힣.\-]+", "", form_label or form_key)[:40]
            if tag:
                fname = fname.replace(f"{query}_A8", f"{query}_{tag}_A8", 1)
    except ValueError as e:
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        logger.error("foreign_report_export 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500
    return Response(
        data, mimetype=mime,
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(fname)}"},
    )


@app.get("/api/foreign/drugs")
def foreign_drug_list():
    """
    지금까지 검색된 해외 약제 목록 (검색 히스토리 사이드바용).
    GET /api/foreign/drugs
    반환: [{"query_name", "last_searched_at", "country_count", "has_price"}]
    """
    return jsonify(db.get_foreign_drug_list())


@app.delete("/api/foreign/drugs/<query_name>")
def foreign_drug_delete(query_name: str):
    """검색 이력 삭제. DELETE /api/foreign/drugs/<query_name>
    A8 가격·HTA·허가 모든 캐시를 함께 지운다. 복구 불가.
    """
    from urllib.parse import unquote
    qn = unquote(query_name).strip()
    if not qn:
        return jsonify({"error": "empty query_name"}), 400
    deleted = db.delete_foreign_drug(qn)
    # HTA / 허가 캐시도 alias 전부 정리 (있을 때만)
    try:
        from agents.db.drug_aliases import aliases as _aliases
        names = _aliases(qn)
        placeholders = ",".join(["?"] * len(names))
        with db._connect() as conn:
            conn.execute(
                f"DELETE FROM hta_approvals_cache WHERE LOWER(drug_query) IN ({placeholders})",
                tuple(names),
            )
    except Exception:
        pass
    return jsonify({"ok": True, "deleted": deleted, "query_name": qn})


@app.get("/api/foreign/available_countries")
def available_countries():
    return jsonify({"available": AVAILABLE_COUNTRIES})


# ──────────────────────────────────────────────────────────────────────────────
# /api/foreign/country-overview — 국가별 카드 그리드용 통합 응답
# (pure-napping-goose plan / Phase 4)
# axis: brand 검색 → 국가 카드 (각 카드: 허가 N건 + 급여 status + 가격)
# ──────────────────────────────────────────────────────────────────────────────

# 허가 agency ↔ 급여 body 매핑 (1국 1 agency 가정. EU 는 EMA 만 있음)
_COUNTRY_AGENCY_MAP = [
    # (country, agency_for_approval, body_for_reimbursement, currency_hint)
    ("US", "FDA",  "CMS",     "USD"),
    ("EU", "EMA",  None,      "EUR"),
    ("UK", "MHRA", "NICE",    "GBP"),
    ("JP", "PMDA", "CHUIKYO", "JPY"),
    ("AU", "TGA",  "PBAC",    "AUD"),
    ("KR", "MFDS", "HIRA",    "KRW"),
]


def _summarize_reimbursement(rows: list[dict]) -> str:
    """국가 카드 헤더 pill 라벨. 우선순위: recommend > restrict > optimised > reject > not_listed > not_applicable > none."""
    if not rows:
        return "none"
    types = {r.get("decision_type") for r in rows if r.get("decision_type")}
    for level in ("recommend", "restrict", "optimised", "reject", "not_listed", "not_applicable"):
        if level in types:
            return level
    return "none"


def _country_card_row(product_slug: str, country: str, agency: str | None,
                       body: str | None, currency: str | None) -> dict:
    """단일 (product, country) 카드 row 생성.

    indication × agency × reimbursement × price 4-way 조회 결과를 카드용 dict 로.
    """
    # 1) 허가 — indications_by_agency
    with db._connect() as conn:
        approvals = []
        if agency:
            approvals = [dict(r) for r in conn.execute("""
                SELECT m.indication_id, m.title, m.disease, m.line_of_therapy,
                       m.biomarker_class, ia.approval_date, ia.label_excerpt,
                       ia.label_url, ia.restriction_note
                  FROM indications_master m
                  JOIN indications_by_agency ia ON m.indication_id = ia.indication_id
                 WHERE m.product = ? AND ia.agency = ?
                 ORDER BY ia.approval_date DESC NULLS LAST
            """, (product_slug, agency)).fetchall()]

    # 2) 급여 — reimbursement_xnational + indication_reimbursement (KR)
    if country == "KR":
        # KR: indication_reimbursement union 으로 처리
        reimb_rows = db.get_xnational_reimbursement_for_product(product_slug)
        reimb_rows = [r for r in reimb_rows if r.get("country") == "KR"]
    else:
        reimb_rows = db.get_xnational_reimbursement_for_product(product_slug)
        reimb_rows = [r for r in reimb_rows if r.get("country") == country]

    # 3) 가격 — foreign_drug_prices (alias_map 기반 조회). KR 은 별도 (drug_prices)
    price_rows: list[dict] = []
    if country != "KR":
        # alias 기반 검색 — get_foreign_prices 가 그대로 작동
        try:
            all_prices = db.get_foreign_prices(product_slug)
            price_rows = [p for p in all_prices if p.get("country") == country]
        except Exception:
            price_rows = []

    # 4) indications array — 허가 row 에 같은 indication_id 의 reimbursement / price 결합
    by_ind: dict[str, dict] = {}
    for a in approvals:
        ind_id = a["indication_id"]
        by_ind[ind_id] = {
            "indication_id": ind_id,
            "title":         a.get("title"),
            "disease":       a.get("disease"),
            "line_of_therapy": a.get("line_of_therapy"),
            "biomarker":     a.get("biomarker_class"),
            "approval_date": a.get("approval_date"),
            "label_excerpt": (a.get("label_excerpt") or "")[:300],
            "label_url":     a.get("label_url"),
            "reimbursement": None,
            "price":         None,
        }
    # reimbursement attach
    for r in reimb_rows:
        ind_id = r.get("indication_id")
        if ind_id and ind_id in by_ind:
            by_ind[ind_id]["reimbursement"] = {
                "decision_type": r.get("decision_type"),
                "decision_id":   r.get("decision_id"),
                "decision_date": r.get("decision_date"),
                "criteria_text": (r.get("criteria_text") or "")[:500],
                "source_url":    r.get("source_url"),
                "body":          r.get("body"),
            }
    # price attach — 가격은 indication-specific 이 아닐 수도 (brand-level). 첫 가격을 모든 indication 에 attach
    rep_price = None
    if price_rows:
        # 가장 최신 / form_type 우선순위: oral > injection > unknown
        def _form_priority(p):
            ft = (p.get("form_type") or "").lower()
            return {"oral": 0, "injection": 1}.get(ft, 2)
        pr = sorted(price_rows, key=lambda p: (_form_priority(p), p.get("searched_at") or ""), reverse=False)[0]
        rep_price = {
            "currency":            pr.get("currency"),
            "local_price":         pr.get("local_price"),
            "adjusted_price_krw":  pr.get("adjusted_price_krw"),
            "adjusted_price_krw_normalized": pr.get("adjusted_price_krw_normalized"),
            "dose_norm_note":      pr.get("dose_norm_note"),
            "daily_cost_krw":      pr.get("daily_cost_krw"),
            "form_type":           pr.get("form_type"),
            "dosage_strength":     pr.get("dosage_strength"),
            "package_unit":        pr.get("package_unit"),
            "source_label":        pr.get("source_label"),
            "searched_at":         pr.get("searched_at"),
        }
        for v in by_ind.values():
            v["price"] = rep_price

    # KR 가격은 별도 — drug_prices.search_drug 에서 brand 기준으로 첫 row
    if country == "KR" and not rep_price:
        try:
            with db._connect() as conn:
                rk = conn.execute("""
                    SELECT max_price, dosage_strength, package_unit
                      FROM drug_latest
                     WHERE LOWER(product_name_kr) LIKE ?
                     LIMIT 1
                """, (f"%{product_slug}%",)).fetchone()
            if rk:
                rep_price = {
                    "currency": "KRW",
                    "local_price": rk[0],
                    "adjusted_price_krw": rk[0],
                    "daily_cost_krw": None,
                    "form_type": None,
                    "dosage_strength": rk[1],
                    "package_unit": rk[2],
                    "source_label": "HIRA",
                    "searched_at": None,
                }
                for v in by_ind.values():
                    v["price"] = rep_price
        except Exception:
            pass

    indications_list = sorted(
        by_ind.values(),
        key=lambda v: (v.get("approval_date") or "0000-00-00"),
        reverse=True,
    )

    return {
        "country": country,
        "agency":  agency,
        "body":    body,
        "currency_hint": currency,
        "approval_count": len(approvals),
        "indications":    indications_list,
        "reimbursement_summary": _summarize_reimbursement(reimb_rows),
        "reimbursement_count":   len(reimb_rows),
        "price_summary":         rep_price,
    }


@app.get("/api/foreign/country-overview")
def foreign_country_overview():
    """
    국가별 카드 그리드용 단일 통합 응답.
    GET /api/foreign/country-overview?query=keytruda
    """
    query = request.args.get("query", "").strip()
    if not query:
        return jsonify({"error": "query parameter required"}), 400

    # query → product_slug (alias_map 우선, fallback canonical)
    product_slug = query.lower()
    alias = db.get_product_alias(product_slug)
    if not alias:
        # alias_map 의 brand_aliases 안에 query 가 있을 수 있음 — 전체 스캔
        for entry in db.list_product_aliases():
            keys = [entry["product_slug"].lower()]
            if entry.get("inn"):
                keys.append(entry["inn"].lower())
            keys += [str(x).lower() for x in entry.get("brand_aliases", [])]
            if query.lower() in keys:
                product_slug = entry["product_slug"]
                alias = entry
                break

    inn = (alias or {}).get("inn")

    countries = []
    for country, agency, body, currency in _COUNTRY_AGENCY_MAP:
        countries.append(_country_card_row(product_slug, country, agency, body, currency))

    return jsonify({
        "product": product_slug,
        "inn":     inn,
        "query":   query,
        "countries": countries,
    })


@app.get("/api/search/history")
def search_history():
    """검색 이력 조회. GET /api/search/history?type=hta&limit=20"""
    search_type = request.args.get("type")
    limit = int(request.args.get("limit", 20))
    return jsonify(db.get_search_history(search_type, limit))


@app.get("/api/data/freshness")
def data_freshness():
    """데이터 신선도 조회.
    - ?type=hta&key=belzutifan_FDA : 항목별 수집 시각(data_freshness — hta_agent 장부, 그대로 둔다)
    - ?type=domain                 : 도메인별 최신 판정(domain_freshness, agents/agent_tasks/freshness.py, 매일 07:45)
    - 파라미터 없음                 : data_freshness 전체
    두 테이블은 단위가 다르다(항목별 수집 시각 vs 도메인별 판정) — 합치지 않는다.
    """
    data_type = request.args.get("type", "").strip()
    scope_key = request.args.get("key", "").strip()
    if data_type == "domain":
        # 판정기가 아직 안 돌았으면 테이블이 없다 — GET 이 DDL 을 하지 않고 빈 목록을 돌려준다
        with db._connect() as conn:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='domain_freshness'").fetchone()
            rows = conn.execute(
                "SELECT * FROM domain_freshness ORDER BY stale DESC, domain").fetchall() if exists else []
        return jsonify([dict(r) for r in rows])
    if data_type and scope_key:
        info = db.get_freshness(data_type, scope_key)
        return jsonify(info or {"status": "not_found"})
    # 전체 목록
    with db._connect() as conn:
        rows = conn.execute("SELECT * FROM data_freshness ORDER BY last_fetched DESC").fetchall()
    return jsonify([dict(r) for r in rows])


# ──────────────────────────────────────────────────────────────────────────────
# HIRA 에이전트 (2025.3월 개정 SOP + 외국약가 조정가 검증)
# ──────────────────────────────────────────────────────────────────────────────

from agents.hira_agent import HIRAAgent
_hira_agent = HIRAAgent()


@app.get("/api/hira/pricing-summary")
def hira_pricing_summary():
    """약제결정신청(요양급여 등재) 핵심 조항 요약."""
    try:
        return jsonify(_hira_agent.pricing_application_summary())
    except Exception as e:
        logger.error("HIRA summary 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/hira/checklist")
def hira_checklist():
    return jsonify({"items": _hira_agent.submission_checklist()})


@app.get("/api/hira/article")
def hira_article():
    """GET /api/hira/article?label=제3조의2"""
    label = request.args.get("label", "").strip()
    if not label:
        return jsonify({"error": "label 파라미터 필요 (예: 제3조의2)"}), 400
    art = _hira_agent.get_article(label)
    if not art:
        return jsonify({"error": f"조항 없음: {label}"}), 404
    return jsonify({"label": art.label, "title": art.title, "page": art.page, "body": art.body})


@app.get("/api/hira/audit-adjustment")
def hira_audit_adjustment():
    """_resource/산출식.xlsx 의 수식·비율이 규정과 일치하는지 더블체크."""
    return jsonify(_hira_agent.audit_adjustment_excel())


@app.post("/api/hira/compute-a8")
def hira_compute_a8():
    """
    외국약가 → A8 조정가 산출.
    Body: {
      "prices": {"UK": 132.63, "US": 339.46, ...},   // 최소단위당 현지 통화
      "fx_rates": {"UK": 1821.01, ...},              // optional, 기본값 2025.3월 기준
      "subset": ["UK","US","CA","JP","FR","DE","IT","CH"]  // optional, 최저가 산출 대상
    }
    """
    body = request.get_json(silent=True) or {}
    prices = body.get("prices") or {}
    if not prices:
        return jsonify({"error": "prices 는 필수 — {국가코드: 현지가격} 형식"}), 400
    try:
        result = _hira_agent.compute_a8(
            prices_local=prices,
            fx_rates=body.get("fx_rates"),
            subset=body.get("subset"),
        )
        return jsonify(result)
    except Exception as e:
        logger.error("A8 산출 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


# ──────────────────────────────────────────────────────────────────────────────
# 약제명 리졸버 (제품명 ↔ 성분명)
# ──────────────────────────────────────────────────────────────────────────────

# 국내 DB 에 없는 해외 신약용 최소 매핑 (INN ↔ 대표 상품명).
# 확장 필요 시 data/resource/drug_alias.json 으로 분리 가능.
_KNOWN_ALIASES = {
    "belzutifan":    ["welireg"],
    "pembrolizumab": ["keytruda", "키트루다"],
    "nivolumab":     ["opdivo", "옵디보"],
    "atezolizumab":  ["tecentriq", "티쎈트릭"],
    "durvalumab":    ["imfinzi", "임핀지"],
    "lenvatinib":    ["lenvima", "렌비마"],
    "osimertinib":   ["tagrisso", "타그리소"],
    "sotorasib":     ["lumakras", "lumykras"],
    "enfortumab vedotin": ["padcev", "패드세브"],
}
_ALIAS_TO_INGREDIENT = {}
for ing, products in _KNOWN_ALIASES.items():
    for p in products + [ing]:
        _ALIAS_TO_INGREDIENT[p.lower()] = ing


def _resolve_drug(query: str) -> dict:
    """입력(제품명·성분명·한글·영문)을 성분명 + 제품명 리스트로 해석."""
    q = (query or "").strip()
    if not q:
        return {"query": q, "ingredient": "", "products": [], "source": "empty"}

    # 1) 국내 DB drug_latest 에서 ingredient 검색
    try:
        import sqlite3 as _sqlite3
        like = f"%{q}%"
        with _sqlite3.connect(str(db.db_path)) as c:
            cur = c.execute(
                "SELECT DISTINCT ingredient, product_name_kr, product_name_en "
                "FROM drug_latest "
                "WHERE ingredient LIKE ? OR product_name_kr LIKE ? OR product_name_en LIKE ? "
                "LIMIT 20",
                (like, like, like),
            )
            rows = cur.fetchall()
        if rows:
            ingredients = [r[0] for r in rows if r[0]]
            products = [p for r in rows for p in (r[1], r[2]) if p]
            from collections import Counter
            top_ing = Counter(ingredients).most_common(1)[0][0] if ingredients else ""
            # DB에서 성분명을 못 찾았으면 alias 맵에서 product→ingredient 역매핑 시도
            if not top_ing:
                for prod in products + [q]:
                    ing = _ALIAS_TO_INGREDIENT.get(str(prod).lower().split("(")[0].strip())
                    if ing:
                        top_ing = ing
                        break
            return {
                "query": q,
                "ingredient": top_ing,
                "products": list(dict.fromkeys(products))[:10],
                "source": "domestic_db" + ("+alias" if top_ing and not ingredients else ""),
            }
    except Exception as e:
        logger.warning("resolve domestic lookup 실패: %s", e)

    # 2) 알려진 INN↔상품 매핑
    ing = _ALIAS_TO_INGREDIENT.get(q.lower())
    if ing:
        return {
            "query": q,
            "ingredient": ing,
            "products": _KNOWN_ALIASES.get(ing, []),
            "source": "alias_map",
        }

    # 3) fallback — 입력을 성분명으로 간주
    return {"query": q, "ingredient": q, "products": [], "source": "fallback"}


@app.get("/api/drug/resolve")
def drug_resolve():
    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify({"error": "q 는 필수"}), 400
    return jsonify(_resolve_drug(q))


# ──────────────────────────────────────────────────────────────────────────────
# HTA 허가현황 (PBAC/CADTH/NICE/SMC)
# ──────────────────────────────────────────────────────────────────────────────

from agents.hta_approval_agent import HTAApprovalAgent
_hta_agent = HTAApprovalAgent()


@app.get("/api/hta/approvals")
def hta_approvals():
    """GET /api/hta/approvals?drug=belzutifan[&body=SMC][&refresh=1]"""
    drug = (request.args.get("drug") or "").strip()
    if not drug:
        return jsonify({"error": "drug 는 필수"}), 400
    body = (request.args.get("body") or "").strip().upper() or None
    refresh = request.args.get("refresh") in ("1", "true", "True")
    try:
        results = _hta_agent.get(drug, body=body, force_refresh=refresh)
        return jsonify({
            "drug": drug,
            "available_bodies": _hta_agent.available_bodies(),
            "count": len(results),
            "results": results,
        })
    except Exception as e:
        logger.error("HTA 조회 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/hta/pdf")
def hta_pdf():
    """GET /api/hta/pdf?path=<pdf_local 절대경로>  — 캐시된 평가 PDF 다운로드"""
    from flask import send_file, abort
    p = request.args.get("path") or ""
    if not p:
        abort(400)
    fp = Path(p).resolve()
    cache_root = (Path(__file__).parent.parent / "data" / "hta_cache").resolve()
    if not str(fp).startswith(str(cache_root)) or not fp.exists():
        abort(404)
    return send_file(str(fp), mimetype="application/pdf", as_attachment=False, download_name=fp.name)


@app.get("/api/hta/indication-matrix")
def hta_indication_matrix():
    """GET /api/hta/indication-matrix?drug=belzutifan[&refresh=1]

    FDA 적응증을 축으로 PBAC/CADTH/NICE/SMC 평가를 매칭한 매트릭스 반환.
    캐시 데이터가 있으면 즉시 반환 (refresh=1 시에만 재수집).
    """
    drug = (request.args.get("drug") or "").strip()
    if not drug:
        return jsonify({"error": "drug 는 필수"}), 400
    refresh = request.args.get("refresh") in ("1", "true", "True")
    try:
        matrix = _hta_agent.get_indication_matrix(drug, force_refresh=refresh)
        # 검색 이력 + 신선도 기록 — 스모크 요청은 남기지 않는다
        if not _is_smoke_request():
            try:
                n_ind = len(matrix.get("indications", []))
                db.log_search(drug, "hta", result_count=n_ind)
                if n_ind > 0:
                    for body in ["FDA", "PBAC", "CADTH", "NICE", "SMC"]:
                        db.update_freshness("hta", f"{drug}_{body}")
            except Exception:
                pass
        return jsonify(matrix)
    except Exception as e:
        logger.error("Indication matrix 조회 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


# ──────────────────────────────────────────────────────────────────────────────
# Regulatory Approval Matrix (6-agency)
# ──────────────────────────────────────────────────────────────────────────────

from agents.foreign_approval import ForeignApprovalAgent
_approval_agent = ForeignApprovalAgent()

@app.get("/api/approval/matrix")
def approval_matrix():
    """GET /api/approval/matrix?product=keytruda"""
    product = (request.args.get("product") or "").strip().lower()
    if not product:
        return jsonify({"error": "product 는 필수"}), 400
    try:
        m = _approval_agent.matrix(product)
        return jsonify(m)
    except Exception as e:
        logger.error("Approval matrix 조회 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


_TRANSLATE_CACHE_DIR = BASE_DIR / "data" / "hta_cache" / "translations"
_TRANSLATE_CACHE_DIR.mkdir(parents=True, exist_ok=True)


def _translate_ja_to_ko(text: str) -> str:
    """Gemini 2.5-flash 로 일본어 → 한국어 번역 (파일 캐시)."""
    if not text or not text.strip():
        return text
    import hashlib, json as _json, urllib.request, ssl, os
    cache_key = hashlib.md5(text.encode()).hexdigest()
    cache_file = _TRANSLATE_CACHE_DIR / f"ja_ko_{cache_key}.txt"
    if cache_file.exists():
        return cache_file.read_text("utf-8")

    api_key = os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        return text

    body = {
        "contents": [{"parts": [{"text":
            f"다음 일본어 의약품 허가사항을 한국어로 번역하세요. 의약품/질환 전문용어를 정확히 사용하세요. 번역문만 출력하세요.\n\n{text}"
        }]}],
        "generationConfig": {"temperature": 0, "maxOutputTokens": 1024},
    }
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}"
    try:
        req = urllib.request.Request(url, data=_json.dumps(body).encode("utf-8"),
                                     headers={"Content-Type": "application/json"}, method="POST")
        ctx = ssl.create_default_context()
        with urllib.request.urlopen(req, timeout=30, context=ctx) as resp:
            payload = _json.loads(resp.read().decode("utf-8"))
        translated = (payload.get("candidates", [{}])[0]
                      .get("content", {}).get("parts", [{}])[0]
                      .get("text", "")).strip()
        if translated:
            cache_file.write_text(translated, "utf-8")
            return translated
    except Exception as e:
        logger.warning("번역 실패: %s", e)
    return text


def _is_japanese(text: str) -> bool:
    if not text:
        return False
    for ch in text[:100]:
        if '\u3040' <= ch <= '\u30ff' or '\u4e00' <= ch <= '\u9fff':
            return True
    return False


@app.get("/api/approval/full_text")
def approval_full_text():
    """GET /api/approval/full_text?product=keytruda

    product slug 의 모든 적응증 × agency 조합에 대한 허가 원문 전문 반환.
    대쉬보드 '허가 문구' 패널이 요약 대신 원문을 보여주기 위해 사용.
    """
    product = (request.args.get("product") or "").strip().lower()
    if not product:
        return jsonify({"error": "product 는 필수"}), 400
    try:
        rows: list[dict] = []
        with db._connect() as conn:
            for r in conn.execute(
                "SELECT m.indication_id, m.disease, m.stage, m.line_of_therapy, "
                "       m.biomarker_class, m.title, "
                "       a.agency, a.approval_date, a.date_source, a.label_excerpt, a.label_full_text, "
                "       a.label_url, a.biomarker_label, a.combination_label "
                "FROM indications_master m "
                "JOIN indications_by_agency a ON a.indication_id = m.indication_id "
                "WHERE m.product = ? "
                "ORDER BY (a.approval_date IS NULL), a.approval_date DESC, a.agency, m.disease",
                (product,),
            ):
                d = dict(r)
                if d.get("agency") == "PMDA":
                    ft = d.get("label_full_text") or ""
                    if _is_japanese(ft):
                        d["label_full_text_original"] = ft
                        d["label_full_text"] = _translate_ja_to_ko(ft)
                    ex = d.get("label_excerpt") or ""
                    if _is_japanese(ex):
                        d["label_excerpt_original"] = ex
                        d["label_excerpt"] = _translate_ja_to_ko(ex)
                rows.append(d)
        by_agency: dict[str, list[dict]] = {}
        for row in rows:
            by_agency.setdefault(row["agency"], []).append(row)
        return jsonify({"product": product, "by_agency": by_agency})
    except Exception as e:
        logger.error("Approval full_text 조회 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/approval/detail")
def approval_detail():
    """GET /api/approval/detail?id=keytruda_nsclc_1l_metastatic_chemo"""
    ind_id = (request.args.get("id") or "").strip()
    if not ind_id:
        return jsonify({"error": "id 는 필수"}), 400
    try:
        rec = db.get_indication(ind_id)
        if not rec:
            return jsonify({"error": "not found"}), 404
        product = rec.get("product")
        initial_auth: dict[str, str] = {}
        if product:
            with db._connect() as conn:
                for row in conn.execute(
                    "SELECT a.agency, MIN(a.approval_date) "
                    "FROM indications_by_agency a "
                    "JOIN indications_master m ON m.indication_id = a.indication_id "
                    "WHERE m.product = ? AND a.approval_date IS NOT NULL "
                    "GROUP BY a.agency",
                    (product,),
                ):
                    initial_auth[row[0]] = row[1]
        for a in (rec.get("agencies") or []):
            ag = a.get("agency")
            a["initial_auth_date"] = initial_auth.get(ag)
            if ag == "PMDA":
                excerpt = a.get("label_excerpt") or ""
                if _is_japanese(excerpt):
                    a["label_excerpt_original"] = excerpt
                    a["label_excerpt"] = _translate_ja_to_ko(excerpt)
                full_text = a.get("label_full_text") or ""
                if _is_japanese(full_text):
                    a["label_full_text_original"] = full_text
                    a["label_full_text"] = _translate_ja_to_ko(full_text)
                combo = a.get("combination_label") or ""
                if _is_japanese(combo):
                    a["combination_label_original"] = combo
                    a["combination_label"] = _translate_ja_to_ko(combo)
        return jsonify(rec)
    except Exception as e:
        logger.error("Approval detail 조회 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/approval/products")
def approval_products():
    """등록된 product 목록 + 간단한 통계."""
    try:
        with db._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT product FROM indications_master ORDER BY product"
            ).fetchall()
        products = []
        for r in rows:
            slug = r[0]
            m = _approval_agent.matrix(slug)
            products.append({
                "product": slug,
                "masters": m["totals"]["masters"],
                "agencies": {
                    "FDA": m["totals"]["fda_agency"],
                    "EMA": m["totals"]["ema_agency"],
                    "PMDA": m["totals"]["pmda_agency"],
                    "MFDS": m["totals"]["mfds_agency"],
                    "MHRA": m["totals"]["mhra_agency"],
                    "TGA": m["totals"]["tga_agency"],
                },
                "all_six": m["totals"]["all_six"],
            })
        products.sort(key=lambda p: p["masters"], reverse=True)
        return jsonify({"products": products})
    except Exception as e:
        logger.error("Approval products 조회 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


# ──────────────────────────────────────────────────────────────────────────────
# Negotiation Workbench (Phase 1 MVP)
# ──────────────────────────────────────────────────────────────────────────────

from datetime import datetime
from flask import send_file
from agents.workbench import (
    DEFAULT_ASSUMPTIONS,
    compute_all_scenarios,
    export_workbook,
    list_available_products,
    load_assumptions,
    load_hta_for_product,
    save_assumptions,
    summarize_hta,
)


@app.get("/api/workbench/assumptions")
def workbench_assumptions_get():
    """현재 가정치 (없으면 DEFAULT) 반환. 설정 화면용."""
    return jsonify(load_assumptions())


@app.put("/api/workbench/assumptions")
def workbench_assumptions_put():
    """가정치 전체 저장. Body: assumptions dict 전체."""
    body = request.get_json(silent=True) or {}
    if not body or "countries" not in body:
        return jsonify({"error": "countries 키 필수"}), 400
    save_assumptions(body, user=body.get("_user", "dashboard"))
    return jsonify({"ok": True, "saved": load_assumptions()})


@app.get("/api/workbench/defaults")
def workbench_defaults():
    """HIRA 고시 기본값 (복원용)."""
    return jsonify(DEFAULT_ASSUMPTIONS)


@app.get("/api/workbench/hta")
def workbench_hta():
    """
    제품별 Tier-3 HTA 교차검증 캐시 조회.
    Query: ?product=keytruda&summary=1 (summary=1 이면 요약만 반환)

    Returns:
      - full=True:  {"data": {nice:..., pbac:..., has:..., gba:...}, "summary": {...}}
      - full=False: {"summary": {...}}
    """
    product = request.args.get("product", "").strip()
    only_summary = request.args.get("summary") in ("1", "true")

    if not product:
        # 제품 인자 없으면 사용 가능한 목록 반환
        return jsonify({
            "available_products": list_available_products(),
            "hint": "?product=keytruda",
        })

    data = load_hta_for_product(product)
    if data is None:
        return jsonify({
            "error": f"제품 '{product}' 의 HTA 캐시 없음",
            "available_products": list_available_products(),
        }), 404

    summary = summarize_hta(data)
    if only_summary:
        return jsonify({"product": product, "summary": summary})
    return jsonify({"product": product, "data": data, "summary": summary})


@app.post("/api/workbench/compute")
def workbench_compute():
    """
    시나리오 병렬 계산 + (옵션) dose 정규화.

    Body: {
      "prices":       {"JP": 88300, "IT": 1200, ...},   # 국가별 현지가격
      "rows_meta":    {country: {product_name, strength, pack, form}}  (선택)
      "product_slug": "keytruda"                         (선택, REFERENCE_SKU 폴백용)
      "reference_mg": 100                                (선택, 기준 mg)
      "scenarios":    [...],
      "assumptions":  {...}                              (선택)
    }

    rows_meta 가 있으면 국가별 SKU 의 strength/pack 을 파싱해 equivalent_price
    (reference_mg 기준 환산가) 를 계산 후 A8 비교. 없으면 raw local_price 비교.
    응답의 각 시나리오 rows[country] 에 mg_pack_total/price_per_mg/dose_confidence 추가,
    excluded dict 에 동등비교 불가 국가와 사유 표기.
    """
    body = request.get_json(silent=True) or {}
    prices = body.get("prices") or {}
    if not prices:
        return jsonify({"error": "prices 필수"}), 400
    scenarios = body.get("scenarios") or []
    if not scenarios:
        return jsonify({"error": "scenarios 필수 (최소 1개)"}), 400
    assumptions = body.get("assumptions") or load_assumptions()
    rows_meta    = body.get("rows_meta")
    product_slug = body.get("product_slug")
    reference_mg = body.get("reference_mg")

    try:
        results = compute_all_scenarios(
            prices, scenarios, assumptions,
            rows_meta=rows_meta,
            product_slug=product_slug,
            reference_mg=reference_mg,
        )
        # HTA 캐시 자동 attach (있으면 summary, 없으면 null)
        hta_summary = None
        if product_slug:
            hta_data = load_hta_for_product(product_slug)
            if hta_data:
                hta_summary = summarize_hta(hta_data)
        return jsonify({"scenarios": results, "hta_summary": hta_summary})
    except Exception as e:
        logger.error("workbench compute 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.post("/api/workbench/export")
def workbench_export():
    """
    세션 전체 → xlsx 생성 후 다운로드.
    Body: {
      "project":   {...},
      "prices":    {...},
      "scenarios": [...],   # compute 결과 그대로
      "selected":  "B안",
      "source_raw": [...],
      "matching":  [...],
      "hta":       [...] | null,
      "audit_log": [...],
    }
    """
    body = request.get_json(silent=True) or {}
    if not body.get("scenarios"):
        return jsonify({"error": "scenarios 필수"}), 400

    session = dict(body)
    session.setdefault("assumptions", load_assumptions())

    # 파일명
    proj = session.get("project", {})
    drug = (proj.get("drug_name_en") or proj.get("drug_name_kr") or "product").replace(" ", "_").replace("(", "").replace(")", "")

    # HTA 자동 로드 — 클라이언트가 보내지 않았거나 dict 가 아닌 경우 캐시에서 attach
    if not isinstance(session.get("hta"), dict):
        for key in ("drug_name_en", "drug_name_kr"):
            cached = load_hta_for_product(proj.get(key, ""))
            if cached:
                session["hta"] = cached
                break
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    out_path = BASE_DIR / "data" / "workbench" / "exports" / f"MA_A8_Workbench_{drug}_{stamp}.xlsx"

    try:
        export_workbook(session, out_path)
        return send_file(
            str(out_path),
            as_attachment=True,
            download_name=out_path.name,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    except Exception as e:
        logger.error("workbench export 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


# ──────────────────────────────────────────────────────────────────────────────
# 한국MSD 요약 (Home 카드용)
# ──────────────────────────────────────────────────────────────────────────────

DISEASE_KR = {
    "NSCLC": "비소세포폐암", "MEL": "흑색종", "HNSCC": "두경부암",
    "cHL": "호지킨림프종", "UC": "요로상피암", "GC": "위암/위식도접합부암",
    "ESC": "식도암", "EC": "자궁내막암", "CC": "자궁경부암", "TNBC": "삼중음성유방암",
    "RCC": "신세포암", "HCC": "간세포암", "CRC": "대장암", "MCC": "메르켈세포암",
    "BTC": "담도암", "MPM": "악성흉막중피종", "PMBCL": "원발성종격동B세포림프종",
    "cSCC": "피부편평세포암", "OC": "난소암", "SOLID": "고형암(MSI-H/TMB-H)",
}

LINE_KR = {
    "1L": "1차", "2L": "2차", "3L+": "3차 이상", "3L": "3차",
    "adjuvant": "보조요법", "neoadjuvant": "신보조요법",
    "perioperative": "수술 전후 요법", "maintenance": "유지요법",
}


# 홈 적응증 제목용 — 내부 코드(pdl1_1, her2_neg …)를 사람이 읽는 표기로
_STAGE_KR = {
    "locally advanced": "국소진행성", "locally_advanced": "국소진행성", "unresectable": "절제 불가",
    "resectable": "절제 가능", "recurrent": "재발성", "adjuvant": "수술 후 보조", "neoadjuvant": "수술 전 선행",
    "perioperative": "수술 전후", "unresectable_or_metastatic": "절제 불가·전이성",
    "locally_advanced_or_metastatic": "국소진행성·전이성",
}
_BIOMARKER_KR = {
    "pdl1_1": "PD-L1 ≥1", "pdl1_10": "PD-L1 ≥10", "pdl1_50": "PD-L1 ≥50%", "pdl1_pos": "PD-L1 양성",
    "msi_h": "MSI-H/dMMR", "tmb_h": "TMB-H", "her2_neg": "HER2 음성", "her2_pos": "HER2 양성",
}


@app.get("/api/msd/summary")
def msd_summary():
    """Home 카드용 — MSD 급여 품목 수 (최신 고시일 기준) + Keytruda 적응증 현황."""
    try:
        with db._connect() as conn:
            # 최신 고시일 (apply_date) — drug_prices 기준
            latest_row = conn.execute(
                "SELECT MAX(apply_date) FROM drug_prices"
            ).fetchone()
            latest_apply_date = latest_row[0] if latest_row and latest_row[0] else None

            if latest_apply_date:
                row = conn.execute(
                    "SELECT COUNT(DISTINCT product_name_kr) FROM drug_prices "
                    "WHERE company LIKE ? AND apply_date = ? AND max_price > 0",
                    ("%엠에스디%", latest_apply_date),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(DISTINCT product_name_kr) FROM drug_latest "
                    "WHERE company LIKE ?",
                    ("%엠에스디%",),
                ).fetchone()
            reimbursed_product_count = int(row[0]) if row else 0

            ind_rows = conn.execute(
                """
                SELECT m.indication_id, m.disease, m.line_of_therapy, m.stage,
                       m.biomarker_class,
                       (SELECT approval_date FROM indications_by_agency
                         WHERE indication_id = m.indication_id AND agency='MFDS') AS mfds_date,
                       (SELECT approval_date FROM indications_by_agency
                         WHERE indication_id = m.indication_id AND agency='FDA') AS fda_date,
                       r.is_reimbursed, r.effective_date, r.criteria_text,
                       r.notice_date, r.notice_url,
                       m.pivotal_trial
                FROM indications_master m
                LEFT JOIN indication_reimbursement r
                    ON r.indication_id = m.indication_id
                WHERE m.product = 'keytruda'
                ORDER BY COALESCE(mfds_date, fda_date, '0000') DESC
                """
            ).fetchall()

        total = len(ind_rows)
        mfds_approved = sum(1 for r in ind_rows if r[5])
        # 급여 판정은 3분할: 급여(is_reimbursed=1) / 미급여(체크리스트 행이 0 이라고 말함) / 미확인(체크리스트 행 없음).
        # HIRA 급여 체크리스트는 Keytruda 66개 중 15개만 덮는다 — 행이 없는 51개를 '미급여' 로 세면 과소 표시(감사 지적).
        # r[7]=r.is_reimbursed 는 LEFT JOIN 이라 행이 없으면 NULL — NULL 과 0 을 구분한다.
        reimbursed_count = sum(1 for r in ind_rows if r[7])
        not_reimbursed_count = sum(1 for r in ind_rows if r[7] is not None and not r[7])
        # 미확인 = 국내(MFDS) 허가는 있는데 급여 체크리스트 행이 없는 것 — 관리자 입력이 필요한 진짜 공백.
        # 국내 미허가(외국 전용) 적응증은 급여 대상 자체가 아니므로 '미확인'에 섞지 않고 따로 센다(42 → 실제 공백 수).
        unverified_count = sum(1 for r in ind_rows if r[7] is None and r[5])
        not_mfds_count = sum(1 for r in ind_rows if r[7] is None and not r[5])
        items = []
        for r in ind_rows:
            disease = r[1] or ""
            lot = r[2] or ""
            stage = r[3] or ""
            bio = r[4] or ""
            disease_kr = DISEASE_KR.get(disease, disease)
            lot_kr = LINE_KR.get(lot, lot) if lot else ""
            parts = [disease_kr]
            if lot_kr:
                parts.append(lot_kr)
            if stage and stage not in ("metastatic", "advanced"):
                parts.append(_STAGE_KR.get(stage, stage.replace("_", " ")))
            if bio and bio != "all_comers":
                parts.append(_BIOMARKER_KR.get(bio, bio.replace("_", " ")))
            title = " · ".join(parts)
            items.append({
                "id": r[0],
                "disease": disease,
                "disease_kr": disease_kr,
                "line_of_therapy": lot,
                "stage": stage,
                "biomarker_class": bio,
                "title": title,
                "pivotal_trial": r[12] if len(r) > 12 else None,
                "mfds_approved": bool(r[5]),
                "mfds_date": r[5],
                "fda_date": r[6],
                "is_reimbursed": bool(r[7]) if r[7] is not None else False,
                # 3분할 상태 — 체크리스트 행 없음은 '미급여' 가 아니라 '미확인'
                "reimbursement_checked": r[7] is not None,
                "reimbursement_status": ("reimbursed" if r[7] else
                                         "not_reimbursed" if r[7] is not None else
                                         "unverified" if r[5] else "not_mfds_approved"),
                "reimbursement_effective_date": r[8],
                "reimbursement_criteria": r[9],
                "reimbursement_notice_date": r[10],
                "reimbursement_notice_url": r[11],
            })

        return jsonify({
            "reimbursed_product_count": reimbursed_product_count,
            "latest_apply_date": latest_apply_date,
            "keytruda": {
                "total_indications": total,
                "mfds_approved": mfds_approved,
                "pending_mfds": total - mfds_approved,
                "reimbursed_indications": reimbursed_count,
                "not_reimbursed_indications": not_reimbursed_count,   # 체크리스트가 미급여라고 확인한 것
                "unverified_reimbursement": unverified_count,         # 국내 허가 + 체크리스트 행 없음 (입력 필요)
                "not_mfds_approved": not_mfds_count,                  # 국내 미허가(외국 전용) — 급여 판단 대상 아님
                "checklist_covered": reimbursed_count + not_reimbursed_count,
                "pending_reimbursement": total - reimbursed_count,    # 하위호환: 미급여 + 미확인
                "items": items,
            },
        })
    except Exception as e:
        logger.error("MSD summary 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/home/media-intelligence")
def home_media_intelligence():
    """Home 미디어 인텔리전스 카드 — 1개월 브랜드별 트래픽 + 최신뉴스.
    `refresh=1` 쿼리로 캐시 무시 강제 재수집.
    """
    try:
        days_param = request.args.get("days")
        days = int(days_param) if days_param else None  # None → 달력 기반 1개월
        refresh = request.args.get("refresh", "0") == "1"
        data = _media_intel.get_brand_traffic(days=days, refresh=refresh)
        return jsonify(data)
    except Exception as e:
        logger.error("media-intelligence 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/home/brand-news")
def home_brand_news():
    """브랜드 클릭 시 — 오늘 기준 최신 뉴스."""
    brand = request.args.get("brand", "").strip()
    if not brand:
        return jsonify({"error": "brand 파라미터 필요"}), 400
    try:
        limit = int(request.args.get("limit", "10"))
        items = _media_intel.get_latest_brand_news(brand, limit=limit)
        return jsonify({"brand": brand, "count": len(items), "items": items})
    except Exception as e:
        logger.error("brand-news 실패 (%s): %s", brand, e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/home/government-keyword-summary")
def home_government_summary():
    """정부 기관 키워드 (보건복지부/건보공단/심평원/식약처) 최근 1개월 AI 요약.
    OpenAI + Gemini 독립 호출 → 결과 병합. 일자별 cache.
    """
    try:
        from agents.government_keyword_summary import get_government_summary
        refresh = request.args.get("refresh", "0") == "1"
        # 스모크는 현재 캐시/아카이브만으로 판정 — 아카이브가 비어도 동기 크롤(competitor_news 쓰기)·live 검색을 돌리지 않는다
        data = get_government_summary(refresh=refresh, allow_fetch=not _is_smoke_request())
        return jsonify(data)
    except Exception as e:
        logger.error("government summary 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/home/gov-agency-clouds")
def home_gov_agency_clouds():
    """정부기관별 최근 7일 누적 키워드 클라우드 — 순수 빈도 기반 (LLM 아님).
    gov_policy 아카이브(competitor_news)의 기관별 title+description 토큰 빈도.
    일자 캐시. `refresh=1` 강제 재계산. Home 정부 위젯의 1차 소스
    (기존 /api/home/government-keyword-summary 는 보존).
    """
    try:
        from agents.gov_agency_clouds import get_gov_agency_clouds
        refresh = request.args.get("refresh", "0") == "1"
        return jsonify(get_gov_agency_clouds(refresh=refresh))
    except Exception as e:
        logger.error("gov-agency-clouds 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/home/top-price-changes")
def home_top_price_changes():
    """Home — 최신 고시일 vs 직전 고시일 약가 변동 Top N.
    abs(delta_pct) 기준 정렬. 변동사유는 reason_cache 에 있을 때만 포함.
    """
    try:
        limit = int(request.args.get("limit", "10"))
        with db._connect() as conn:
            dates = [r[0] for r in conn.execute(
                "SELECT DISTINCT apply_date FROM drug_prices "
                "ORDER BY apply_date DESC LIMIT 2"
            ).fetchall()]
            if len(dates) < 2:
                return jsonify({"latest": None, "prev": None, "items": []})
            latest, prev = dates[0], dates[1]

            # 최신 고시일 레코드 중 직전에도 존재하고 가격이 변한 것만
            rows = conn.execute(
                """
                SELECT c.insurance_code, c.product_name_kr, c.ingredient,
                       c.company, c.dosage_form, c.max_price, p.max_price
                FROM drug_prices c
                JOIN drug_prices p
                  ON p.insurance_code = c.insurance_code AND p.apply_date = ?
                WHERE c.apply_date = ? AND c.max_price IS NOT NULL
                  AND p.max_price IS NOT NULL AND p.max_price > 0
                  AND c.max_price != p.max_price
                """,
                (prev, latest),
            ).fetchall()

        # 1) 개별 variant 수집
        variants = []
        for r in rows:
            curr, prev_price = int(r[5]), int(r[6])
            delta = curr - prev_price
            pct = (delta / prev_price) * 100
            parsed = _parse_product(r[1] or "")
            variants.append({
                "insurance_code": r[0],
                "product_name": r[1] or "",
                "brand_name": parsed["brand"],
                "ingredient": r[2] or parsed["ingredient"],
                "company": r[3] or "",
                "dosage_form": r[4] or parsed["dosage_form"],
                "prev_price": prev_price,
                "curr_price": curr,
                "delta": delta,
                "delta_pct": round(pct, 2),
            })

        # 2) 제품명 base (= brand_name) 으로 그룹화 — 동일 브랜드는 함량/포장 variant 합치기
        groups: dict[str, dict] = {}
        for v in variants:
            key = v["brand_name"] or v["product_name"]
            g = groups.get(key)
            if g is None:
                groups[key] = {
                    **v,
                    "variant_count": 1,
                    "variants": [v],
                }
            else:
                g["variant_count"] += 1
                g["variants"].append(v)
                # 대표 variant: 변동률 절댓값 최대
                if abs(v["delta_pct"]) > abs(g["delta_pct"]):
                    for k in ("insurance_code", "product_name", "ingredient", "company",
                             "dosage_form", "prev_price", "curr_price", "delta", "delta_pct"):
                        g[k] = v[k]

        # 3) 비고 ("외 N정") 생성 + 변동률 절댓값 내림차순 정렬
        items = []
        for g in groups.values():
            cnt = g["variant_count"]
            # 제형 단위 (정 / 주 / 캡슐 / 시럽 등) — 대표 variant 의 dosage_form 또는 product_name 에서 유추
            unit = _extract_dose_unit(g["product_name"]) or "건"
            remark = f"외 {cnt - 1}{unit}" if cnt > 1 else ""
            items.append({
                "insurance_code": g["insurance_code"],
                "product_name": g["product_name"],
                "brand_name": g["brand_name"],
                "ingredient": g["ingredient"],
                "company": g["company"],
                "dosage_form": g["dosage_form"],
                "prev_price": g["prev_price"],
                "curr_price": g["curr_price"],
                "delta": g["delta"],
                "delta_pct": g["delta_pct"],
                "variant_count": cnt,
                "remark": remark,
            })
        items.sort(key=lambda x: abs(x["delta_pct"]), reverse=True)
        items = items[:limit]

        return jsonify({
            "latest_apply_date": latest,
            "prev_apply_date": prev,
            "count": len(items),
            "items": items,
        })
    except Exception as e:
        logger.error("home top price changes 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/msd/reimbursed-products")
def msd_reimbursed_products():
    """MSD 급여 등재 품목 상세 목록 — 최신 고시일 기준.
    Home 카드 클릭 시 팝업용.
    """
    try:
        with db._connect() as conn:
            latest_row = conn.execute(
                "SELECT MAX(apply_date) FROM drug_prices"
            ).fetchone()
            latest_apply_date = latest_row[0] if latest_row and latest_row[0] else None
            if not latest_apply_date:
                return jsonify({"latest_apply_date": None, "count": 0, "items": []})

            rows = conn.execute(
                """
                SELECT insurance_code, product_name_kr, ingredient,
                       dosage_form, dosage_strength, max_price, coverage_start
                FROM drug_prices
                WHERE company LIKE ? AND apply_date = ? AND max_price > 0
                ORDER BY product_name_kr, dosage_strength
                """,
                ("%엠에스디%", latest_apply_date),
            ).fetchall()

            # product_name_kr 기준 중복 제거 (함량·포장 병합) + parse 로 성분/제형 추출
            seen: dict = {}
            for r in rows:
                key = r[1] or ""
                if key not in seen:
                    parsed = _parse_product(key)
                    seen[key] = {
                        "insurance_code": r[0],
                        "product_name": r[1],
                        "brand_name": parsed["brand"],
                        "ingredient": r[2] or parsed["ingredient"],
                        "dosage_form": r[3] or parsed["dosage_form"],
                        "dosage_strength": r[4] or "",
                        "max_price": int(r[5]) if r[5] else 0,
                        "coverage_start": r[6] or "",
                    }

            items = sorted(seen.values(), key=lambda x: x["product_name"])
            return jsonify({
                "latest_apply_date": latest_apply_date,
                "count": len(items),
                "items": items,
            })
    except Exception as e:
        logger.error("MSD reimbursed products 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


# ──────────────────────────────────────────────────────────────────────────────
# Market Share (국내 IQVIA NSA-E)
# ──────────────────────────────────────────────────────────────────────────────

def _ms_latest_quarter(conn) -> str | None:
    row = conn.execute(
        "SELECT quarter FROM market_share_quarterly ORDER BY quarter DESC LIMIT 1"
    ).fetchone()
    return row[0] if row else None


def _ms_all_quarters(conn) -> list[str]:
    rows = conn.execute(
        "SELECT DISTINCT quarter FROM market_share_quarterly ORDER BY quarter ASC"
    ).fetchall()
    return [r[0] for r in rows]


def _ms_resolve_quarter(quarters: list[str], requested: str | None) -> str | None:
    """요청 분기가 적재 분기 목록에 있으면 그대로, 아니면 최신 분기 (기준 분기 = 기본 최신)."""
    q = (requested or "").strip()
    if q and q in quarters:
        return q
    return quarters[-1] if quarters else None


def _ms_data_meta(conn, quarters: list[str]) -> dict:
    """데이터 출처·기준시점 메타 (공개 엔드포인트용 — 업로드 이력의 최근 1건 시각만 노출)."""
    last_uploaded_at = None
    try:
        row = conn.execute(
            "SELECT uploaded_at FROM market_share_upload_log ORDER BY id DESC LIMIT 1"
        ).fetchone()
        last_uploaded_at = row[0] if row else None
    except Exception:  # 업로드 로그 테이블 부재 등 — 메타는 응답을 막지 않는다
        last_uploaded_at = None
    return {
        "source": "IQVIA NSA-E",
        "latest_quarter": quarters[-1] if quarters else None,
        "last_uploaded_at": last_uploaded_at,
    }


@app.get("/api/market-share/search")
def market_share_search():
    """제품명/성분명 검색 — brand 단위 (product_name+atc4_code) 그룹, 최신 분기 값 포함."""
    q = (request.args.get("q") or "").strip()
    limit = min(int(request.args.get("limit", 30)), 100)
    quarter_arg = request.args.get("quarter")
    if not q:
        return jsonify({"quarter": None, "items": []})
    try:
        with db._connect() as conn:
            latest = (_ms_resolve_quarter(_ms_all_quarters(conn), quarter_arg)
                      if quarter_arg else _ms_latest_quarter(conn))
            like = f"%{q.lower()}%"
            sql = """
                SELECT p.product_name, p.molecule_desc, p.mfr_name,
                       p.atc4_code, p.atc4_desc,
                       COUNT(DISTINCT p.product_id) AS pack_count,
                       COALESCE(SUM(q.values_lc), 0) AS values_lc,
                       COALESCE(SUM(q.dosage_units), 0) AS dosage_units
                FROM market_share_products p
                LEFT JOIN market_share_quarterly q
                       ON q.product_id = p.product_id AND q.quarter = ?
                WHERE LOWER(p.product_name) LIKE ?
                   OR LOWER(p.molecule_desc) LIKE ?
                GROUP BY p.product_name, p.molecule_desc, p.mfr_name, p.atc4_code, p.atc4_desc
                ORDER BY values_lc DESC
                LIMIT ?
            """
            rows = conn.execute(sql, (latest, like, like, limit)).fetchall()

            items = [
                {
                    "product_name": r[0],
                    "molecule_desc": r[1],
                    "mfr_name": r[2],
                    "atc4_code": r[3],
                    "atc4_desc": r[4],
                    "pack_count": int(r[5] or 0),
                    "values_lc": float(r[6] or 0.0),
                    "dosage_units": float(r[7] or 0.0),
                }
                for r in rows
            ]
        return jsonify({"quarter": latest, "items": items})
    except Exception as e:
        logger.error("market_share_search 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/market-share/atc4/<atc4_code>")
def market_share_atc4(atc4_code: str):
    """ATC4 시장 — 특정 분기의 브랜드별 값/점유율."""
    quarter = request.args.get("quarter")
    try:
        with db._connect() as conn:
            quarters = _ms_all_quarters(conn)
            if not quarters:
                return jsonify({"error": "no data"}), 404
            quarter = _ms_resolve_quarter(quarters, quarter)
            data_meta = _ms_data_meta(conn, quarters)

            meta = conn.execute(
                "SELECT atc4_desc FROM market_share_products WHERE atc4_code=? LIMIT 1",
                (atc4_code,),
            ).fetchone()
            if not meta:
                return jsonify({"error": f"atc4 {atc4_code} 없음"}), 404
            atc4_desc = meta[0]

            rows = conn.execute(
                """
                SELECT p.product_name, p.molecule_desc, p.mfr_name,
                       COUNT(DISTINCT p.product_id) AS pack_count,
                       COALESCE(SUM(q.values_lc), 0) AS values_lc,
                       COALESCE(SUM(q.dosage_units), 0) AS dosage_units
                FROM market_share_products p
                LEFT JOIN market_share_quarterly q
                       ON q.product_id = p.product_id AND q.quarter = ?
                WHERE p.atc4_code = ?
                GROUP BY p.product_name, p.molecule_desc, p.mfr_name
                ORDER BY values_lc DESC
                """,
                (quarter, atc4_code),
            ).fetchall()

            total_values = sum(float(r[4] or 0.0) for r in rows)
            total_units = sum(float(r[5] or 0.0) for r in rows)

            products = []
            for r in rows:
                v = float(r[4] or 0.0)
                u = float(r[5] or 0.0)
                products.append({
                    "product_name": r[0],
                    "molecule_desc": r[1],
                    "mfr_name": r[2],
                    "pack_count": int(r[3] or 0),
                    "values_lc": v,
                    "dosage_units": u,
                    "values_share_pct": (v / total_values * 100.0) if total_values > 0 else 0.0,
                    "units_share_pct": (u / total_units * 100.0) if total_units > 0 else 0.0,
                })

        return jsonify({
            "atc4_code": atc4_code,
            "atc4_desc": atc4_desc,
            "quarter": quarter,
            "quarters": quarters,
            "totals": {"values_lc": total_values, "dosage_units": total_units},
            "products": products,
            "meta": data_meta,
        })
    except Exception as e:
        logger.error("market_share_atc4 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/market-share/export")
def market_share_export():
    """ATC4 시장 — Market Share / Unit Trend / Revenue Trend 3개 시트 xlsx.
    GET /api/market-share/export?atc4=L01G5&quarter=2025Q1&from_quarter=2024Q2&to_quarter=2025Q1&top=8
    quarter = 현황(점유율) 시트 기준 분기, from/to = 추이 시트 기간 (미지정 시 전체).
    """
    atc4_code = (request.args.get("atc4") or "").strip()
    quarter_arg = (request.args.get("quarter") or "").strip()
    from_q = (request.args.get("from_quarter") or "").strip()
    to_q = (request.args.get("to_quarter") or "").strip()
    top_n = min(int(request.args.get("top", 8)), 15)
    if not atc4_code:
        return jsonify({"error": "atc4 필수"}), 400

    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Alignment
    except ImportError:
        return jsonify({"error": "openpyxl 미설치"}), 500

    try:
        with db._connect() as conn:
            quarters = _ms_all_quarters(conn)
            if not quarters:
                return jsonify({"error": "no data"}), 404
            quarter = _ms_resolve_quarter(quarters, quarter_arg)
            trend_quarters = [
                q for q in quarters
                if (not from_q or q >= from_q) and (not to_q or q <= to_q)
            ] or quarters
            data_meta = _ms_data_meta(conn, quarters)

            meta = conn.execute(
                "SELECT atc4_desc FROM market_share_products WHERE atc4_code=? LIMIT 1",
                (atc4_code,),
            ).fetchone()
            atc4_desc = meta[0] if meta else atc4_code

            # Sheet 1: Market Share (선택 분기)
            share_rows = conn.execute(
                """
                SELECT p.product_name, p.molecule_desc, p.mfr_name,
                       COALESCE(SUM(q.values_lc), 0)  AS values_lc,
                       COALESCE(SUM(q.dosage_units), 0) AS units
                FROM market_share_products p
                LEFT JOIN market_share_quarterly q
                       ON q.product_id = p.product_id AND q.quarter = ?
                WHERE p.atc4_code = ?
                GROUP BY p.product_name, p.molecule_desc, p.mfr_name
                ORDER BY values_lc DESC
                """,
                (quarter, atc4_code),
            ).fetchall()
            tot_v = sum(float(r[3] or 0.0) for r in share_rows) or 1.0
            tot_u = sum(float(r[4] or 0.0) for r in share_rows) or 1.0

            # Sheet 2 & 3: Unit / Revenue Trend (top-N)
            top_rows = conn.execute(
                """
                SELECT p.product_name
                FROM market_share_products p
                LEFT JOIN market_share_quarterly q
                       ON q.product_id = p.product_id AND q.quarter = ?
                WHERE p.atc4_code = ?
                GROUP BY p.product_name
                ORDER BY COALESCE(SUM(q.values_lc), 0) DESC
                LIMIT ?
                """,
                (quarter, atc4_code, top_n),
            ).fetchall()
            top_brands = [r[0] for r in top_rows]

            trend_rows = conn.execute(
                """
                SELECT q.quarter, p.product_name,
                       COALESCE(SUM(q.values_lc), 0)   AS v,
                       COALESCE(SUM(q.dosage_units), 0) AS u
                FROM market_share_products p
                JOIN market_share_quarterly q ON q.product_id = p.product_id
                WHERE p.atc4_code = ?
                GROUP BY q.quarter, p.product_name
                """,
                (atc4_code,),
            ).fetchall()

            q_tot = conn.execute(
                """
                SELECT q.quarter,
                       COALESCE(SUM(q.values_lc),0)   AS v,
                       COALESCE(SUM(q.dosage_units),0) AS u
                FROM market_share_products p
                JOIN market_share_quarterly q ON q.product_id = p.product_id
                WHERE p.atc4_code = ?
                GROUP BY q.quarter
                """,
                (atc4_code,),
            ).fetchall()
            qu = {r[0]: float(r[2] or 0.0) for r in q_tot}

            unit_share: dict[str, dict[str, float]] = {b: {} for b in top_brands}
            rev_series: dict[str, dict[str, float]] = {b: {} for b in top_brands}
            for qtr, name, v, u in trend_rows:
                if name not in unit_share:
                    continue
                unit_share[name][qtr] = (float(u or 0.0) / qu[qtr] * 100.0) if qu.get(qtr) else 0.0
                rev_series[name][qtr]  = float(v or 0.0) / 1_000_000.0

        wb = Workbook()
        header_font = Font(bold=True, color="FFFFFF")
        header_fill = PatternFill("solid", fgColor="1A56DB")

        def _style_header(ws):
            for cell in ws[1]:
                cell.font = header_font
                cell.fill = header_fill
                cell.alignment = Alignment(horizontal="center")

        # ── Sheet 1: Market Share
        ws1 = wb.active
        ws1.title = "Market Share"
        ws1.append(["Product", "Molecule", "Manufacturer",
                    "Values LC", "Dosage Units",
                    "Values Share (%)", "Units Share (%)"])
        for pn, mol, mfr, v, u in share_rows:
            v = float(v or 0.0); u = float(u or 0.0)
            ws1.append([pn, mol, mfr,
                        round(v, 2), round(u, 2),
                        round(v / tot_v * 100.0, 2),
                        round(u / tot_u * 100.0, 2)])
        _style_header(ws1)

        # ── Sheet 2: Unit Trend (점유율 %)
        ws2 = wb.create_sheet("Unit Trend")
        ws2.append(["Quarter", *[f"{b} (Units Share %)" for b in top_brands]])
        for qtr in trend_quarters:
            row = [qtr]
            for b in top_brands:
                row.append(round(unit_share[b].get(qtr, 0.0), 2))
            ws2.append(row)
        _style_header(ws2)

        # ── Sheet 3: Revenue Trend (M KRW)
        ws3 = wb.create_sheet("Revenue Trend")
        ws3.append(["Quarter", *[f"{b} (M KRW)" for b in top_brands]])
        for qtr in trend_quarters:
            row = [qtr]
            for b in top_brands:
                row.append(round(rev_series[b].get(qtr, 0.0), 2))
            ws3.append(row)
        _style_header(ws3)

        # 폭 자동
        for ws in (ws1, ws2, ws3):
            for col_idx, cell in enumerate(ws[1], start=1):
                values = [str(r[col_idx - 1]) for r in ws.iter_rows(values_only=True)]
                max_len = max([len(v or "") for v in values] + [10]) + 2
                ws.column_dimensions[cell.column_letter].width = min(max_len, 30)

        # ── Sheet 4: Info (내보낸 범위 명시)
        ws4 = wb.create_sheet("Info")
        ws4.append(["항목", "값"])
        for k, v in (
            ("데이터 출처", data_meta["source"]),
            ("ATC4", f"{atc4_code} {atc4_desc}"),
            ("현황(Market Share 시트) 기준 분기", quarter),
            ("추이(Unit/Revenue Trend 시트) 기간", f"{trend_quarters[0]} ~ {trend_quarters[-1]}"),
            ("추이 상위 브랜드 선정 기준", f"{quarter} 매출(Values LC) 상위 {top_n}"),
            ("최신 적재 분기", data_meta["latest_quarter"] or ""),
            ("최근 업로드", data_meta["last_uploaded_at"] or ""),
            ("Units", "IQVIA 처방 단위(정·바이알 등)"),
            ("Values LC", "IQVIA Values LC(원)"),
        ):
            ws4.append([k, v])
        _style_header(ws4)
        ws4.column_dimensions["A"].width = 34
        ws4.column_dimensions["B"].width = 48

        import io
        from datetime import datetime
        from urllib.parse import quote
        from flask import Response
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        fname = (f"MarketShare_{atc4_code}_snap{quarter}_trend{trend_quarters[0]}-{trend_quarters[-1]}"
                 f"_{stamp}.xlsx")
        safe = re.sub(r"[^\w\-.]", "_", fname)[:120]
        return Response(
            buf.read(),
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(safe)}"},
        )
    except Exception as e:
        logger.error("market_share_export 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/market-share/atc4/<atc4_code>/trend")
def market_share_atc4_trend(atc4_code: str):
    """ATC4 시장 — 브랜드별 분기 트렌드 (top-N)."""
    top_n = min(int(request.args.get("top", 6)), 15)
    from_q = (request.args.get("from_quarter") or "").strip()
    to_q = (request.args.get("to_quarter") or "").strip()
    try:
        with db._connect() as conn:
            all_quarters = _ms_all_quarters(conn)
            if not all_quarters:
                return jsonify({"error": "no data"}), 404
            # from/to 범위 필터 (분기 문자열은 'YYYYQn' 사전식 정렬 = 시간순)
            quarters = [
                q for q in all_quarters
                if (not from_q or q >= from_q) and (not to_q or q <= to_q)
            ] or all_quarters
            latest = quarters[-1]   # top-N 선정 기준 = 범위 마지막 분기

            meta = conn.execute(
                "SELECT atc4_desc FROM market_share_products WHERE atc4_code=? LIMIT 1",
                (atc4_code,),
            ).fetchone()
            if not meta:
                return jsonify({"error": f"atc4 {atc4_code} 없음"}), 404
            atc4_desc = meta[0]

            top_rows = conn.execute(
                """
                SELECT p.product_name,
                       COALESCE(SUM(q.values_lc), 0) AS values_lc
                FROM market_share_products p
                LEFT JOIN market_share_quarterly q
                       ON q.product_id = p.product_id AND q.quarter = ?
                WHERE p.atc4_code = ?
                GROUP BY p.product_name
                ORDER BY values_lc DESC
                LIMIT ?
                """,
                (latest, atc4_code, top_n),
            ).fetchall()
            top_names = [r[0] for r in top_rows]

            # 분기 × 브랜드 집계 (values & units)
            trend_rows = conn.execute(
                """
                SELECT q.quarter, p.product_name,
                       SUM(q.values_lc) AS v,
                       SUM(q.dosage_units) AS u
                FROM market_share_products p
                JOIN market_share_quarterly q ON q.product_id = p.product_id
                WHERE p.atc4_code = ?
                GROUP BY q.quarter, p.product_name
                """,
                (atc4_code,),
            ).fetchall()

            # 분기별 전체 합계
            quarter_totals = conn.execute(
                """
                SELECT q.quarter,
                       SUM(q.values_lc) AS v,
                       SUM(q.dosage_units) AS u
                FROM market_share_products p
                JOIN market_share_quarterly q ON q.product_id = p.product_id
                WHERE p.atc4_code = ?
                GROUP BY q.quarter
                """,
                (atc4_code,),
            ).fetchall()
            tot_v = {r[0]: float(r[1] or 0.0) for r in quarter_totals}
            tot_u = {r[0]: float(r[2] or 0.0) for r in quarter_totals}

            series: dict[str, dict] = {
                n: {"values": {}, "units": {}, "values_share": {}, "units_share": {}}
                for n in top_names
            }
            qset = set(quarters)
            for r in trend_rows:
                qtr, name, v, u = r[0], r[1], float(r[2] or 0.0), float(r[3] or 0.0)
                if name not in series or qtr not in qset:
                    continue
                series[name]["values"][qtr] = v
                series[name]["units"][qtr] = u
                series[name]["values_share"][qtr] = (v / tot_v[qtr] * 100.0) if tot_v.get(qtr) else 0.0
                series[name]["units_share"][qtr] = (u / tot_u[qtr] * 100.0) if tot_u.get(qtr) else 0.0

        return jsonify({
            "atc4_code": atc4_code,
            "atc4_desc": atc4_desc,
            "quarters": quarters,
            "available_quarters": all_quarters,
            "top_brands": top_names,
            "series": series,
        })
    except Exception as e:
        logger.error("market_share_atc4_trend 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/market-share/brand")
def market_share_brand():
    """브랜드 상세 — (product_name, atc4_code) 기준. 패키지별 내역 + 분기 시계열."""
    name = (request.args.get("name") or "").strip()
    atc4 = (request.args.get("atc4") or "").strip()
    if not name or not atc4:
        return jsonify({"error": "name, atc4 쿼리 필수"}), 400
    try:
        with db._connect() as conn:
            quarters = _ms_all_quarters(conn)
            # 기준 분기 (기본 최신) — 순위/점유율/분기 매출은 이 분기 기준
            latest = _ms_resolve_quarter(quarters, request.args.get("quarter"))

            pack_rows = conn.execute(
                """
                SELECT product_id, product_name, molecule_desc, mfr_name, corp, mnc13,
                       pack, pack_desc, strength, pack_launch_date,
                       atc4_code, atc4_desc
                FROM market_share_products
                WHERE product_name = ? AND atc4_code = ?
                """,
                (name, atc4),
            ).fetchall()
            if not pack_rows:
                return jsonify({"error": "brand not found"}), 404

            pack_ids = [r[0] for r in pack_rows]
            placeholders = ",".join(["?"] * len(pack_ids))
            qrows = conn.execute(
                f"""
                SELECT quarter, SUM(values_lc), SUM(dosage_units)
                FROM market_share_quarterly
                WHERE product_id IN ({placeholders})
                GROUP BY quarter
                ORDER BY quarter ASC
                """,
                pack_ids,
            ).fetchall()
            quarterly = [
                {"quarter": r[0], "values_lc": float(r[1] or 0.0), "dosage_units": float(r[2] or 0.0)}
                for r in qrows
            ]

            # ATC4 내 순위 / 점유율 (최신 분기)
            rank_sql = """
                SELECT p.product_name, COALESCE(SUM(q.values_lc), 0) AS v
                FROM market_share_products p
                LEFT JOIN market_share_quarterly q
                       ON q.product_id = p.product_id AND q.quarter = ?
                WHERE p.atc4_code = ?
                GROUP BY p.product_name
                ORDER BY v DESC
            """
            ranked = conn.execute(rank_sql, (latest, atc4)).fetchall()
            total = sum(float(r[1] or 0.0) for r in ranked)
            rank = next((i for i, r in enumerate(ranked) if r[0] == name), -1) + 1
            brand_v = next((float(r[1] or 0.0) for r in ranked if r[0] == name), 0.0)
            share_pct = (brand_v / total * 100.0) if total > 0 else 0.0
            q_point = next((x for x in quarterly if x["quarter"] == latest), None)

            packs = [
                {
                    "product_id": r[0],
                    "pack": r[6],
                    "pack_desc": r[7],
                    "strength": r[8],
                    "pack_launch_date": r[9],
                }
                for r in pack_rows
            ]
            first = pack_rows[0]

        return jsonify({
            "product_name": first[1],
            "molecule_desc": first[2],
            "mfr_name": first[3],
            "corp": first[4],
            "mnc13": first[5],
            "atc4_code": first[10],
            "atc4_desc": first[11],
            "quarter": latest,
            "quarters": quarters,
            "market_rank": rank if rank > 0 else None,
            "market_share_pct": share_pct,
            "market_total_values_lc": total,
            "quarter_values_lc": q_point["values_lc"] if q_point else 0.0,
            "quarter_dosage_units": q_point["dosage_units"] if q_point else 0.0,
            "packs": packs,
            "quarterly": quarterly,
        })
    except Exception as e:
        logger.error("market_share_brand 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


# ──────────────────────────────────────────────────────────────────────────────
# Market Share 관리자 업로드
# ──────────────────────────────────────────────────────────────────────────────

import os  # noqa: E402
import tempfile  # noqa: E402
import json as _json  # noqa: E402


@app.post("/api/admin/market-share/upload")
@require_auth(role="admin")
def admin_market_share_upload():
    """IQVIA NSA-E 분기 Excel 업로드 → 적재."""
    if "file" not in request.files:
        return jsonify({"error": "file 필드 누락", "code": "NO_FILE"}), 400
    file = request.files["file"]
    if not file.filename or not file.filename.lower().endswith(".xlsx"):
        return jsonify({"error": "xlsx 파일만 허용", "code": "BAD_EXT"}), 400
    sheet = request.form.get("sheet") or "NSA"
    user_email = getattr(request, "user", {}).get("sub") if hasattr(request, "user") else None

    tmp_path: Path | None = None
    try:
        fd, tmp = tempfile.mkstemp(suffix=".xlsx")
        os.close(fd)
        tmp_path = Path(tmp)
        file.save(str(tmp_path))

        result = ingest_market_share(
            xlsx_path=tmp_path,
            db_path=db.db_path,
            sheet_name=sheet,
            uploaded_by=user_email,
        )
        result["filename"] = file.filename
        return jsonify(result)
    except ValueError as e:
        return jsonify({"error": str(e), "code": "BAD_SHEET"}), 400
    except Exception as e:
        logger.error("market_share_upload 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e), "code": "INGEST_FAIL"}), 500
    finally:
        if tmp_path and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


@app.get("/api/admin/market-share/uploads")
@require_auth(role="admin")
def admin_market_share_uploads():
    """최근 업로드 이력 (최대 50건)."""
    try:
        with db._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, uploaded_at, uploaded_by, filename, rows_ingested, quarters_json
                FROM market_share_upload_log
                ORDER BY id DESC LIMIT 50
                """
            ).fetchall()
            total_products = conn.execute(
                "SELECT COUNT(*) FROM market_share_products"
            ).fetchone()[0]
            total_points = conn.execute(
                "SELECT COUNT(*) FROM market_share_quarterly"
            ).fetchone()[0]
            quarters = _ms_all_quarters(conn)
        uploads = [
            {
                "id": r[0],
                "uploaded_at": r[1],
                "uploaded_by": r[2],
                "filename": r[3],
                "rows_ingested": r[4],
                "quarters": _json.loads(r[5]) if r[5] else [],
            }
            for r in rows
        ]
        return jsonify({
            "uploads": uploads,
            "totals": {
                "products": total_products,
                "quarterly_points": total_points,
                "quarters_available": quarters,
            },
        })
    except Exception as e:
        logger.error("market_share_uploads 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


# ──────────────────────────────────────────────────────────────────────────────
# MSD Korea 파이프라인
# ──────────────────────────────────────────────────────────────────────────────

def _pipeline_row_to_dict(r) -> dict:
    return {
        "id": r[0],
        "name": r[1],
        "phase": r[2],
        "indication": r[3],
        "expected_year": r[4],
        "status": r[5],
        "note": r[6],
        "created_at": r[7],
        "updated_at": r[8],
    }


@app.get("/api/msd/pipeline")
@require_auth()
def msd_pipeline_list():
    """전체 파이프라인 (인증 사용자 공통). status/year 로 필터 가능."""
    status = request.args.get("status")
    year = request.args.get("year")
    try:
        with db._connect() as conn:
            sql = "SELECT id, name, phase, indication, expected_year, status, note, created_at, updated_at FROM msd_pipeline"
            params: list = []
            conds: list[str] = []
            if status in ("current", "upcoming"):
                conds.append("status = ?")
                params.append(status)
            if year:
                try:
                    conds.append("expected_year = ?")
                    params.append(int(year))
                except ValueError:
                    pass
            if conds:
                sql += " WHERE " + " AND ".join(conds)
            sql += " ORDER BY expected_year ASC, name ASC"
            rows = conn.execute(sql, params).fetchall()
        return jsonify({"items": [_pipeline_row_to_dict(r) for r in rows]})
    except Exception as e:
        logger.error("msd_pipeline_list 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.post("/api/admin/msd/pipeline")
@require_auth(role="admin")
def msd_pipeline_create():
    body = request.get_json(silent=True) or {}
    name = (body.get("name") or "").strip()
    if not name:
        return jsonify({"error": "name 필수", "code": "INVALID"}), 400
    phase = body.get("phase") or None
    indication = body.get("indication") or None
    year = body.get("expected_year")
    try:
        year_int = int(year) if year not in (None, "") else None
    except (TypeError, ValueError):
        return jsonify({"error": "expected_year must be integer", "code": "INVALID"}), 400
    status = body.get("status") or "upcoming"
    if status not in ("current", "upcoming"):
        return jsonify({"error": "status must be current|upcoming", "code": "INVALID"}), 400
    note = body.get("note") or None
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    try:
        with db._connect() as conn:
            cur = conn.execute(
                "INSERT INTO msd_pipeline (name, phase, indication, expected_year, status, note, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (name, phase, indication, year_int, status, note, now, now),
            )
            new_id = cur.lastrowid
            conn.commit()
            row = conn.execute(
                "SELECT id, name, phase, indication, expected_year, status, note, created_at, updated_at "
                "FROM msd_pipeline WHERE id=?",
                (new_id,),
            ).fetchone()
        return jsonify({"item": _pipeline_row_to_dict(row)}), 201
    except Exception as e:
        logger.error("msd_pipeline_create 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.patch("/api/admin/msd/pipeline/<int:item_id>")
@require_auth(role="admin")
def msd_pipeline_update(item_id: int):
    body = request.get_json(silent=True) or {}
    updatable = {"name", "phase", "indication", "expected_year", "status", "note"}
    fields = {k: v for k, v in body.items() if k in updatable}
    if not fields:
        return jsonify({"error": "변경할 필드 없음", "code": "INVALID"}), 400
    if "status" in fields and fields["status"] not in ("current", "upcoming"):
        return jsonify({"error": "status must be current|upcoming", "code": "INVALID"}), 400
    if "expected_year" in fields and fields["expected_year"] not in (None, ""):
        try:
            fields["expected_year"] = int(fields["expected_year"])
        except (TypeError, ValueError):
            return jsonify({"error": "expected_year must be integer", "code": "INVALID"}), 400
    elif "expected_year" in fields:
        fields["expected_year"] = None
    from datetime import datetime, timezone
    fields["updated_at"] = datetime.now(timezone.utc).isoformat()
    set_clause = ", ".join(f"{k} = ?" for k in fields.keys())
    params = list(fields.values()) + [item_id]
    try:
        with db._connect() as conn:
            res = conn.execute(
                f"UPDATE msd_pipeline SET {set_clause} WHERE id = ?", params
            )
            if res.rowcount == 0:
                return jsonify({"error": "not found", "code": "NOT_FOUND"}), 404
            conn.commit()
            row = conn.execute(
                "SELECT id, name, phase, indication, expected_year, status, note, created_at, updated_at "
                "FROM msd_pipeline WHERE id=?",
                (item_id,),
            ).fetchone()
        return jsonify({"item": _pipeline_row_to_dict(row)})
    except Exception as e:
        logger.error("msd_pipeline_update 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.delete("/api/admin/msd/pipeline/<int:item_id>")
@require_auth(role="admin")
def msd_pipeline_delete(item_id: int):
    try:
        with db._connect() as conn:
            res = conn.execute("DELETE FROM msd_pipeline WHERE id = ?", (item_id,))
            if res.rowcount == 0:
                return jsonify({"error": "not found", "code": "NOT_FOUND"}), 404
            conn.commit()
        return jsonify({"ok": True})
    except Exception as e:
        logger.error("msd_pipeline_delete 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


# ──────────────────────────────────────────────────────────────────────────────
# Editable Factors — 경쟁사 브랜드 / 뉴스 키워드 팩터 admin CRUD
# (런타임 로더는 agents/editable_factors.py — DB 비어있으면 코드 상수로 폴백해 크롤 보호)
# ──────────────────────────────────────────────────────────────────────────────

_editable_factors.ensure_schema()


def _competitor_brand_row_to_dict(r) -> dict:
    return {
        "id": r["id"],
        "query": r["query"],
        "company": r["company"],
        "anchor": r["anchor"],
        "kind": r["kind"],
        "logo": r["logo"],
        "color": r["color"],
        "active": r["active"],
        "created_at": r["created_at"],
        "updated_at": r["updated_at"],
    }


def _news_factor_row_to_dict(r) -> dict:
    return {
        "id": r["id"],
        "scope": r["scope"],
        "kind": r["kind"],
        "agency": r["agency"],
        "term": r["term"],
        "active": r["active"],
        "created_at": r["created_at"],
        "updated_at": r["updated_at"],
    }


@app.get("/api/admin/competitor-brands")
@require_auth(role="admin")
def competitor_brands_list():
    try:
        _editable_factors.seed_editable_factors()
        with db._connect() as conn:
            rows = conn.execute(
                "SELECT id, query, company, anchor, kind, logo, color, active, "
                "created_at, updated_at FROM competitor_brand ORDER BY id"
            ).fetchall()
        return jsonify({"items": [_competitor_brand_row_to_dict(r) for r in rows]})
    except Exception as e:
        logger.error("competitor_brands_list 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.post("/api/admin/competitor-brands")
@require_auth(role="admin")
def competitor_brands_create():
    body = request.get_json(silent=True) or {}
    query = (body.get("query") or "").strip()
    company = (body.get("company") or "").strip()
    if not query:
        return jsonify({"error": "query 필수", "code": "INVALID"}), 400
    if not company:
        return jsonify({"error": "company 필수", "code": "INVALID"}), 400
    kind = body.get("kind") or "competitor"
    if kind not in ("competitor", "msd_asset"):
        return jsonify({"error": "kind must be competitor|msd_asset", "code": "INVALID"}), 400
    anchor = body.get("anchor") or None
    logo = body.get("logo") or None
    color = body.get("color") or None
    active = 1 if body.get("active", True) else 0
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        with db._connect() as conn:
            cur = conn.execute(
                "INSERT INTO competitor_brand "
                "(query, company, anchor, kind, logo, color, active, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (query, company, anchor, kind, logo, color, active, now, now),
            )
            new_id = cur.lastrowid
            conn.commit()
            row = conn.execute(
                "SELECT id, query, company, anchor, kind, logo, color, active, "
                "created_at, updated_at FROM competitor_brand WHERE id=?",
                (new_id,),
            ).fetchone()
        _editable_factors.invalidate_cache()
        return jsonify({"item": _competitor_brand_row_to_dict(row)}), 201
    except sqlite3.IntegrityError:
        return jsonify({"error": "query 중복", "code": "DUPLICATE"}), 400
    except Exception as e:
        logger.error("competitor_brands_create 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.patch("/api/admin/competitor-brands/<int:item_id>")
@require_auth(role="admin")
def competitor_brands_update(item_id: int):
    body = request.get_json(silent=True) or {}
    updatable = {"query", "company", "anchor", "kind", "logo", "color", "active"}
    fields = {k: v for k, v in body.items() if k in updatable}
    if not fields:
        return jsonify({"error": "변경할 필드 없음", "code": "INVALID"}), 400
    if "kind" in fields and fields["kind"] not in ("competitor", "msd_asset"):
        return jsonify({"error": "kind must be competitor|msd_asset", "code": "INVALID"}), 400
    if "query" in fields and not (fields["query"] or "").strip():
        return jsonify({"error": "query 비울 수 없음", "code": "INVALID"}), 400
    if "active" in fields:
        fields["active"] = 1 if fields["active"] else 0
    from datetime import datetime, timezone
    fields["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    set_clause = ", ".join(f"{k} = ?" for k in fields.keys())
    params = list(fields.values()) + [item_id]
    try:
        with db._connect() as conn:
            res = conn.execute(
                f"UPDATE competitor_brand SET {set_clause} WHERE id = ?", params
            )
            if res.rowcount == 0:
                return jsonify({"error": "not found", "code": "NOT_FOUND"}), 404
            conn.commit()
            row = conn.execute(
                "SELECT id, query, company, anchor, kind, logo, color, active, "
                "created_at, updated_at FROM competitor_brand WHERE id=?",
                (item_id,),
            ).fetchone()
        _editable_factors.invalidate_cache()
        return jsonify({"item": _competitor_brand_row_to_dict(row)})
    except sqlite3.IntegrityError:
        return jsonify({"error": "query 중복", "code": "DUPLICATE"}), 400
    except Exception as e:
        logger.error("competitor_brands_update 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.delete("/api/admin/competitor-brands/<int:item_id>")
@require_auth(role="admin")
def competitor_brands_delete(item_id: int):
    try:
        with db._connect() as conn:
            res = conn.execute("DELETE FROM competitor_brand WHERE id = ?", (item_id,))
            if res.rowcount == 0:
                return jsonify({"error": "not found", "code": "NOT_FOUND"}), 404
            conn.commit()
        _editable_factors.invalidate_cache()
        return jsonify({"ok": True})
    except Exception as e:
        logger.error("competitor_brands_delete 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/admin/news-factors")
@require_auth(role="admin")
def news_factors_list():
    scope = request.args.get("scope")
    kind = request.args.get("kind")
    try:
        _editable_factors.seed_editable_factors()
        sql = ("SELECT id, scope, kind, agency, term, active, created_at, updated_at "
               "FROM news_keyword_factor")
        conds: list[str] = []
        params: list = []
        if scope:
            conds.append("scope = ?")
            params.append(scope)
        if kind:
            conds.append("kind = ?")
            params.append(kind)
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY id"
        with db._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return jsonify({"items": [_news_factor_row_to_dict(r) for r in rows]})
    except Exception as e:
        logger.error("news_factors_list 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.post("/api/admin/news-factors")
@require_auth(role="admin")
def news_factors_create():
    body = request.get_json(silent=True) or {}
    scope = body.get("scope") or ""
    kind = body.get("kind") or ""
    term = (body.get("term") or "").strip()
    if scope not in ("competitor", "gov"):
        return jsonify({"error": "scope must be competitor|gov", "code": "INVALID"}), 400
    if kind not in ("relevance", "context_anchor", "gov_seed"):
        return jsonify({"error": "kind must be relevance|context_anchor|gov_seed", "code": "INVALID"}), 400
    if not term:
        return jsonify({"error": "term 필수", "code": "INVALID"}), 400
    agency = body.get("agency") or None
    active = 1 if body.get("active", True) else 0
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        with db._connect() as conn:
            cur = conn.execute(
                "INSERT INTO news_keyword_factor "
                "(scope, kind, agency, term, active, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (scope, kind, agency, term, active, now, now),
            )
            new_id = cur.lastrowid
            conn.commit()
            row = conn.execute(
                "SELECT id, scope, kind, agency, term, active, created_at, updated_at "
                "FROM news_keyword_factor WHERE id=?",
                (new_id,),
            ).fetchone()
        _editable_factors.invalidate_cache()
        return jsonify({"item": _news_factor_row_to_dict(row)}), 201
    except Exception as e:
        logger.error("news_factors_create 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.patch("/api/admin/news-factors/<int:item_id>")
@require_auth(role="admin")
def news_factors_update(item_id: int):
    body = request.get_json(silent=True) or {}
    updatable = {"scope", "kind", "agency", "term", "active"}
    fields = {k: v for k, v in body.items() if k in updatable}
    if not fields:
        return jsonify({"error": "변경할 필드 없음", "code": "INVALID"}), 400
    if "scope" in fields and fields["scope"] not in ("competitor", "gov"):
        return jsonify({"error": "scope must be competitor|gov", "code": "INVALID"}), 400
    if "kind" in fields and fields["kind"] not in ("relevance", "context_anchor", "gov_seed"):
        return jsonify({"error": "kind must be relevance|context_anchor|gov_seed", "code": "INVALID"}), 400
    if "term" in fields and not (fields["term"] or "").strip():
        return jsonify({"error": "term 비울 수 없음", "code": "INVALID"}), 400
    if "active" in fields:
        fields["active"] = 1 if fields["active"] else 0
    from datetime import datetime, timezone
    fields["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    set_clause = ", ".join(f"{k} = ?" for k in fields.keys())
    params = list(fields.values()) + [item_id]
    try:
        with db._connect() as conn:
            res = conn.execute(
                f"UPDATE news_keyword_factor SET {set_clause} WHERE id = ?", params
            )
            if res.rowcount == 0:
                return jsonify({"error": "not found", "code": "NOT_FOUND"}), 404
            conn.commit()
            row = conn.execute(
                "SELECT id, scope, kind, agency, term, active, created_at, updated_at "
                "FROM news_keyword_factor WHERE id=?",
                (item_id,),
            ).fetchone()
        _editable_factors.invalidate_cache()
        return jsonify({"item": _news_factor_row_to_dict(row)})
    except Exception as e:
        logger.error("news_factors_update 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.delete("/api/admin/news-factors/<int:item_id>")
@require_auth(role="admin")
def news_factors_delete(item_id: int):
    try:
        with db._connect() as conn:
            res = conn.execute("DELETE FROM news_keyword_factor WHERE id = ?", (item_id,))
            if res.rowcount == 0:
                return jsonify({"error": "not found", "code": "NOT_FOUND"}), 404
            conn.commit()
        _editable_factors.invalidate_cache()
        return jsonify({"ok": True})
    except Exception as e:
        logger.error("news_factors_delete 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


# ──────────────────────────────────────────────────────────────────────────────
# Home 브랜드 (home_brand) admin CRUD — DEFAULT_BRANDS DB화 (Phase 3)
# (런타임 로더는 agents/editable_factors.py get_home_brands() — DB 비어있으면
#  agents.media_intelligence.DEFAULT_BRANDS 상수로 폴백해 Home 브랜드 트래픽 크롤 보호)
# ──────────────────────────────────────────────────────────────────────────────

_HOME_BRAND_COLS = ("id, brand, therapeutic_area, source, related_from, active, "
                    "related_terms_json, created_at, updated_at")


def _home_brand_row_to_dict(r) -> dict:
    try:
        related_terms = json.loads(r["related_terms_json"] or "[]")
    except Exception:
        related_terms = []
    return {
        "id": r["id"],
        "brand": r["brand"],
        "therapeutic_area": r["therapeutic_area"],
        "source": r["source"],
        "related_from": r["related_from"],
        "active": r["active"],
        "related_terms": related_terms,
        "created_at": r["created_at"],
        "updated_at": r["updated_at"],
    }


def _bust_home_brand_caches() -> None:
    """home_brand 쓰기 직후 — 로더 인메모리 캐시 + 오늘자 brand_traffic 파일 캐시 무효화.
    (파일 캐시 키에 브랜드 해시가 포함되지만 즉시 반영 보장을 위한 belt-and-suspenders.)"""
    _editable_factors.invalidate_cache()
    try:
        _media_intel.invalidate_brand_traffic_cache()
    except Exception as e:
        logger.warning("brand_traffic 파일 캐시 무효화 실패: %s", e)


@app.get("/api/admin/home-brands")
@require_auth(role="admin")
def home_brands_list():
    source = request.args.get("source")
    active = request.args.get("active")
    try:
        _editable_factors.seed_home_brands()
        sql = f"SELECT {_HOME_BRAND_COLS} FROM home_brand"
        conds: list[str] = []
        params: list = []
        if source:
            conds.append("source = ?")
            params.append(source)
        if active is not None:
            conds.append("active = ?")
            params.append(1 if active in ("1", "true", "True") else 0)
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY id"
        with db._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return jsonify({"items": [_home_brand_row_to_dict(r) for r in rows]})
    except Exception as e:
        logger.error("home_brands_list 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.post("/api/admin/home-brands")
@require_auth(role="admin")
def home_brands_create():
    body = request.get_json(silent=True) or {}
    brand = (body.get("brand") or "").strip()
    if not brand:
        return jsonify({"error": "brand 필수", "code": "INVALID"}), 400
    source = body.get("source") or "seed"
    if source not in ("seed", "related"):
        return jsonify({"error": "source must be seed|related", "code": "INVALID"}), 400
    therapeutic_area = body.get("therapeutic_area") or None
    related_from = body.get("related_from") or None
    active = 1 if body.get("active", True) else 0
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        with db._connect() as conn:
            cur = conn.execute(
                "INSERT INTO home_brand "
                "(brand, therapeutic_area, source, related_from, active, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (brand, therapeutic_area, source, related_from, active, now, now),
            )
            new_id = cur.lastrowid
            conn.commit()
            row = conn.execute(
                f"SELECT {_HOME_BRAND_COLS} FROM home_brand WHERE id=?",
                (new_id,),
            ).fetchone()
        _bust_home_brand_caches()
        return jsonify({"item": _home_brand_row_to_dict(row)}), 201
    except sqlite3.IntegrityError:
        return jsonify({"error": "brand 중복", "code": "DUPLICATE"}), 400
    except Exception as e:
        logger.error("home_brands_create 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.patch("/api/admin/home-brands/<int:item_id>")
@require_auth(role="admin")
def home_brands_update(item_id: int):
    body = request.get_json(silent=True) or {}
    updatable = {"brand", "therapeutic_area", "source", "related_from", "active"}
    fields = {k: v for k, v in body.items() if k in updatable}
    # related_terms: 승인된 보조 검색어 배열 편집 (seed 행 전용)
    if "related_terms" in body:
        terms = body["related_terms"]
        if not isinstance(terms, list) or not all(isinstance(t, str) for t in terms):
            return jsonify({"error": "related_terms 는 문자열 배열", "code": "INVALID"}), 400
        fields["related_terms_json"] = json.dumps(
            [t.strip() for t in terms if t.strip()], ensure_ascii=False
        )
    if not fields:
        return jsonify({"error": "변경할 필드 없음", "code": "INVALID"}), 400
    if "source" in fields and fields["source"] not in ("seed", "related"):
        return jsonify({"error": "source must be seed|related", "code": "INVALID"}), 400
    if "brand" in fields and not (fields["brand"] or "").strip():
        return jsonify({"error": "brand 비울 수 없음", "code": "INVALID"}), 400
    if "active" in fields:
        fields["active"] = 1 if fields["active"] else 0
    from datetime import datetime, timezone
    fields["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    set_clause = ", ".join(f"{k} = ?" for k in fields.keys())
    params = list(fields.values()) + [item_id]
    try:
        with db._connect() as conn:
            existing = conn.execute(
                "SELECT source FROM home_brand WHERE id = ?", (item_id,)
            ).fetchone()
            if existing is None:
                return jsonify({"error": "not found", "code": "NOT_FOUND"}), 404
            # related 후보는 독립 브랜드로 활성화 금지 — 승인은 /approve 로
            # 시드의 보조 검색어(related_terms_json)에 편입한다.
            if existing["source"] == "related" and fields.get("active") == 1:
                return jsonify({
                    "error": "related 후보는 활성화 불가 — POST /api/admin/home-brands/<id>/approve 로 "
                             "시드의 보조 검색어에 추가하세요",
                    "code": "RELATED_ACTIVATE_FORBIDDEN",
                }), 400
            res = conn.execute(
                f"UPDATE home_brand SET {set_clause} WHERE id = ?", params
            )
            if res.rowcount == 0:
                return jsonify({"error": "not found", "code": "NOT_FOUND"}), 404
            conn.commit()
            row = conn.execute(
                f"SELECT {_HOME_BRAND_COLS} FROM home_brand WHERE id=?",
                (item_id,),
            ).fetchone()
        _bust_home_brand_caches()
        return jsonify({"item": _home_brand_row_to_dict(row)})
    except sqlite3.IntegrityError:
        return jsonify({"error": "brand 중복", "code": "DUPLICATE"}), 400
    except Exception as e:
        logger.error("home_brands_update 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.delete("/api/admin/home-brands/<int:item_id>")
@require_auth(role="admin")
def home_brands_delete(item_id: int):
    try:
        with db._connect() as conn:
            res = conn.execute("DELETE FROM home_brand WHERE id = ?", (item_id,))
            if res.rowcount == 0:
                return jsonify({"error": "not found", "code": "NOT_FOUND"}), 404
            conn.commit()
        _bust_home_brand_caches()
        return jsonify({"ok": True})
    except Exception as e:
        logger.error("home_brands_delete 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.post("/api/admin/home-brands/<int:item_id>/approve")
@require_auth(role="admin")
def home_brands_approve(item_id: int):
    """related 후보 승인 — 후보 brand 를 원본 시드(related_from)의 related_terms_json
    보조 검색어에 추가하고 후보 행을 삭제한다. (독립 브랜드로 승격하지 않음 —
    집계는 시드 brand 하나로 합산.) 거절은 기존 DELETE 사용."""
    try:
        res = _editable_factors.approve_related_candidate(item_id)
        _bust_home_brand_caches()
        return jsonify({"ok": True, **res})
    except LookupError:
        return jsonify({"error": "not found", "code": "NOT_FOUND"}), 404
    except ValueError as e:
        return jsonify({"error": str(e), "code": "INVALID"}), 400
    except Exception as e:
        logger.error("home_brands_approve 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.post("/api/admin/home-brands/expand")
@require_auth(role="admin")
def home_brands_expand():
    """Naver 연관검색어(자동완성, 크레덴셜 불필요) 로 보조 검색어 후보 제안(source='related',
    active=0 대기 큐) — admin 이 이후 POST /<id>/approve 로 승인하면 원본 시드의
    보조 검색어(related_terms_json)로 편입되어 해당 시드의 검색을 넓힌다."""
    try:
        from agents import naver_related
        res = naver_related.expand_home_brands()
        _bust_home_brand_caches()
        return jsonify(res)
    except Exception as e:
        logger.error("home_brands_expand 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


# ──────────────────────────────────────────────────────────────────────────────
# Daily Mailing — 구독 신청 설정 (사용자별 CRUD + 초안 미리보기)
# ──────────────────────────────────────────────────────────────────────────────

from agents.notify.mailer import (  # noqa: E402
    send_email as _mail_send,
    smtp_configured as _mail_smtp_configured,
)
from agents.notify.digest import render_daily_digest as _mail_render_digest  # noqa: E402
try:  # agents.daily_mailing 은 origin/main 최신 커밋(ffa5b5c1)에서 참조되나 모듈 미포함 → 방어적 처리
    from agents.daily_mailing.storage import load_admin_kanban as _daily_mailing_admin_kanban  # noqa: E402
except Exception as _e:  # pragma: no cover - 모듈 부재 시 해당 admin 칸반 엔드포인트만 비활성
    _daily_mailing_admin_kanban = None
    logger.warning("agents.daily_mailing.storage 미존재 — daily-mailing 칸반 엔드포인트 비활성 (%s)", _e)

# mail_subscription.test_request_json 멱등 마이그레이션 — 테스트 메일 요청을 행에 지속해
# 스콥 export(로컬+비공개 repo 발행)가 항상 최신 플래그를 반영하게 한다.
try:
    from agents.daily_mailing.subscription_bridge import ensure_test_request_column as _ensure_mail_sub_test_request_col  # noqa: E402
    with db._connect() as _conn:
        _ensure_mail_sub_test_request_col(_conn)
except Exception as _e:  # pragma: no cover - 마이그레이션 실패 시 mail-sub 엔드포인트가 SELECT 에서 드러남
    logger.warning("mail_subscription.test_request_json 마이그레이션 실패: %s", _e)

# mail_subscription.delivery_mode / include_top_ma_news 멱등 마이그레이션 (Daily Mailing 프로덕션 발송)
try:
    from agents.daily_mailing.subscription_bridge import ensure_delivery_columns as _ensure_mail_sub_delivery_cols  # noqa: E402
    with db._connect() as _conn:
        _ensure_mail_sub_delivery_cols(_conn)
except Exception as _e:  # pragma: no cover
    logger.warning("mail_subscription 발송모드 컬럼 마이그레이션 실패: %s", _e)


def _mail_scope_export(publish: bool) -> None:
    """구독 변경/테스트요청 직후 스콥 export (best-effort — 저장 응답을 절대 막지 않음).

    2026-09-18 헤르메스 git 버스 retire — 구독 CRUD/테스트요청 훅에서 더 이상 호출하지 않는다
    (프로덕션 서버가 DB 스콥으로 직접 생성·발송). 정의는 롤백용으로만 보존.

    publish=False: 빠른 로컬 스냅샷만 (create/update/delete 훅).
    publish=True: 비공개 repo scopes/ 채널 발행 시도 (test-request '지금 보내기' 의도).
    권위 발행은 scheduler 의 daily_mailing_scope_export_job(15분 주기)이 담당.
    """
    try:
        from agents.ingest.daily_mailing_scope_export import export_scopes
        res = export_scopes(publish=publish)
        if res.get("errors"):
            logger.warning("daily mailing scope export 부분 실패: %s", res["errors"])
    except Exception as e:
        logger.warning("daily mailing scope export 실패(무시): %s", e)


def _mail_sub_row_to_dict(r) -> dict:
    import json as _json
    return {
        "id": r[0],
        "name": r[1],
        "keywords": _json.loads(r[2]) if r[2] else [],
        "media": _json.loads(r[3]) if r[3] else [],
        "schedule": r[4],
        "time": r[5],
        "weekDay": r[6],
        "emails": _json.loads(r[7]) if r[7] else [],
        "active": bool(r[8]),
        "created_at": r[9],
        "updated_at": r[10],
        "last_sent_at": r[11],
        "companies": _json.loads(r[12]) if len(r) > 12 and r[12] else [],
        "brands": _json.loads(r[13]) if len(r) > 13 and r[13] else [],
        "policy_topics": _json.loads(r[14]) if len(r) > 14 and r[14] else [],
        "disease_areas": _json.loads(r[15]) if len(r) > 15 and r[15] else [],
        "custom_sources": _json.loads(r[16]) if len(r) > 16 and r[16] else [],
        "test_request": _json.loads(r[17]) if len(r) > 17 and r[17] else None,
        "deliveryMode": r[18] if len(r) > 18 and r[18] else "approval",
        "includeTopMaNews": bool(r[19]) if len(r) > 19 and r[19] is not None else True,
    }


_MAIL_SUB_COLS = "id, name, keywords_json, media_json, schedule, time, week_day, emails_json, active, created_at, updated_at, last_sent_at, companies_json, brands_json, policy_topics_json, disease_areas_json, custom_sources_json, test_request_json, delivery_mode, include_top_ma_news"


# Daily Mailing 고정 소스셋 (LOCKED) — 프론트 MEDIA_CATEGORIES 와 일치.
# 사용자는 소스를 선택하지 않는다; 모든 구독이 이 canonical 집합을 사용.
DEFAULT_MAIL_SOURCES = [
    "medi", "doctorsnews", "medigate", "yakup", "kpanews", "hitnews",
    "chosun", "joongang", "donga", "hani", "kyunghyang",
    "hankyung", "maeil", "edaily", "mt", "fnews",
    "ytn", "kbs", "mbc", "naver", "daum",
]


def _with_default_sources(fields: dict) -> dict:
    """media/custom_sources 가 비어있으면 고정 소스셋으로 채운다 (create 시).
    값이 이미 있으면(구버전 payload) 그대로 유지 — 하위호환."""
    import json as _json
    if not fields.get("media_json"):
        fields["media_json"] = _json.dumps(DEFAULT_MAIL_SOURCES, ensure_ascii=False)
    if "custom_sources_json" not in fields:
        fields["custom_sources_json"] = _json.dumps([], ensure_ascii=False)
    return fields


def _coerce_mail_sub_input(body: dict) -> dict | tuple[dict, str]:
    import json as _json
    out: dict = {}
    if "name" in body:
        name = (body.get("name") or "").strip()
        if not name:
            return ({}, "name required")
        out["name"] = name
    if "keywords" in body:
        kws = body.get("keywords") or []
        if not isinstance(kws, list):
            return ({}, "keywords must be array")
        out["keywords_json"] = _json.dumps([str(x) for x in kws], ensure_ascii=False)
    if "media" in body:
        media = body.get("media") or []
        if not isinstance(media, list):
            return ({}, "media must be array")
        out["media_json"] = _json.dumps([str(x) for x in media], ensure_ascii=False)
    if "schedule" in body:
        sched = body.get("schedule")
        if sched not in ("Daily", "Weekly"):
            return ({}, "schedule must be Daily|Weekly")
        out["schedule"] = sched
    if "time" in body:
        t = (body.get("time") or "").strip()
        if not t:
            return ({}, "time required")
        out["time"] = t
    if "weekDay" in body:
        wd = body.get("weekDay")
        out["week_day"] = wd if wd else None
    if "emails" in body:
        emails = body.get("emails") or []
        if not isinstance(emails, list):
            return ({}, "emails must be array")
        cleaned = [e.strip() for e in emails if isinstance(e, str) and e.strip()]
        if not cleaned:
            return ({}, "at least one email required")
        out["emails_json"] = _json.dumps(cleaned, ensure_ascii=False)
    if "active" in body:
        out["active"] = 1 if body.get("active") else 0
    # 모니터링 스콥 확장 필드 (선택) — dashboard_scope 품질 향상용
    for field, col in (("companies", "companies_json"), ("brands", "brands_json"),
                       ("policyTopics", "policy_topics_json"), ("diseaseAreas", "disease_areas_json")):
        if field in body:
            vals = body.get(field) or []
            if not isinstance(vals, list):
                return ({}, f"{field} must be array")
            out[col] = _json.dumps([str(x) for x in vals], ensure_ascii=False)
    # 사용자 추가 사이트 [{url, name?}] — 헤르메스가 키워드 검색 (미등록 소스)
    if "customSources" in body:
        raw = body.get("customSources") or []
        if not isinstance(raw, list):
            return ({}, "customSources must be array")
        cleaned = []
        for entry in raw:
            url = (entry.get("url") if isinstance(entry, dict) else str(entry)).strip()
            if not (url.startswith("http://") or url.startswith("https://")):
                return ({}, f"custom source url must be http(s): {url[:40]}")
            name = (entry.get("name") if isinstance(entry, dict) else "") or ""
            cleaned.append({"url": url, "name": str(name).strip()})
        out["custom_sources_json"] = _json.dumps(cleaned, ensure_ascii=False)
    if "deliveryMode" in body:
        mode = body.get("deliveryMode")
        if mode not in ("approval", "auto"):
            return ({}, "deliveryMode must be approval|auto")
        out["delivery_mode"] = mode
    if "includeTopMaNews" in body:
        out["include_top_ma_news"] = 1 if body.get("includeTopMaNews") else 0
    return out


_MAIL_SCOPE_BODY_KEYS = {"name": "name", "keywords": "keywords", "brands": "brands", "companies": "companies",
                         "policyTopics": "policy_topics", "diseaseAreas": "disease_areas"}


def _known_mail_brands() -> list[str]:
    """이름-약제 불일치 경고용 약제 사전: MSD 브랜드 + 경쟁사 뉴스 아카이브 브랜드."""
    from agents.daily_mailing.scope_validation import MSD_BRANDS
    brands = set(MSD_BRANDS)
    try:
        with db._connect() as conn:
            brands.update(r[0] for r in conn.execute(
                "SELECT DISTINCT brand FROM competitor_news WHERE brand IS NOT NULL AND brand <> ''"))
    except Exception:
        pass
    return sorted(brands)


def _mail_scope_for_validation(body: dict, existing: dict | None = None) -> dict:
    """검증 대상 스콥 = 기존 구독 값(수정 시) 위에 요청 본문 값을 덮어쓴 것."""
    merged: dict = {"name": "", "keywords": [], "brands": [], "companies": [], "policy_topics": [], "disease_areas": []}
    if existing:
        for key in merged:
            merged[key] = existing.get(key, merged[key])
    for body_key, key in _MAIL_SCOPE_BODY_KEYS.items():
        if body_key in body:
            merged[key] = body.get(body_key) or ("" if key == "name" else [])
    return merged


def _mail_sub_exists(item_id: int, owner: str) -> bool:
    with db._connect() as conn:
        return conn.execute("SELECT 1 FROM mail_subscription WHERE id=? AND owner_email=?",
                            (item_id, owner)).fetchone() is not None


@app.get("/api/regimen-comparisons")
@require_auth()
def regimen_list():
    """투약비용비교 레지멘 목록 (소유자 스코프)."""
    owner = request.user["sub"]  # type: ignore[attr-defined]
    try:
        return jsonify({"items": db.list_regimens(owner_email=owner)})
    except Exception as e:
        logger.error("regimen_list 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.post("/api/regimen-comparisons")
@require_auth()
def regimen_create():
    owner = request.user["sub"]  # type: ignore[attr-defined]
    body = request.get_json(silent=True) or {}
    name = (body.get("name") or "").strip()
    payload = body.get("payload")
    if not name or not isinstance(payload, dict):
        return jsonify({"error": "name, payload 필요", "code": "INVALID"}), 400
    try:
        rid = db.create_regimen(name, payload, owner_email=owner)
        return jsonify(db.get_regimen(rid)), 201
    except Exception as e:
        logger.error("regimen_create 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.put("/api/regimen-comparisons/<int:regimen_id>")
@require_auth()
def regimen_update(regimen_id: int):
    owner = request.user["sub"]  # type: ignore[attr-defined]
    existing = db.get_regimen(regimen_id)
    if not existing:
        return jsonify({"error": "not found"}), 404
    if existing.get("owner_email") and existing["owner_email"] != owner:
        return jsonify({"error": "forbidden"}), 403
    body = request.get_json(silent=True) or {}
    name = (body.get("name") or existing.get("name") or "").strip()
    payload = body.get("payload")
    if not isinstance(payload, dict):
        return jsonify({"error": "payload 필요", "code": "INVALID"}), 400
    try:
        db.update_regimen(regimen_id, name, payload)
        return jsonify(db.get_regimen(regimen_id))
    except Exception as e:
        logger.error("regimen_update 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.delete("/api/regimen-comparisons/<int:regimen_id>")
@require_auth()
def regimen_delete(regimen_id: int):
    owner = request.user["sub"]  # type: ignore[attr-defined]
    existing = db.get_regimen(regimen_id)
    if not existing:
        return jsonify({"error": "not found"}), 404
    if existing.get("owner_email") and existing["owner_email"] != owner:
        return jsonify({"error": "forbidden"}), 403
    db.delete_regimen(regimen_id)
    return jsonify({"ok": True})


# ── 투약비용비교 as-of 가격 (국내 brand + 주성분 가중평균 WAP) ──────────────────
#   기준일(as-of) 1개로 brand=우리 DB 이력 최신가, WAP=외부 HIRA API 단위가 조회 후
#   _enrichment_agent.get(current_price=...) 로 일/월/연 치료비 재계산. 표시가 기반.

_WAP_CONC_PAREN_RE = re.compile(r"\([^)]*?/\s*m?[lL][^)]*?\)")  # 농도 괄호 (.../mL)
_WAP_NUM_RE = re.compile(r"\d+(?:\.\d+)?")
_WAP_INN_RE = re.compile(r"[a-zA-Z][a-zA-Z\-]+")


def _wap_strength_sig(text: str | None) -> frozenset:
    """성분명에서 농도 괄호(.../mL) 제거 후 숫자 집합 — WAP 규격↔제품 강도 매칭용.

    WAP 'ravulizumab 0.3(10mg/mL)' / DB 'ravulizumab 0.3g(0.1g/mL)' → 둘 다 {0.3}.
    HIRA 동일 출처라 단위(g)가 일관 → 숫자 비교로 충분.
    """
    if not text:
        return frozenset()
    s = _WAP_CONC_PAREN_RE.sub("", text)
    out = set()
    for x in _WAP_NUM_RE.findall(s):
        try:
            out.add(round(float(x), 4))
        except ValueError:
            pass
    return frozenset(out)


def _wap_pick_representative(ingredient_name: str | None) -> dict | None:
    """WAP ingredient_name(영문) → INN + 총강도 매칭으로 대표 국내제품 1건.

    용법용량(daily_dose_units/cycle)은 강도에 종속되므로 같은 강도 제품을 골라야
    WAP 단위가와 정합. 정확 매칭 우선, 실패 시 가격보유 최신(cands[0]) 대용.
    """
    if not ingredient_name:
        return None
    m = _WAP_INN_RE.match(ingredient_name.strip())
    if not m:
        return None
    cands = db.find_by_ingredient_strength(m.group(0))
    if not cands:
        return None
    target = _wap_strength_sig(ingredient_name)
    matched = [c for c in cands if _wap_strength_sig(c.get("ingredient")) == target] or cands
    # 강도 일치 후보 중 enrichment(용법) 보유 제품 우선 → WAP 단위가×용법 비용 산출률↑.
    try:
        norm_keys = {_normalize_brand(c.get("product_name_kr") or ""): c for c in matched}
        with db._connect() as conn:
            ph = ",".join(["?"] * len(norm_keys))
            rows = conn.execute(
                f"SELECT normalized_name FROM drug_enrichment "
                f"WHERE normalized_name IN ({ph}) AND daily_dose_units IS NOT NULL",
                tuple(norm_keys.keys()),
            ).fetchall()
        for r in rows:
            if r[0] in norm_keys:
                return norm_keys[r[0]]
    except Exception as e:
        logger.debug("[wap] enriched 대표 선정 실패: %s", e)
    return matched[0]


# 2026-12-10: 가장 안쪽 농도 괄호만 제거 — "(as gemcitabine 1g(38mg/mL))" 에서 바깥 괄호째 지워 함량을 잃던 문제
_CONC_PAREN_STRIP_RE = re.compile(r"\([^()]*?/\s*m?[lL][^()]*?\)")
_AMOUNT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(밀리그램|㎎|mg|그램|g)", re.IGNORECASE)


def _total_content_mg(*texts) -> float | None:
    """투여 단위당 주성분 총 mg(경구=정 mg, 주사=총 vial mg). 농도(/mL) 괄호 제외, 최대값."""
    for t in texts:
        if not t:
            continue
        s = _CONC_PAREN_STRIP_RE.sub("", str(t))
        best = None
        for m in _AMOUNT_RE.finditer(s):
            val = float(m.group(1))
            mg = val * 1000 if m.group(2).lower() in ("그램", "g") else val
            if best is None or mg > best:
                best = mg
        if best:
            return best
    return None


def _normalize_dose_override(ov: dict | None) -> dict | None:
    """프론트 camelCase doseOverride → snake dosing dict (수동 보정)."""
    if not ov:
        return None
    m = {
        "schedule": ov.get("schedule"),
        "daily_dose_mg": ov.get("dailyDoseMg"),
        "daily_dose_units": ov.get("dailyDoseUnits"),
        "cycle_days": ov.get("cycleDays"),
        "doses_per_cycle": ov.get("dosesPerCycle"),
    }
    return m if any(v is not None for v in m.values()) else None


def _dosing_to_cost(dosing: dict | None, unit_price, unit_strength_mg=None) -> dict:
    """구조화 dosing × 단위가 → {daily, monthly, annual, basis}. daily_dose_mg(1일 평균 mg) 우선."""
    d = dosing or {}
    if not unit_price or unit_price <= 0:
        return {"daily": None, "monthly": None, "annual": None, "basis": ""}
    daily, basis = None, ""
    ddm, units, sched = d.get("daily_dose_mg"), d.get("daily_dose_units"), d.get("schedule")
    if ddm is not None and unit_strength_mg:
        daily = unit_price * (ddm / unit_strength_mg)
        basis = f"{ddm:g}mg/일 ÷ {unit_strength_mg:g}mg/단위 × 단위가"
    elif units is not None and sched == "continuous":
        daily = unit_price * units
        basis = f"{units:g}단위/일 × 단위가"
    elif sched == "cycle" and d.get("cycle_days") and d.get("doses_per_cycle"):
        daily = unit_price * d["doses_per_cycle"] / d["cycle_days"]
        basis = f"{d['doses_per_cycle']:g}단위 / {d['cycle_days']}일주기"
    if daily is None:
        return {"daily": None, "monthly": None, "annual": None, "basis": "용법 미확정"}
    return {"daily": round(daily), "monthly": round(daily * 30), "annual": round(daily * 365), "basis": basis}


def _dose_info(dosing: dict | None, basis: str) -> dict | None:
    """프론트 doseInfo(camelCase 스냅샷)."""
    if not dosing:
        return None
    return {
        "schedule": dosing.get("schedule"),
        "dailyDoseMg": dosing.get("daily_dose_mg"),
        "dailyDoseUnits": dosing.get("daily_dose_units"),
        "cycleDays": dosing.get("cycle_days"),
        "dosesPerCycle": dosing.get("doses_per_cycle"),
        "perKgMg": dosing.get("per_kg_mg"),
        "perM2Mg": dosing.get("per_m2_mg"),
        "indication": dosing.get("representative_indication"),
        "alternatives": dosing.get("alternatives") or [],
        "confidence": dosing.get("confidence"),
        "source": dosing.get("source"),
        "basis": basis,
    }


def _wap_configured() -> bool:
    """주성분 가중평균(WAP) 외부 API 키 설정 여부 (키 값·변수명은 응답에 노출하지 않음)."""
    try:
        from agents.scrapers import ingredient_wap
        return bool(ingredient_wap._config()[1])
    except Exception:
        return False


def _latest_row_by_code(code: str) -> dict:
    try:
        with db._connect() as conn:
            r = conn.execute(
                "SELECT insurance_code, product_name_kr, ingredient, dosage_strength FROM drug_latest "
                "WHERE insurance_code=?", (code,),
            ).fetchone()
        return dict(r) if r else {}
    except Exception:
        return {}


def _domestic_unit_price(inn: str, dot_date: str, ref: str = "", route: str | None = None) -> dict:
    """국내 상한금액(drug_prices as-of) 단위가. ref(보험코드) 있으면 그 제품 고정, 없으면 INN 매칭.

    INN 매칭: 정본 약제명 변형('Fluorouracil(bolus)'→'Fluorouracil', 'nab-Paclitaxel'→
    'paclitaxel(albumin-bound)') → drug_latest 영문 ingredient 접두 후보 → 동일성분·단일제·경로 우선.
    """
    from agents.regimen_export import pick_median_price, price_lookup_keys, rank_domestic_candidates, top_tier_candidates
    ref = (ref or "").strip()
    if ref and re.fullmatch(r"\d{6,}", ref):
        row = db.get_price_at_date(ref, dot_date)
        if row and row.get("max_price"):
            lt = _latest_row_by_code(ref)
            content = _total_content_mg(lt.get("ingredient"), lt.get("dosage_strength"),
                                        row.get("dosage_strength"), row.get("ingredient"))
            if content:
                price = row["max_price"]
                return {"available": True, "source": "domestic", "label": row.get("product_name_kr"),
                        "code": ref, "unit_price": price, "content_mg": content,
                        "price_per_mg": price / content, "priceDate": row.get("apply_date")}
    keys = []
    if not re.search(r"[A-Za-z]", inn):
        en = db.english_inn_from_kr(inn)
        if en:
            keys.append(en)
    keys += [k for k in price_lookup_keys(inn) if re.search(r"[A-Za-z]", k)]
    seen_any = False
    priced_any = False
    for key in keys:
        reps = rank_domestic_candidates(db.find_by_ingredient_strength(key, limit=40), key, route)
        seen_any = seen_any or bool(reps)
        # 같은 성분·단일제·경로 일치 후보 전체의 mg당 단가 중앙값 제품을 대표로(2026-12-10) — 이전: 가장 비싼 제품
        options: list[dict] = []
        for rep in top_tier_candidates(reps, key, route):
            row = db.get_price_at_date(rep.get("insurance_code") or "", dot_date)
            if not row:
                continue
            price = row.get("max_price")
            priced_any = priced_any or bool(price)
            # 함량: drug_latest rep(영문 ingredient·함량) 우선, 이력행 보조 (이력행 ingredient/strength 는 종종 비거나 'mL')
            content = _total_content_mg(rep.get("ingredient"), rep.get("dosage_strength"),
                                        row.get("dosage_strength"), row.get("ingredient"))
            if price and content:
                options.append({"available": True, "source": "domestic", "label": row.get("product_name_kr"),
                                "code": rep.get("insurance_code"), "unit_price": price, "content_mg": content,
                                "price_per_mg": price / content, "priceDate": row.get("apply_date")})
        picked = pick_median_price(options)
        if picked:
            return picked
        # 1순위 묶음에 가격이 없으면 예전처럼 나머지 후보를 차례로
        for rep in reps:
            row = db.get_price_at_date(rep.get("insurance_code") or "", dot_date)
            if not row:
                continue
            price = row.get("max_price")
            priced_any = priced_any or bool(price)
            content = _total_content_mg(rep.get("ingredient"), rep.get("dosage_strength"),
                                        row.get("dosage_strength"), row.get("ingredient"))
            if price and content:
                return {"available": True, "source": "domestic", "label": row.get("product_name_kr"),
                        "code": rep.get("insurance_code"), "unit_price": price, "content_mg": content,
                        "price_per_mg": price / content, "priceDate": row.get("apply_date")}
    if seen_any and priced_any:
        reason = "규격 함량 해석 실패(가격은 있음)"
    elif seen_any:
        reason = "해당 기준일 국내 상한금액 없음"
    else:
        reason = "국내 약가 매칭 없음"
    return {"available": False, "source": "domestic", "reason": reason}


def _onco_unit_price(inn: str, source: str, date: str, dot_date: str, ref: str = "",
                     route: str | None = None) -> dict:
    """약제(영문 INN) → as-of 단위가 + 단위함량mg + mg당 단가. 규격 다수면 mg당 최저 선택.

    ref 주어지면 그 규격(WAP main_ingredient_code / 브랜드 insurance_code) 고정.
    WAP 미연결·미제공 시 국내 상한금액으로 대체(fallback=True, note=사용자 문구).
    반환 {available, source, label, code, unit_price, content_mg, price_per_mg, period?, alternatives?}.
    """
    from agents.regimen_export import WAP_NOT_CONNECTED_NOTE, WAP_NO_DATA_NOTE
    inn = (inn or "").strip()
    if not inn:
        return {"available": False, "reason": "약제명 없음"}
    if source != "domestic":
        if not _wap_configured():
            dom = _domestic_unit_price(inn, dot_date, ref=ref, route=route)
            return {**dom, "requested_source": "weighted_avg", "fallback": True, "note": WAP_NOT_CONNECTED_NOTE}
        wap_pm = _onco_wap_unit_price(inn, date, ref, route=route)
        if wap_pm.get("available"):
            return wap_pm
        dom = _domestic_unit_price(inn, dot_date, ref=ref, route=route)
        return {**dom, "requested_source": "weighted_avg", "fallback": True, "note": WAP_NO_DATA_NOTE}
    return _domestic_unit_price(inn, dot_date, ref=ref, route=route)


def _onco_wap_unit_price(inn: str, date: str, ref: str = "", route: str | None = None) -> dict:
    """WAP(주성분 가중평균) 단위가. 키 설정 전제. 실패 사유는 사용자 문구로 정제."""
    from agents.regimen_export import friendly_price_reason
    source = "weighted_avg"
    # 한글 제품명(영문자 없음)이면 영문 INN 으로 변환 — 저장 레지멘의 한글 약제 가격조회 복구
    if not re.search(r"[A-Za-z]", inn):
        en = db.english_inn_from_kr(inn)
        if en:
            inn = en
    if ref and re.fullmatch(r"\d{6,}", ref):
        ref = ""                                    # 보험코드(브랜드) ref 는 WAP 코드가 아님
    from agents.regimen_export import filter_wap_results, price_lookup_keys
    from agents.scrapers import ingredient_wap
    last_reason = "가중평균 없음"
    # 별칭 순서대로(예: Fluorouracil(CI) → 5-fluorouracil → Fluorouracil). 코드(ref) 고정이면 그 규격만.
    for key in ([inn] if ref else price_lookup_keys(inn)):
        wap = ingredient_wap.lookup(date, code=ref) if ref else ingredient_wap.lookup(date, q=key)
        if not wap.get("available") or not wap.get("results"):
            last_reason = wap.get("reason") or last_reason
            continue
        # 같은 성분 단일제·투여경로 일치만 — 알부민결합형·복합제·점안제·경구/주사 혼입 제거(코드 고정 조회는 그대로)
        rows = wap["results"] if ref else filter_wap_results(wap["results"], key, route)
        cand = []
        for r in rows:
            price = r.get("weighted_avg_price")
            content = _total_content_mg(r.get("ingredient_name"))
            if price and content:
                cand.append({"code": r.get("main_ingredient_code"), "label": r.get("ingredient_name"),
                             "unit_price": price, "content_mg": content, "price_per_mg": price / content})
        if not cand:
            last_reason = "규격 함량 해석 실패" if rows else last_reason
            continue
        cand.sort(key=lambda x: x["price_per_mg"])   # 규격 중 mg당 최저(대형 vial) 우선 — 가격은 제품별이 아니라 주성분 규격별 가중평균
        return {"available": True, "source": source, "period": wap.get("period"),
                "alternatives": cand[:8], **cand[0]}
    return {"available": False, "reason": friendly_price_reason(last_reason)}


_COUNT_UNITS = {"정", "tab", "tablet", "캡슐", "cap", "capsule", "포", "환", "매", "vial", "바이알", "unit", "단위"}


def _label_dosing_to_row(inn: str) -> dict | None:
    """MFDS 허가사항 usage_text → dosing_resolver → 테이블 행 dosing(일 단위 cycle_days=1)."""
    from agents.dosing_resolver import resolve_dosing
    from agents.scrapers.kr_mfds_permit import has_permit_data, lookup_permit
    usage_text = ""
    try:
        permit = lookup_permit(inn, ingredient=inn, edi_code="")
        if has_permit_data(permit):       # 'miss'·'error' 모두 usage_text 없음 — error 는 캐시 미기록이라 다음 호출에 재시도
            usage_text = permit.get("usage_text") or ""
    except Exception:
        pass
    if not usage_text:
        return None
    use_llm = os.environ.get("REGIMEN_DOSING_LLM", "1") != "0"
    d = resolve_dosing(usage_text, cache_key=inn.strip().lower(), name=inn, db=db, use_llm=use_llm)
    if not d or not d.get("schedule"):
        return None
    if d.get("daily_dose_mg") is not None:
        return {"dose_value": round(d["daily_dose_mg"], 2), "unit": "mg", "per_cycle": 1.0,
                "cycle_days": 1, "cycle_label": None, "total_cycles": None, "dose_source": "mfds_label",
                "dose_days": "daily"}
    if d.get("daily_dose_units") is not None:
        return {"dose_value": d["daily_dose_units"], "unit": "정", "per_cycle": 1.0,
                "cycle_days": 1, "cycle_label": None, "total_cycles": None, "dose_source": "mfds_label",
                "dose_days": "daily"}
    return None


def _resolve_drug_dosing(inn: str, ingredient_display: str = "") -> dict:
    """단일 약제 추가 기본 dosing: 사용자저장 → 항암 레지멘DB → 허가사항 → 빈행.

    반환: 테이블 dosing 필드 + dose_source('saved'|'onco_db'|'mfds_label'|'none').
    """
    key = (inn or "").strip().lower()
    name = ingredient_display or inn
    # 1) 사용자 영구 저장
    u = db.get_user_dosing(key)
    if u:
        return {"ingredient": name, "dose_value": u.get("dose_value"), "unit": u.get("unit"),
                "dose_days": u.get("dose_days"), "per_cycle": u.get("per_cycle"),
                "cycle_days": u.get("cycle_days"), "cycle_label": u.get("cycle_label"),
                "total_cycles": u.get("total_cycles"), "route": u.get("route"), "dose_source": "saved"}
    # 2) 항암 레지멘 DB 대표
    o = db.onco_drug_default(inn)
    if o:
        return {"ingredient": name, "dose_value": o.get("dose_value"), "unit": o.get("unit"),
                "dose_days": o.get("dose_days"), "per_cycle": o.get("per_cycle"),
                "cycle_days": o.get("cycle_days"), "cycle_label": o.get("cycle_label"),
                "total_cycles": o.get("total_cycles"), "route": o.get("route"), "dose_source": "onco_db"}
    # 3) MFDS 허가사항
    lab = _label_dosing_to_row(inn)
    if lab:
        return {"ingredient": name, "route": None, **lab}
    # 4) 빈행
    return {"ingredient": name, "dose_value": None, "unit": "mg", "per_cycle": 1.0,
            "cycle_days": 1, "cycle_label": None, "total_cycles": None, "route": None,
            "dose_days": None, "dose_source": "none"}


@app.get("/api/regimen/drug-dosing")
@require_auth()
def regimen_drug_dosing():
    """단일 약제 추가 시 기본 dosing 행 반환 (저장→onco→허가→빈)."""
    inn = (request.args.get("inn") or "").strip()
    disp = (request.args.get("ingredient") or "").strip()
    if not inn:
        return jsonify({"error": "inn 필요", "code": "INVALID"}), 400
    return jsonify(_resolve_drug_dosing(inn, disp))


@app.post("/api/regimen/drug-dosing")
@require_auth()
def regimen_drug_dosing_save():
    """사용자 수정 dosing 영구 저장 (drug_key=lower INN). 다음 추가 시 자동 표출."""
    body = request.get_json(silent=True) or {}
    inn = (body.get("inn") or "").strip()
    if not inn:
        return jsonify({"error": "inn 필요", "code": "INVALID"}), 400
    rec = {k: body.get(k) for k in ("ingredient", "dose_value", "unit", "dose_days",
                                    "per_cycle", "cycle_days", "cycle_label", "total_cycles", "route")}
    db.save_user_dosing(inn, rec)
    return jsonify({"ok": True})


@app.get("/api/regimen/onco/search")
@require_auth()
def onco_search():
    """레지멘 검색 — 커스텀(내 레지멘) 우선 + 항암 정본 DB. 레지멘명·암종·약제 부분일치."""
    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify({"results": []})
    custom = db.search_custom_regimens(q)
    hits = db.search_onco_regimens(q)
    matched_inn = None
    # 정본 DB 는 영문 INN·한글 암종명만 갖는다. 한글 제품명(키트루다 등)은 국내 약가 품목명 → 영문 INN 으로 한 번 더 찾는다.
    if not hits and re.search(r"[가-힣]", q):
        try:
            matched_inn = db.english_inn_from_kr(q)
        except Exception:
            matched_inn = None
        if matched_inn:
            hits = db.search_onco_regimens(matched_inn)
    curated = [{**h, "source_kind": "onco", **({"matched_inn": matched_inn} if matched_inn else {})} for h in hits]
    return jsonify({"results": custom + curated})


@app.get("/api/regimen/onco/<int:ref>")
@require_auth()
def onco_get(ref: int):
    """레지멘 1건 + 약제 dosing rows."""
    reg = db.get_onco_regimen(ref)
    if not reg:
        return jsonify({"error": "not found"}), 404
    return jsonify(reg)


@app.post("/api/regimen/custom")
@require_auth()
def custom_regimen_save():
    """사용자 커스텀 레지멘 영구 저장(공유). Body: {name, cancer?, rows:[...]}."""
    owner = request.user["sub"]  # type: ignore[attr-defined]
    body = request.get_json(silent=True) or {}
    name = (body.get("name") or "").strip()
    rows = body.get("rows") or []
    if not name or not isinstance(rows, list) or not rows:
        return jsonify({"error": "name, rows 필요", "code": "INVALID"}), 400
    ref = db.save_custom_regimen(name, rows, owner_email=owner, cancer=(body.get("cancer") or ""))
    return jsonify({"ok": True, "ref": ref})


@app.get("/api/regimen/custom/<int:ref>")
@require_auth()
def custom_regimen_get(ref: int):
    """커스텀 레지멘 1건 + 약제 rows."""
    reg = db.get_custom_regimen(ref)
    if not reg:
        return jsonify({"error": "not found"}), 404
    return jsonify(reg)


@app.post("/api/regimen/onco/cost")
@require_auth()
def onco_cost():
    """항암 레지멘 환자별 용량(mg) + as-of 약가 → 사이클·코스·월·연 치료비.

    Body: {date, source:'weighted_avg'|'domestic', patient:{height,weight,age,sex,scr},
           drugs:[{ingredient, dose_value, unit, per_cycle, cycle_days, total_cycles, route, note, verify}]}
    """
    from agents.onco_dosing import compute_regimen_doses
    body = request.get_json(silent=True) or {}
    date = (body.get("date") or "").strip()
    source = body.get("source") or "weighted_avg"
    patient = body.get("patient") or {}
    drugs = body.get("drugs") or []
    if not date or not isinstance(drugs, list):
        return jsonify({"error": "date, drugs 필요", "code": "INVALID"}), 400
    dot_date = date.replace("-", ".")
    from agents.regimen_export import WAP_NOT_CONNECTED_NOTE, compute_drug_cost, sum_regimen_totals
    # 읽기 전용: 용량 계산 + as-of 약가 조회만 (save_user_dosing 등 DB 쓰기 없음)
    computed = compute_regimen_doses(drugs, patient)
    out_drugs = []
    costs = []
    any_fallback = False
    for d, raw in zip(computed["drugs"], drugs):
        row_source = raw.get("price_source") or source
        inn_for_price = raw.get("price_inn") or d.get("ingredient")
        pm = _onco_unit_price(inn_for_price, row_source, date, dot_date, ref=raw.get("price_ref") or "",
                              route=raw.get("route"))
        any_fallback = any_fallback or bool(pm.get("fallback"))
        res = compute_drug_cost(d, pm)
        costs.append(res["cost"])
        out_drugs.append({**d, "price": pm, "cost": res["cost"],
                          "missing_reason": res["missing_reason"], "course_reason": res["course_reason"]})
    totals = sum_regimen_totals(costs)
    wap_ok = _wap_configured()
    return jsonify({"metrics": computed["metrics"], "source": source, "asOfDate": date,
                    "drugs": out_drugs, "totals": totals,
                    "wapAvailable": wap_ok,
                    "priceNote": WAP_NOT_CONNECTED_NOTE if (any_fallback and not wap_ok) else None})


@app.post("/api/regimen/onco/export")
@require_auth()
def onco_export():
    """투약비용비교 전체를 수식 살아있는 xlsx 로 내보내기.

    Body: {date, source, patient, regimens:[{name, drugs:[{ingredient, dose_value, unit,
           per_cycle, cycle_days, total_cycles, dose_days, price_source?, price_ref?, price_inn?}]}]}
    """
    body = request.get_json(silent=True) or {}
    date = (body.get("date") or "").strip()
    source = body.get("source") or "weighted_avg"
    patient = body.get("patient") or {}
    regimens = body.get("regimens") or []
    if not date or not isinstance(regimens, list):
        return jsonify({"error": "date, regimens 필요", "code": "INVALID"}), 400
    dot_date = date.replace("-", ".")
    # 약제별 약가(단위가·함량) 재조회해 첨부 (수식 시트의 값 셀)
    for reg in regimens:
        for d in (reg.get("drugs") or []):
            inn = d.get("price_inn") or d.get("ingredient")
            pm = _onco_unit_price(inn, d.get("price_source") or source, date, dot_date,
                                  ref=d.get("price_ref") or "", route=d.get("route"))
            d["price"] = pm
    try:
        from agents.regimen_export import build_regimen_xlsx
        buf = build_regimen_xlsx(date, source, patient, regimens)
    except ImportError:
        return jsonify({"error": "openpyxl 미설치"}), 500
    from urllib.parse import quote
    fname = f"투약비용비교_{date}.xlsx"
    resp = send_file(buf, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                     as_attachment=True, download_name=fname)
    resp.headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(fname)}"
    return resp


@app.get("/api/regimen/wap")
@require_auth()
def regimen_wap():
    """주성분 가중평균가(WAP) 외부 API 프록시 — 검색(q) / 재가격(code).

    GET /api/regimen/wap?date=YYYY-MM-DD&q=<영문성분>   → 다수 규격 picklist
    GET /api/regimen/wap?date=YYYY-MM-DD&code=<주성분코드> → 단일 규격
    """
    date = (request.args.get("date") or "").strip()
    q = (request.args.get("q") or "").strip() or None
    code = (request.args.get("code") or "").strip() or None
    if not date or (not q and not code):
        return jsonify({"error": "date 와 q/code 중 하나 필요", "code": "INVALID"}), 400
    if not _wap_configured():
        from agents.regimen_export import WAP_NOT_CONNECTED_NOTE
        return jsonify({"available": False, "not_connected": True, "reason": WAP_NOT_CONNECTED_NOTE})
    from agents.regimen_export import friendly_price_reason
    from agents.scrapers import ingredient_wap
    res = ingredient_wap.lookup(date, q=q, code=code)
    if not res.get("available"):
        res = {**res, "reason": friendly_price_reason(res.get("reason"))}
    return jsonify(res)


@app.get("/api/regimen/price-sources")
@require_auth()
def regimen_price_sources():
    """가격 소스 사용 가능 여부 — 프론트 기본 소스/안내 문구 결정용 (키·변수명 비노출)."""
    from agents.regimen_export import WAP_NOT_CONNECTED_NOTE
    ok = _wap_configured()
    return jsonify({
        "domestic": {"available": True},
        "weighted_avg": {"available": ok, "note": None if ok else WAP_NOT_CONNECTED_NOTE},
        "default": "weighted_avg" if ok else "domestic",
    })


@app.get("/api/regimen/drug-search")
@require_auth()
def regimen_drug_search():
    """약제 추가용 국내 등재품 검색 — 한글 제품명(키트루다) · 영문 INN(pembrolizumab) 모두. 읽기 전용."""
    q = (request.args.get("q") or "").strip()
    if len(q) < 2:
        return jsonify({"results": []})
    try:
        rows = db.search_regimen_drugs(q, limit=25)
    except Exception as e:
        logger.warning("[regimen] drug-search %s 실패: %s", q, e)
        return jsonify({"error": "검색 실패", "code": "SEARCH_FAILED"}), 500
    return jsonify({"results": rows})


@app.post("/api/regimen/price-as-of")
@require_auth()
def regimen_price_as_of():
    """기준일(as-of) 기준 약제별 가격·치료비 배치 산출.

    Body: {date:'YYYY-MM-DD', items:[
            {source:'domestic', insuranceCode, normalizedName, productName?, ingredient?, codes?} |
            {source:'weighted_avg', mainIngredientCode, ingredientName?}
          ]}
    각 item → {price, priceDate, dailyCost, monthlyCost, yearlyCost, name, ingredient,
               source, available, isRsa}. 순서 보존.
    """
    from concurrent.futures import ThreadPoolExecutor
    from agents.scrapers import ingredient_wap

    body = request.get_json(silent=True) or {}
    date = (body.get("date") or "").strip()
    items = body.get("items") or []
    if not date or not isinstance(items, list):
        return jsonify({"error": "date, items 필요", "code": "INVALID"}), 400
    dot_date = date.replace("-", ".")  # drug_prices.apply_date 포맷
    items = items[:40]

    from agents.dosing_resolver import resolve_dosing
    from agents.scrapers.kr_mfds_permit import has_permit_data, lookup_permit
    use_llm = os.environ.get("REGIMEN_DOSING_LLM", "1") != "0"

    def _resolve_cost(*, cache_key, name, ingredient, edi, price, strength_text,
                      override=None, norm_for_enrich="", codes=None):
        """허가사항 용법용량 → dosing → 치료비. 반환 (cost, dosing, is_rsa)."""
        if price is None:
            return {"daily": None, "monthly": None, "annual": None, "basis": ""}, None, None
        # 1) MFDS 허가사항 usage_text (권위 소스)
        usage_text = ""
        try:
            permit = lookup_permit(name or "", ingredient=ingredient or "", edi_code=edi or "")
            if has_permit_data(permit):   # 'miss'·'error' 모두 usage_text 없음
                usage_text = permit.get("usage_text") or ""
        except Exception as e:
            logger.debug("[price-as-of] permit %s 실패: %s", name, e)
        # 2) dosing 해석 (캐시-DB-first)
        dosing = None
        try:
            dosing = resolve_dosing(usage_text, cache_key=cache_key or (norm_for_enrich or name),
                                    name=name or "", db=db, use_llm=use_llm)
        except Exception as e:
            logger.warning("[price-as-of] resolve_dosing %s 실패: %s", cache_key, e)
        ov = _normalize_dose_override(override)
        unit_strength_mg = _total_content_mg(strength_text, ingredient)
        cost = _dosing_to_cost(ov or dosing, float(price), unit_strength_mg)
        is_rsa = None
        # 3) fallback: 허가사항 dosing 으로 산출 실패 + override 없음 → enrichment(Perplexity)
        if cost.get("daily") is None and not ov and norm_for_enrich:
            try:
                r = _enrichment_agent.get(
                    norm_for_enrich, representative_code=edi or "", insurance_codes=codes or [],
                    product_name=name or "", ingredient=ingredient or "", current_price=float(price),
                )
                tc = r.get("treatment_cost") or {}
                if tc.get("daily") is not None:
                    cost = {"daily": tc.get("daily"), "monthly": tc.get("monthly"),
                            "annual": tc.get("annual"), "basis": "enrichment(보조)"}
                is_rsa = r.get("is_rsa")
            except Exception as e:
                logger.debug("[price-as-of] enrich fallback %s 실패: %s", norm_for_enrich, e)
        if dosing and ov:
            dosing = {**dosing, "source": "manual"}
        return cost, (ov and {**(dosing or {}), **ov, "source": "manual"}) or dosing, is_rsa

    def _one(item: dict) -> dict:
        source = item.get("source") or "domestic"
        override = item.get("doseOverride")
        if source == "weighted_avg":
            code = (item.get("mainIngredientCode") or "").strip()
            wap = ingredient_wap.lookup(date, code=code)
            if not wap.get("available") or not wap.get("results"):
                return {"source": source, "available": False,
                        "reason": wap.get("reason") or "가중평균 데이터 없음",
                        "price": None, "dailyCost": None, "monthlyCost": None, "yearlyCost": None}
            row = wap["results"][0]
            price = row.get("weighted_avg_price")
            ingredient_name = row.get("ingredient_name") or item.get("ingredientName") or ""
            rep = _wap_pick_representative(ingredient_name)
            name = ingredient_name
            cost, dosing, is_rsa = {"daily": None, "monthly": None, "annual": None, "basis": ""}, None, None
            if rep:
                norm = _normalize_brand(rep.get("product_name_kr") or "")
                cost, dosing, is_rsa = _resolve_cost(
                    cache_key=code, name=rep.get("product_name_kr") or "",
                    ingredient=rep.get("ingredient") or "", edi=rep.get("insurance_code") or "",
                    price=price, strength_text=rep.get("dosage_strength") or rep.get("ingredient") or ingredient_name,
                    override=override, norm_for_enrich=norm,
                )
                # WAP 소스 정합: 표시 이름은 WAP 규격(ingredient_name). 브랜드 대표제품은 용법/함량 보조로만.
            return {
                "source": source, "available": True,
                "price": price, "priceDate": wap.get("period"),
                "dailyCost": cost.get("daily"), "monthlyCost": cost.get("monthly"),
                "yearlyCost": cost.get("annual"),
                "name": name, "ingredient": ingredient_name,
                "mainIngredientCode": code, "isRsa": is_rsa,
                "fallbackPrevious": wap.get("fallback_previous"),
                "doseInfo": _dose_info(dosing, cost.get("basis", "")),
            }
        # domestic
        ins = (item.get("insuranceCode") or "").strip()
        norm = (item.get("normalizedName") or "").strip()
        row = db.get_price_at_date(ins, dot_date)
        if not row:
            return {"source": source, "available": False,
                    "reason": "해당 시점 약가 없음", "price": None,
                    "dailyCost": None, "monthlyCost": None, "yearlyCost": None}
        price = row.get("max_price")
        cost, dosing, is_rsa = _resolve_cost(
            cache_key=norm or ins, name=item.get("productName") or row.get("product_name_kr") or "",
            ingredient=item.get("ingredient") or row.get("ingredient") or "", edi=ins,
            price=price, strength_text=row.get("dosage_strength") or row.get("ingredient") or "",
            override=override, norm_for_enrich=norm, codes=item.get("codes"),
        )
        return {
            "source": source, "available": True,
            "price": price, "priceDate": row.get("apply_date"),
            "dailyCost": cost.get("daily"), "monthlyCost": cost.get("monthly"),
            "yearlyCost": cost.get("annual"),
            "name": item.get("name") or row.get("product_name_kr"),
            "ingredient": row.get("ingredient"),
            "insuranceCode": ins, "isRsa": is_rsa,
            "doseInfo": _dose_info(dosing, cost.get("basis", "")),
        }

    with ThreadPoolExecutor(max_workers=6) as ex:
        results = list(ex.map(_one, items))
    return jsonify({"results": results, "asOfDate": date})


@app.get("/api/mail-subscriptions")
@require_auth()
def mail_sub_list():
    owner = request.user["sub"]  # type: ignore[attr-defined]
    try:
        with db._connect() as conn:
            rows = conn.execute(
                f"SELECT {_MAIL_SUB_COLS} FROM mail_subscription WHERE owner_email=? ORDER BY created_at DESC",
                (owner,),
            ).fetchall()
        return jsonify({
            "items": [_mail_sub_row_to_dict(r) for r in rows],
            "smtp_configured": _mail_smtp_configured(),
        })
    except Exception as e:
        logger.error("mail_sub_list 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.post("/api/mail-subscriptions")
@require_auth()
def mail_sub_create():
    owner = request.user["sub"]  # type: ignore[attr-defined]
    body = request.get_json(silent=True) or {}
    required = ("name", "keywords", "schedule", "time", "emails")
    for k in required:
        if k not in body:
            return jsonify({"error": f"{k} required", "code": "INVALID"}), 400
    result = _coerce_mail_sub_input(body)
    if isinstance(result, tuple):
        _, msg = result
        return jsonify({"error": msg, "code": "INVALID"}), 400
    fields = result
    from agents.daily_mailing.scope_validation import validate_scope
    errors, warnings = validate_scope(_mail_scope_for_validation(body), _known_mail_brands())
    if errors:
        return jsonify({"error": errors[0], "code": "INVALID"}), 400
    fields = _with_default_sources(fields)
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    fields["owner_email"] = owner
    fields.setdefault("active", 1)
    fields.setdefault("week_day", None)
    fields["created_at"] = now
    fields["updated_at"] = now
    try:
        with db._connect() as conn:
            cols = ", ".join(fields.keys())
            placeholders = ", ".join("?" for _ in fields)
            cur = conn.execute(
                f"INSERT INTO mail_subscription ({cols}) VALUES ({placeholders})",
                list(fields.values()),
            )
            conn.commit()
            row = conn.execute(
                f"SELECT {_MAIL_SUB_COLS} FROM mail_subscription WHERE id=?", (cur.lastrowid,),
            ).fetchone()
        return jsonify({"item": _mail_sub_row_to_dict(row), "warnings": warnings}), 201
    except Exception as e:
        logger.error("mail_sub_create 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.patch("/api/mail-subscriptions/<int:item_id>")
@require_auth()
def mail_sub_update(item_id: int):
    owner = request.user["sub"]  # type: ignore[attr-defined]
    body = request.get_json(silent=True) or {}
    result = _coerce_mail_sub_input(body)
    if isinstance(result, tuple):
        _, msg = result
        return jsonify({"error": msg, "code": "INVALID"}), 400
    fields = result
    if not fields:
        return jsonify({"error": "변경할 필드 없음", "code": "INVALID"}), 400
    warnings: list[str] = []
    if set(_MAIL_SCOPE_BODY_KEYS) & set(body):
        from agents.daily_mailing.scope_validation import validate_scope
        with db._connect() as conn:
            current = conn.execute(f"SELECT {_MAIL_SUB_COLS} FROM mail_subscription WHERE id=? AND owner_email=?",
                                   (item_id, owner)).fetchone()
        if current is None:
            return jsonify({"error": "not found", "code": "NOT_FOUND"}), 404
        errors, warnings = validate_scope(
            _mail_scope_for_validation(body, _mail_sub_row_to_dict(current)), _known_mail_brands())
        if errors:
            return jsonify({"error": errors[0], "code": "INVALID"}), 400
    from datetime import datetime, timezone
    fields["updated_at"] = datetime.now(timezone.utc).isoformat()
    set_clause = ", ".join(f"{k} = ?" for k in fields.keys())
    params = list(fields.values()) + [item_id, owner]
    try:
        with db._connect() as conn:
            res = conn.execute(
                f"UPDATE mail_subscription SET {set_clause} WHERE id = ? AND owner_email = ?",
                params,
            )
            if res.rowcount == 0:
                return jsonify({"error": "not found", "code": "NOT_FOUND"}), 404
            conn.commit()
            row = conn.execute(
                f"SELECT {_MAIL_SUB_COLS} FROM mail_subscription WHERE id=?", (item_id,),
            ).fetchone()
        return jsonify({"item": _mail_sub_row_to_dict(row), "warnings": warnings})
    except Exception as e:
        logger.error("mail_sub_update 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.delete("/api/mail-subscriptions/<int:item_id>")
@require_auth()
def mail_sub_delete(item_id: int):
    owner = request.user["sub"]  # type: ignore[attr-defined]
    try:
        with db._connect() as conn:
            res = conn.execute(
                "DELETE FROM mail_subscription WHERE id = ? AND owner_email = ?",
                (item_id, owner),
            )
            if res.rowcount == 0:
                return jsonify({"error": "not found", "code": "NOT_FOUND"}), 404
            conn.commit()
        return jsonify({"ok": True})
    except Exception as e:
        logger.error("mail_sub_delete 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/mailing/preview")
def mail_preview():
    """Daily Mailing 프리뷰 — 실데이터로 렌더된 HTML 반환.

    NOTE(retire 후보): 구 daily-monitoring digest 렌더러. daily-mailing 페이지는
    /test-send(최근 헤르메스 브리프)로 이전되어 이 엔드포인트를 더 이상 사용하지 않는다.

    Query:
      - name: 구독 이름 (default "Daily Dossier")
      - keywords: 콤마 구분
      - media: 콤마 구분
      - format: "html" (default) → text/html, "json" → {subject, html, text}
    """
    name = (request.args.get("name") or "Daily Dossier").strip()
    keywords = [s for s in (request.args.get("keywords") or "").split(",") if s.strip()]
    media = [s for s in (request.args.get("media") or "").split(",") if s.strip()]
    fmt = request.args.get("format", "html")
    dashboard_url = request.host_url.rstrip("/").replace(":5001", ":3000")
    try:
        subject, body_html, body_text = _mail_render_digest(
            name=name, dashboard_url=dashboard_url, keywords=keywords, media=media,
        )
        if fmt == "json":
            return jsonify({"subject": subject, "html": body_html, "text": body_text})
        from flask import Response
        return Response(body_html, mimetype="text/html")
    except Exception as e:
        logger.error("mail preview 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.post("/api/mail-subscriptions/<int:item_id>/preview")
@require_auth()
def mail_sub_preview(item_id: int):
    """저장된 구독에 대한 프리뷰 JSON ({subject, html, text}).

    NOTE(retire 후보): 구 daily-monitoring digest 렌더러. daily-mailing 페이지는
    /test-send(최근 헤르메스 브리프)로 이전되어 이 엔드포인트를 더 이상 사용하지 않는다.
    """
    owner = request.user["sub"]  # type: ignore[attr-defined]
    try:
        with db._connect() as conn:
            row = conn.execute(
                f"SELECT {_MAIL_SUB_COLS} FROM mail_subscription WHERE id=? AND owner_email=?",
                (item_id, owner),
            ).fetchone()
        if row is None:
            return jsonify({"error": "not found", "code": "NOT_FOUND"}), 404
        item = _mail_sub_row_to_dict(row)
        dashboard_url = request.host_url.rstrip("/").replace(":5001", ":3000")
        subject, body_html, body_text = _mail_render_digest(
            name=item["name"], dashboard_url=dashboard_url,
            keywords=item["keywords"], media=item["media"],
            scope={
                "brands": item["brands"], "companies": item["companies"],
                "policy_topics": item["policy_topics"], "disease_areas": item["disease_areas"],
                "custom_sources": item["custom_sources"],
            },
        )
        return jsonify({"subject": subject, "html": body_html, "text": body_text})
    except Exception as e:
        logger.error("mail sub preview 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/admin/daily-mailing/kanban")
@require_auth(role="admin")
def daily_mailing_admin_kanban():
    """Admin 전용 운영 칸반. 기사별 approve가 아니라 누적 이력/품질 상태를 보여준다."""
    if _daily_mailing_admin_kanban is None:
        return jsonify({"error": "daily_mailing 모듈 미탑재(origin/main 커밋 누락)", "runs": []}), 503
    try:
        limit_runs = min(int(request.args.get("limitRuns", 20)), 100)
        # 읽기 전용 — 만료 행 purge(DELETE)는 scheduler.daily_mailing_health_job(매일 09:30)의 일이다.
        # (단방향 원칙: 대쉬보드는 DB 만 읽는다. 이전엔 GET 이 DELETE 하고 스모크만 X-MA-Smoke 로 건너뛰었다.)
        return jsonify(_daily_mailing_admin_kanban(limit_runs=limit_runs, purge=False))
    except Exception as e:
        logger.error("daily_mailing_admin_kanban 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


def _dm_run_brief(run: dict | None) -> dict:
    run = run or {}
    return {k: run.get(k) for k in ("run_id", "delivery_status", "approval_status", "sent_at",
                                     "delivery_error", "approved_by", "approved_at")}


@app.post("/api/admin/daily-mailing/runs/<run_id>/approve")
@require_auth(role="admin")
def daily_mailing_run_approve(run_id: str):
    from agents.daily_mailing import dispatch as _dm_dispatch
    try:
        run = _dm_dispatch.approve_run(run_id, approver=request.user["sub"],  # type: ignore[attr-defined]
                                       deps=_dm_dispatch.DispatchDeps.production())
        return jsonify({"ok": True, "run": _dm_run_brief(run)})
    except LookupError:
        return jsonify({"error": "not found", "code": "NOT_FOUND"}), 404
    except _dm_dispatch.ApprovalError as e:
        return jsonify({"error": str(e), "code": "INVALID_STATE"}), 409
    except Exception as e:
        logger.error("daily_mailing approve 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.post("/api/admin/daily-mailing/runs/<run_id>/reject")
@require_auth(role="admin")
def daily_mailing_run_reject(run_id: str):
    from agents.daily_mailing import dispatch as _dm_dispatch
    try:
        run = _dm_dispatch.reject_run(run_id, approver=request.user["sub"],  # type: ignore[attr-defined]
                                      deps=_dm_dispatch.DispatchDeps.production())
        return jsonify({"ok": True, "run": _dm_run_brief(run)})
    except LookupError:
        return jsonify({"error": "not found", "code": "NOT_FOUND"}), 404
    except _dm_dispatch.ApprovalError as e:
        return jsonify({"error": str(e), "code": "INVALID_STATE"}), 409
    except Exception as e:
        logger.error("daily_mailing reject 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/admin/daily-mailing/runs/<run_id>/preview")
@require_auth(role="admin")
def daily_mailing_run_preview(run_id: str):
    """메일 미리보기 — DB 의 email_html 만 읽는다 (칸반과 같은 storage 기본 DB, 엔진/Gmail 의존성 생성 없음)."""
    try:
        from agents.daily_mailing import run_store as _dm_run_store
        from agents.daily_mailing import storage as _dm_storage
        run = _dm_run_store.get_run(run_id, db_path=_dm_storage.DEFAULT_DB_PATH)
        if run is None or not run.get("email_html"):
            return jsonify({"error": "not found", "code": "NOT_FOUND"}), 404
        return jsonify({"subject": run.get("email_subject") or "", "html": run["email_html"],
                        "delivery_status": run.get("delivery_status")})
    except Exception as e:
        logger.error("daily_mailing preview 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/admin/daily-mailing/health")
@require_auth(role="admin")
def daily_mailing_health():
    from agents.daily_mailing import dispatch as _dm_dispatch
    try:
        return jsonify(_dm_dispatch.health_check(_dm_dispatch.DispatchDeps.production()))
    except Exception as e:
        logger.error("daily_mailing health 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


# ──────────────────────────────────────────────────────────────────────────────
# 에이전트 팀 — 작업 원장 (설계: docs/superpowers/specs/2026-09-30-agent-team-full-service-design.md)
#   /api/agent/*  : VPS 디스패처(role='agent') 전용. 원장은 API 로만 수정한다(DB 직접 쓰기 금지).
#   /api/admin/agent-tasks : 운영 원장 화면(admin). 계약은 frontend/src/api/agentTasks.ts 와 맞춘다.
# ──────────────────────────────────────────────────────────────────────────────
from agents.agent_tasks import owner as _agent_owner  # noqa: E402
from agents.agent_tasks import policy as _agent_policy  # noqa: E402
from agents.agent_tasks import runbooks as _agent_runbooks  # noqa: E402
from agents.agent_tasks import store as _agent_store  # noqa: E402

# 모듈 변수로 둔다: 테스트가 임시 DB 로 바꿔치기한다. 엔드포인트는 호출 시점에 읽는다.
_AGENT_TASK_DB_PATH = _agent_store.DEFAULT_DB_PATH
# 선점 시 자동 분류 대상: 프로덕션 신호(signals.py)가 만든 ops_incident 는 new 로 생기고 아무도 triaged 로
# 옮기지 않는다. P1 은 LLM 이 없으므로 결정적 런북 힌트를 가진 ops_incident 만 디스패처가 스스로 분류한다.
_AGENT_AUTO_TRIAGE_KINDS = ("ops_incident",)


def _agent_multi_arg(name: str, allowed: tuple[str, ...]):
    """?name=a,b 와 ?name=a&name=b 를 같은 필터로 합친다(빈 문자열은 "필터 없음"). 모르는 값은 400.

    (values, None) 또는 (None, error_response). status 와 kind 가 같은 규칙을 쓴다 — 오타가 200 빈 목록이면
    디스패처가 조용히 아무 일도 안 한다.
    """
    values = tuple(dict.fromkeys(v.strip() for raw in request.args.getlist(name)
                                 for v in raw.split(",") if v.strip()))
    unknown = [v for v in values if v not in allowed]
    if unknown:
        return None, (jsonify({"error": f"알 수 없는 {name}: {unknown}", "code": "INVALID"}), 400)
    return values, None


def _agent_statuses_arg(default: tuple[str, ...]):
    values, err = _agent_multi_arg("status", _agent_store.STATUSES)
    return (values or default), err


# 담당(owner) 라우팅 — agents/agent_tasks/owner.py, docs/ops/OWNERSHIP.md. 역할별 선점 가능 담당: agent=server·hermes,
# price_agent=aside(최소 권한 — 조회·선점·회신만, 런북 실행 불가), admin=전부.
_AGENT_TASK_ROLES = ("agent", "price_agent")


def _agent_owners_arg(role: str | None):
    """?owner=a,b → (owners, None) | (None, error). price_agent 는 aside 로 고정(다른 담당 요청은 403)."""
    owners, err = _agent_multi_arg("owner", _agent_owner.OWNERS)
    if err:
        return None, err
    if role == "price_agent":
        if owners and set(owners) != {"aside"}:
            return None, (jsonify({"error": "price_agent 는 owner=aside 과제만 조회한다",
                                   "code": "AUTH_FORBIDDEN"}), 403)
        owners = ("aside",)
    return owners, None


def _agent_owner_mismatch(task: dict, role: str | None):
    """이 역할이 맡을 수 없는 담당의 과제 → 409 OWNER_MISMATCH (없으면 None).

    409 인 이유: 구버전 디스패처(owner 필터 없음)는 409 를 '선점 실패' 로 보고 다음 과제로 넘어간다 —
    Hermes 가 Aside 몫을 집어 blocked 로 만드는 충돌을 서버가 막는다.
    """
    owner = _agent_owner.task_owner(task)
    if _agent_owner.role_may_handle(role, owner):
        return None
    return jsonify({"error": f"이 과제의 담당은 {owner} — {role} 는 다루지 않는다", "code": "OWNER_MISMATCH",
                    "owner": owner}), 409


def _agent_stale_claim(task: dict, actor: str, role: str | None):
    """선점자가 아닌 호출자의 런북 실행·회신을 막는다 → 409 STALE_CLAIM (없으면 None).

    되돌리기(→triaged)가 claimed_by 를 비우므로 status 만 보면 A 가 선점한 뒤 운영자가 되돌리고 B 가
    다시 선점한 과제를 A 가 실행·종료할 수 있다(런북 이중 실행 + 비소유자 종료). claimed_by 가 비어
    있으면(선점 전) 상태 기계가 판단한다.
    예외: admin 토큰은 운영 개입용(되돌리기·강제 종료·blocked) 이라 남의 선점도 만진다 — VPS_SETUP §6.
    """
    owner = task.get("claimed_by")
    if role == "admin" or not owner or owner == actor:
        return None
    return jsonify({"error": f"이 과제는 {owner} 가 선점했다 — {actor} 의 선점은 무효(되돌리기 후 재선점됨)",
                    "code": "STALE_CLAIM", "claimed_by": owner}), 409


@app.get("/api/agent/tasks")
@require_auth(role=_AGENT_TASK_ROLES)
def agent_tasks_list():
    statuses, err = _agent_statuses_arg(_agent_store.OPEN_STATUSES)
    if err:
        return err
    # kind=a,b : 디스패처가 처리할 수 있는 종류만 받는다(P1 은 ops_incident). 없으면 전 종류.
    kinds, err = _agent_multi_arg("kind", _agent_store.KINDS)
    if err:
        return err
    # owner=hermes|server|aside : 담당별 큐. Hermes 디스패처는 owner=hermes(기본), Aside 루틴은 owner=aside.
    owners, err = _agent_owners_arg(request.user.get("role"))  # type: ignore[attr-defined]
    if err:
        return err
    limit = max(1, min(request.args.get("limit", default=50, type=int) or 50, 200))
    try:
        tasks = _agent_store.list_tasks(db_path=_AGENT_TASK_DB_PATH, statuses=statuses, kinds=kinds or None,
                                        limit=limit, owners=owners or None)
        return jsonify({"tasks": tasks, "policy": _agent_policy.get_policy(db_path=_AGENT_TASK_DB_PATH)})
    except Exception as e:
        logger.error("agent_tasks_list 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.post("/api/agent/tasks/<int:task_id>/claim")
@require_auth(role=_AGENT_TASK_ROLES)
def agent_task_claim(task_id: int):
    actor = request.user["sub"]  # type: ignore[attr-defined]
    allowed, reason = _agent_policy.spend_check(db_path=_AGENT_TASK_DB_PATH)
    if not allowed:
        return jsonify({"claimed": False, "reason": reason, "code": "POLICY_BLOCKED"}), 423
    task = _agent_store.get_task(task_id, db_path=_AGENT_TASK_DB_PATH)
    if task is None:
        return jsonify({"claimed": False, "error": "not found", "code": "NOT_FOUND"}), 404
    mismatch = _agent_owner_mismatch(task, request.user.get("role"))  # type: ignore[attr-defined]
    if mismatch is not None:
        return mismatch
    if task["status"] == "new" and task["kind"] in _AGENT_AUTO_TRIAGE_KINDS:
        # 단일 트랜잭션 조건부 UPDATE(WHERE status='new') — 동시 claim 이 와도 하나만 분류하고 이벤트도
        # 한 번만 남는다. False(다른 실행이 먼저 분류·선점)면 아래 선점에서 판가름 난다.
        _agent_store.triage_task(task_id, actor=actor, db_path=_AGENT_TASK_DB_PATH,
                                 detail=f"{task['kind']} — 디스패처 자동 분류")
    outcome = _agent_store.claim_task(task_id, actor=actor, db_path=_AGENT_TASK_DB_PATH)
    if outcome == "exhausted":
        # 설계 §5: 재시도 2회까지 — store 가 조건부 UPDATE 1회로 blocked 로 넘겼다(사람 확인)
        return jsonify({"claimed": False, "code": "NOT_CLAIMABLE", "reason": "attempts_exhausted"}), 409
    if outcome != "claimed":
        return jsonify({"claimed": False, "code": "NOT_CLAIMABLE"}), 409
    claimed = _agent_store.get_task(task_id, db_path=_AGENT_TASK_DB_PATH)
    return jsonify({"claimed": True, "task": _agent_owner.annotate([claimed])[0] if claimed else claimed})


@app.post("/api/agent/tasks/<int:task_id>/runbook")
@require_auth(role="agent")
def agent_task_runbook(task_id: int):
    actor = request.user["sub"]  # type: ignore[attr-defined]
    name = str((request.get_json(silent=True) or {}).get("name") or "")
    task = _agent_store.get_task(task_id, db_path=_AGENT_TASK_DB_PATH)
    if task is None:
        return jsonify({"error": "not found", "code": "NOT_FOUND"}), 404
    if name not in _agent_runbooks.list_runbooks():
        return jsonify({"error": f"알 수 없는 런북: {name}", "code": "INVALID"}), 400
    if task["status"] != "in_progress":
        # 선점 없이 런북을 돌리면 일일 예산 판정(spend_check)을 우회한다
        return jsonify({"error": f"선점된(in_progress) 과제만 런북을 실행한다: {task['status']}",
                        "code": "NOT_CLAIMED"}), 409
    stale = _agent_stale_claim(task, actor, request.user.get("role"))  # type: ignore[attr-defined]
    if stale is not None:
        return stale
    _agent_store.add_event(task_id, actor=actor, event="runbook_started", detail=name,
                           db_path=_AGENT_TASK_DB_PATH)
    result = _agent_runbooks.run(name)
    _agent_store.add_event(task_id, actor=actor,
                           event="runbook_ok" if result.get("ok") else "runbook_failed",
                           detail=str(result.get("summary") or "")[:2000], db_path=_AGENT_TASK_DB_PATH)
    return jsonify({"result": result})


@app.post("/api/agent/tasks/<int:task_id>/resolve")
@require_auth(role=_AGENT_TASK_ROLES)
def agent_task_resolve(task_id: int):
    actor = request.user["sub"]  # type: ignore[attr-defined]
    body = request.get_json(silent=True) or {}
    status = body.get("status") or "closed"
    if status not in ("closed", "blocked", "rejected", "triaged"):
        return jsonify({"error": "status must be closed|blocked|rejected|triaged", "code": "INVALID"}), 400
    task = _agent_store.get_task(task_id, db_path=_AGENT_TASK_DB_PATH)
    if task is None:
        return jsonify({"error": "not found", "code": "NOT_FOUND"}), 404
    mismatch = _agent_owner_mismatch(task, request.user.get("role"))  # type: ignore[attr-defined]
    if mismatch is not None:
        return mismatch
    stale = _agent_stale_claim(task, actor, request.user.get("role"))  # type: ignore[attr-defined]
    if stale is not None:
        return stale
    try:
        task = _agent_store.update_task(task_id, actor=actor, db_path=_AGENT_TASK_DB_PATH,
                                        status=status, resolution=str(body.get("resolution") or "")[:2000])
        return jsonify({"task": task})
    except _agent_store.AgentTaskError as e:
        return jsonify({"error": str(e), "code": "INVALID_STATE"}), 409


@app.get("/api/admin/agent-tasks")
@require_auth(role="admin")
def admin_agent_tasks():
    # 기본은 전 상태: blocked(사람 확인 필요)·deployed 도 운영 원장 화면이 봐야 한다
    statuses, err = _agent_statuses_arg(_agent_store.STATUSES)
    if err:
        return err
    owners, err = _agent_owners_arg("admin")
    if err:
        return err
    try:
        return jsonify({
            # 최근 갱신순: 200건이 넘어도 방금 난 사고가 첫 페이지에 보인다 (디스패처 목록은 우선순위순 유지)
            # 각 과제에 owner(server|aside|hermes) 가 붙는다. ?owner= 로 좁힐 수 있다(화면은 전체를 받아 클라이언트에서 칩 필터).
            "tasks": _agent_store.list_tasks(db_path=_AGENT_TASK_DB_PATH, statuses=statuses, limit=200,
                                             order="recent", owners=owners or None),
            "owners": list(_agent_owner.OWNERS),
            "policy": _agent_policy.get_policy(db_path=_AGENT_TASK_DB_PATH),
            "runbooks": _agent_runbooks.list_runbooks(),
            "activity": _agent_store.dispatcher_activity(db_path=_AGENT_TASK_DB_PATH),
        })
    except Exception as e:
        logger.error("admin_agent_tasks 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/admin/agent-tasks/<int:task_id>")
@require_auth(role="admin")
def admin_agent_task_detail(task_id: int):
    task = _agent_store.get_task(task_id, db_path=_AGENT_TASK_DB_PATH)
    if task is None:
        return jsonify({"error": "not found", "code": "NOT_FOUND"}), 404
    return jsonify({"task": _agent_owner.annotate([task])[0],
                    "events": _agent_store.list_events(task_id, db_path=_AGENT_TASK_DB_PATH)})


@app.post("/api/admin/agent-policy")
@require_auth(role="admin")
def admin_agent_policy():
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return jsonify({"error": "body must be an object", "code": "INVALID"}), 400
    actor = request.user["sub"]  # type: ignore[attr-defined]
    try:
        return jsonify({"policy": _agent_policy.set_policy(body, actor=actor, db_path=_AGENT_TASK_DB_PATH)})
    except Exception as e:
        logger.error("admin_agent_policy 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.post("/api/mail-subscriptions/<int:item_id>/test-send")
@require_auth()
def mail_sub_test_send(item_id: int):
    """최근 발송 보기 — 이 구독으로 헤르메스가 실제 작성한 최신 브리프를 반환.

    과거에는 구 daily-monitoring digest(_mail_render_digest)를 렌더해 실제 발송물과
    다른 내용을 보여줬다. 이제 daily_mailing_run 의 최신 산출물(html_path 파일 우선,
    없으면 draft_items 재렌더)을 반환한다. 발송 이력이 없으면 mode='none'.
    """
    owner = request.user["sub"]  # type: ignore[attr-defined]
    try:
        with db._connect() as conn:
            row = conn.execute(
                f"SELECT {_MAIL_SUB_COLS} FROM mail_subscription WHERE id=? AND owner_email=?",
                (item_id, owner),
            ).fetchone()
        if row is None:
            return jsonify({"error": "not found", "code": "NOT_FOUND"}), 404
        item = _mail_sub_row_to_dict(row)
        no_history = {
            "ok": True,
            "mode": "none",
            "sent": False,
            "recipients": item["emails"],
            "message": "아직 생성된 브리핑이 없습니다 — 구독 발송 시각이 되면 서버가 생성합니다.",
        }
        try:
            from agents.daily_mailing.storage import load_latest_run_for_subscription
        except Exception:  # 모듈 미탑재 배포 방어 (kanban 임포트와 동일 케이스)
            return jsonify(no_history)
        run = load_latest_run_for_subscription(item_id, owner)
        if run is not None and run.get("subscription_id") != item_id:
            run = None  # 다른 구독의 run 으로 폴백하지 않는다
        if run is None:
            return jsonify(no_history)
        body_html = run.get("email_html") or None
        html_path = run.get("html_path")
        if body_html is None and html_path:
            try:
                from pathlib import Path as _Path
                p = _Path(html_path)
                if p.is_file():
                    body_html = p.read_text(encoding="utf-8")
            except Exception as read_err:
                logger.warning("daily_mailing 브리프 html_path 읽기 실패(%s): %s", html_path, read_err)
        if body_html is None and run.get("draft_items"):
            try:
                from agents.daily_mailing.writer import render_daily_draft_html
                draft_items = run["draft_items"]
                body_html = render_daily_draft_html(
                    items=draft_items,
                    keywords=run.get("keywords") or item["keywords"],
                    window_label=run.get("window_label") or "이전 24시간",
                    max_items=max(len(draft_items), 1),
                )
            except Exception as render_err:
                logger.error("daily_mailing 브리프 재렌더 실패: %s", render_err, exc_info=True)
        if body_html is None:
            return jsonify(no_history)
        generated = (run.get("generated_at") or "")[:10]
        subject = run.get("email_subject") or (f"[Daily Mailing] {item['name']}" + (f" · {generated}" if generated else ""))
        return jsonify({
            "ok": True,
            "mode": "preview",
            "sent": False,
            "recipients": item["emails"],
            "subject": subject,
            "html": body_html,
            "run_id": run.get("run_id"),
            "generated_at": run.get("generated_at"),
            "message": "이 구독으로 생성된 최신 브리핑입니다.",
        })
    except Exception as e:
        logger.error("mail_sub_test_send 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/mail-subscriptions/<int:item_id>/scope")
@require_auth()
def mail_sub_scope(item_id: int):
    """subscription → dashboard_scope JSON 반환 (읽기 전용).

    GET 은 스냅샷 파일을 쓰지 않는다 — 헤르메스 채널 스냅샷 기록은 test-request POST 에서만 수행.
    """
    owner = request.user["sub"]  # type: ignore[attr-defined]
    try:
        with db._connect() as conn:
            row = conn.execute(
                f"SELECT {_MAIL_SUB_COLS} FROM mail_subscription WHERE id=? AND owner_email=?",
                (item_id, owner),
            ).fetchone()
        if row is None:
            return jsonify({"error": "not found", "code": "NOT_FOUND"}), 404
        from agents.daily_mailing.subscription_bridge import subscription_to_scope
        item = _mail_sub_row_to_dict(row)
        item["owner_email"] = owner
        scope = subscription_to_scope(item)
        return jsonify({"scope": scope})
    except Exception as e:
        logger.error("mail_sub_scope 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


# 테스트 메일 in-flight 가드 — 구독별로 엔진 run 1개만. 202 직후 재클릭이 [TEST] 메일 2통 + LLM·Naver 비용 2배가 되는 것을 막는다.
_DM_TEST_INFLIGHT: set[int] = set()
_DM_TEST_INFLIGHT_LOCK = _threading.Lock()


@app.post("/api/mail-subscriptions/<int:item_id>/test-request")
@require_auth()
def mail_sub_test_request(item_id: int):
    """테스트 메일 — 서버가 즉시(백그라운드) 브리핑을 생성해 요청자에게만 [TEST] 발송 (설계 §6).

    같은 구독의 생성이 진행 중이면 409 IN_PROGRESS — 스레드가 끝나야(finally) 다시 받는다.
    """
    owner = request.user["sub"]  # type: ignore[attr-defined]
    try:
        if not _mail_sub_exists(item_id, owner):
            return jsonify({"error": "not found", "code": "NOT_FOUND"}), 404
        from agents.daily_mailing import dispatch as _dm_dispatch

        with _DM_TEST_INFLIGHT_LOCK:
            if item_id in _DM_TEST_INFLIGHT:
                return jsonify({"error": "이미 이 구독의 테스트 메일을 생성 중입니다. 완료(1~3분) 후 다시 요청하세요.",
                                "code": "IN_PROGRESS"}), 409
            _DM_TEST_INFLIGHT.add(item_id)

        def _run() -> None:
            try:
                res = _dm_dispatch.send_test(item_id, requester_email=owner,
                                             deps=_dm_dispatch.DispatchDeps.production())
                logger.info("daily mailing 테스트 발송 (구독 %s): %s", item_id, res)
            except Exception:
                logger.exception("daily mailing 테스트 발송 실패 (구독 %s)", item_id)
            finally:
                with _DM_TEST_INFLIGHT_LOCK:
                    _DM_TEST_INFLIGHT.discard(item_id)

        try:
            _threading.Thread(target=_run, name=f"dm-test-{item_id}", daemon=True).start()
        except BaseException:
            with _DM_TEST_INFLIGHT_LOCK:      # 스레드가 뜨지 못하면 가드도 해제
                _DM_TEST_INFLIGHT.discard(item_id)
            raise
        return jsonify({"ok": True, "message": f"테스트 메일을 생성하고 있습니다. 1~3분 뒤 {owner} 메일함을 확인하세요 (제목 [TEST])."}), 202
    except Exception as e:
        logger.error("mail_sub_test_request 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


# ──────────────────────────────────────────────────────────────────────────────
# Competitor Trends — 경쟁사 동향 카드 (CRUD)
# ──────────────────────────────────────────────────────────────────────────────

_COMPETITOR_COLS = "id, company, logo, color, badge, badge_color, headline, detail, date, source, url, created_at, updated_at, source_type, importance, source_tier"

# '해외 승인'(FDA/EMA/NICE — 국내 출시 아님) · '급여 추진'(신청/심의/협상 중) — agents/competitor_trend_quality.py 와 동일
_COMPETITOR_BADGES = ("신규 출시", "가격 변동", "임상 진행", "급여 등재", "파이프라인", "전략 변화", "해외 승인", "급여 추진")


def _ensure_competitor_trend_schema() -> None:
    """competitor_trend.source_tier 멱등 마이그레이션 (B2 — 기존 DB ALTER)."""
    try:
        with db._connect() as conn:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(competitor_trend)")}
            if cols and "source_tier" not in cols:
                conn.execute("ALTER TABLE competitor_trend ADD COLUMN source_tier INTEGER")
                conn.commit()
                logger.info("Migrated: competitor_trend.source_tier added")
    except Exception as e:
        logger.warning("competitor_trend.source_tier 마이그레이션 실패: %s", e)


_ensure_competitor_trend_schema()


def _competitor_trend_sources(conn, trend_ids: list) -> dict:
    """B1: 카드별 클러스터 멤버 기사 — competitor_news.trend_id 역링크 조회.
    반환: {trend_id: [{name,url,tier,pub_date}, ...]} (tier ASC=고신뢰 우선, 최신순)."""
    ids = [i for i in trend_ids if i is not None]
    if not ids:
        return {}
    out: dict = {}
    try:
        qmarks = ",".join("?" for _ in ids)
        rows = conn.execute(
            "SELECT trend_id, source_name, source_domain, url, tier, pub_date "
            f"FROM competitor_news WHERE trend_id IN ({qmarks}) "
            "ORDER BY COALESCE(tier, 3) ASC, pub_date DESC, id ASC",
            ids,
        ).fetchall()
    except Exception as e:
        logger.warning("competitor_trend sources 조회 실패: %s", e)
        return {}
    for r in rows:
        out.setdefault(r[0], []).append({
            "name": r[1] or r[2] or "출처 미상",
            "url": r[3],
            "tier": r[4],
            "pub_date": r[5],
        })
    return out


def _competitor_row_to_dict(r, sources: list | None = None) -> dict:
    sources = sources or []
    return {
        "id": r[0],
        "company": r[1],
        "logo": r[2],
        "color": r[3],
        "badge": r[4],
        "badgeColor": r[5],
        "headline": r[6],
        "detail": r[7],
        "date": r[8],
        "source": r[9],
        "url": r[10],
        "created_at": r[11],
        "updated_at": r[12],
        # auto_naver/promoted(자동) vs manual 구분 — manual 보존 원칙의 UI 표시용
        "source_type": r[13],
        "importance": r[14],
        # B2: 대표(최저=최고신뢰) 매체 tier — 1 전문지 / 2 종합 / 3 미등록
        "source_tier": r[15],
        # B1: 클러스터 멤버 기사 목록 + 매체 수 (링크 없으면 primary url 1건으로 계산)
        "sources": sources,
        "source_count": len(sources) if sources else (1 if r[10] else 0),
    }


def _coerce_competitor_input(body: dict) -> dict | tuple[dict, str]:
    out: dict = {}
    for k in ("company", "headline", "detail"):
        if k in body:
            v = (body.get(k) or "").strip()
            if not v:
                return ({}, f"{k} required")
            out[k] = v
    if "badge" in body:
        badge = (body.get("badge") or "").strip()
        if badge not in _COMPETITOR_BADGES:
            return ({}, f"badge must be one of {_COMPETITOR_BADGES}")
        out["badge"] = badge
    if "date" in body:
        d = (body.get("date") or "").strip()
        if not d:
            return ({}, "date required")
        out["date"] = d
    for k in ("logo", "color", "source", "url"):
        if k in body:
            v = body.get(k)
            out[k] = v.strip() if isinstance(v, str) else v
    if "badgeColor" in body:
        v = body.get("badgeColor")
        out["badge_color"] = v.strip() if isinstance(v, str) else v
    return out


@app.get("/api/competitor-trends")
@require_auth()
def competitor_list():
    try:
        with db._connect() as conn:
            rows = conn.execute(
                f"SELECT {_COMPETITOR_COLS} FROM competitor_trend ORDER BY date DESC, id DESC"
            ).fetchall()
            smap = _competitor_trend_sources(conn, [r[0] for r in rows])
        items = [_competitor_row_to_dict(r, smap.get(r[0])) for r in rows]
        # 품질 가드(읽기 시점, DB 무변경): badge/회사 결정론 교정 + 같은 사건 묶음(group_id/related).
        # ?raw=1 → 원본 그대로 (admin 편집 화면/감사용). 가드 실패는 원본 응답으로 폴백.
        if request.args.get("raw", "0") != "1":
            try:
                from agents.competitor_trend_quality import annotate_trends
                items = annotate_trends(items)
            except Exception as qe:
                logger.warning("competitor_list 품질 가드 실패 — 원본 응답: %s", qe)
        return jsonify({"items": items})
    except Exception as e:
        logger.error("competitor_list 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.post("/api/admin/competitor-trends")
@require_auth(role="admin")
def competitor_create():
    body = request.get_json(silent=True) or {}
    for req_key in ("company", "badge", "headline", "detail", "date"):
        if not (body.get(req_key) or "").strip() if isinstance(body.get(req_key), str) else not body.get(req_key):
            return jsonify({"error": f"{req_key} required", "code": "INVALID"}), 400
    result = _coerce_competitor_input(body)
    if isinstance(result, tuple):
        _, msg = result
        return jsonify({"error": msg, "code": "INVALID"}), 400
    fields = result
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    fields["created_at"] = now
    fields["updated_at"] = now
    cols = ", ".join(fields.keys())
    placeholders = ", ".join("?" for _ in fields)
    try:
        with db._connect() as conn:
            cur = conn.execute(
                f"INSERT INTO competitor_trend ({cols}) VALUES ({placeholders})",
                list(fields.values()),
            )
            conn.commit()
            new_id = cur.lastrowid
            row = conn.execute(
                f"SELECT {_COMPETITOR_COLS} FROM competitor_trend WHERE id=?", (new_id,)
            ).fetchone()
            smap = _competitor_trend_sources(conn, [new_id])
        return jsonify({"item": _competitor_row_to_dict(row, smap.get(new_id))}), 201
    except Exception as e:
        logger.error("competitor_create 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.patch("/api/admin/competitor-trends/<int:item_id>")
@require_auth(role="admin")
def competitor_update(item_id: int):
    body = request.get_json(silent=True) or {}
    result = _coerce_competitor_input(body)
    if isinstance(result, tuple):
        _, msg = result
        return jsonify({"error": msg, "code": "INVALID"}), 400
    fields = result
    if not fields:
        return jsonify({"error": "변경할 필드 없음", "code": "INVALID"}), 400
    from datetime import datetime, timezone
    fields["updated_at"] = datetime.now(timezone.utc).isoformat()
    # admin 이 고친 카드는 사람 정본 — 자동 크롤/promote 의 같은 url UPSERT 가 되돌리지 않게 manual 로 승격 (data_contracts.md §4)
    fields.setdefault("source_type", "manual")
    set_clause = ", ".join(f"{k} = ?" for k in fields.keys())
    params = list(fields.values()) + [item_id]
    try:
        with db._connect() as conn:
            res = conn.execute(
                f"UPDATE competitor_trend SET {set_clause} WHERE id = ?", params
            )
            if res.rowcount == 0:
                return jsonify({"error": "not found", "code": "NOT_FOUND"}), 404
            conn.commit()
            row = conn.execute(
                f"SELECT {_COMPETITOR_COLS} FROM competitor_trend WHERE id=?", (item_id,)
            ).fetchone()
            smap = _competitor_trend_sources(conn, [item_id])
        return jsonify({"item": _competitor_row_to_dict(row, smap.get(item_id))})
    except Exception as e:
        logger.error("competitor_update 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.delete("/api/admin/competitor-trends/<int:item_id>")
@require_auth(role="admin")
def competitor_delete(item_id: int):
    try:
        with db._connect() as conn:
            res = conn.execute("DELETE FROM competitor_trend WHERE id = ?", (item_id,))
            if res.rowcount == 0:
                return jsonify({"error": "not found", "code": "NOT_FOUND"}), 404
            # B1: 삭제 카드를 참조하는 아카이브 역링크 해제 (dangling trend_id 방지)
            try:
                conn.execute("UPDATE competitor_news SET trend_id = NULL WHERE trend_id = ?", (item_id,))
            except Exception:
                pass
            conn.commit()
        return jsonify({"ok": True})
    except Exception as e:
        logger.error("competitor_delete 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.post("/api/admin/competitor-trends/refresh")
@require_auth(role="admin")
def competitor_refresh():
    """경쟁사 뉴스 수동 크롤 트리거 (주 1회 cron 과 동일 로직)."""
    body = request.get_json(silent=True) or {}
    days = int(body.get("days", 7))
    dry_run = bool(body.get("dry_run", False))
    model = body.get("model") or "gpt-4o-mini"
    try:
        from agents.competitor_trends_agent import run as _ct_run
        result = _ct_run(days=days, dry_run=dry_run, model=model)
        return jsonify(result)
    except Exception as e:
        logger.error("competitor_refresh 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e), "code": "REFRESH_FAIL"}), 500


# ──────────────────────────────────────────────────────────────────────────────
# 적응증별 한국 급여 상태 (HIRA) — admin 체크리스트 CRUD
# ──────────────────────────────────────────────────────────────────────────────

def _reimbursement_row_to_dict(r) -> dict:
    return {
        "indication_id": r[0],
        "product": r[1],
        "disease": r[2],
        "line_of_therapy": r[3],
        "stage": r[4],
        "biomarker_class": r[5],
        "title": r[6],
        "is_reimbursed": bool(r[7]) if r[7] is not None else False,
        "effective_date": r[8],
        "criteria_text": r[9],
        "notice_date": r[10],
        "notice_url": r[11],
        "updated_by": r[12],
        "updated_at": r[13],
        "mfds_date": r[14] if len(r) > 14 else None,
        "mfds_approved": bool(r[14]) if len(r) > 14 else False,
    }


@app.get("/api/admin/reimbursement")
@require_auth(role="admin")
def admin_reimbursement_list():
    """product 별 적응증 목록 + 급여 상태 (LEFT JOIN).

    mfds_only(기본 1): 국내 MFDS 허가가 있는 적응증만 반환(외국 적응증 제외).
    급여 관리는 국내 허가 기준이므로 기본 on. mfds_only=0 이면 외국 포함 전체.
    """
    product = (request.args.get("product") or "").strip().lower()
    mfds_only = (request.args.get("mfds_only", "1").strip().lower() not in ("0", "false", "no"))
    try:
        with db._connect() as conn:
            sql = """
                SELECT m.indication_id, m.product, m.disease, m.line_of_therapy,
                       m.stage, m.biomarker_class, m.title,
                       r.is_reimbursed, r.effective_date, r.criteria_text,
                       r.notice_date, r.notice_url, r.updated_by, r.updated_at,
                       (SELECT a.approval_date FROM indications_by_agency a
                        WHERE a.indication_id = m.indication_id AND a.agency = 'MFDS'
                        LIMIT 1) AS mfds_date
                FROM indications_master m
                LEFT JOIN indication_reimbursement r
                    ON r.indication_id = m.indication_id
            """
            clauses: list[str] = []
            params: list = []
            if product:
                clauses.append("m.product = ?")
                params.append(product)
            if mfds_only:
                clauses.append(
                    "EXISTS (SELECT 1 FROM indications_by_agency a "
                    "WHERE a.indication_id = m.indication_id AND a.agency = 'MFDS')"
                )
            if clauses:
                sql += " WHERE " + " AND ".join(clauses)
            sql += " ORDER BY m.product, m.disease, m.line_of_therapy, m.indication_id"
            rows = conn.execute(sql, params).fetchall()
        return jsonify({"items": [_reimbursement_row_to_dict(r) for r in rows], "mfds_only": mfds_only})
    except Exception as e:
        logger.error("reimbursement_list 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.put("/api/admin/reimbursement/<indication_id>")
@require_auth(role="admin")
def admin_reimbursement_upsert(indication_id: str):
    """indication_id 단위 upsert. body: {is_reimbursed, effective_date, criteria_text, notice_date, notice_url}."""
    body = request.get_json(silent=True) or {}
    is_reimbursed = 1 if body.get("is_reimbursed") else 0
    effective_date = (body.get("effective_date") or "").strip() or None
    criteria_text = (body.get("criteria_text") or "").strip() or None
    notice_date = (body.get("notice_date") or "").strip() or None
    notice_url = (body.get("notice_url") or "").strip() or None
    user_email = getattr(request, "user", {}).get("sub") if hasattr(request, "user") else None
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        with db._connect() as conn:
            exists = conn.execute(
                "SELECT 1 FROM indications_master WHERE indication_id = ?",
                (indication_id,),
            ).fetchone()
            if not exists:
                return jsonify({"error": "indication_id not found", "code": "NOT_FOUND"}), 404
            conn.execute(
                """
                INSERT INTO indication_reimbursement
                    (indication_id, is_reimbursed, effective_date, criteria_text,
                     notice_date, notice_url, updated_by, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(indication_id) DO UPDATE SET
                    is_reimbursed = excluded.is_reimbursed,
                    effective_date = excluded.effective_date,
                    criteria_text = excluded.criteria_text,
                    notice_date = excluded.notice_date,
                    notice_url = excluded.notice_url,
                    updated_by = excluded.updated_by,
                    updated_at = excluded.updated_at
                """,
                (indication_id, is_reimbursed, effective_date, criteria_text,
                 notice_date, notice_url, user_email, now),
            )
            conn.commit()
            row = conn.execute(
                """
                SELECT m.indication_id, m.product, m.disease, m.line_of_therapy,
                       m.stage, m.biomarker_class, m.title,
                       r.is_reimbursed, r.effective_date, r.criteria_text,
                       r.notice_date, r.notice_url, r.updated_by, r.updated_at
                FROM indications_master m
                LEFT JOIN indication_reimbursement r
                    ON r.indication_id = m.indication_id
                WHERE m.indication_id = ?
                """,
                (indication_id,),
            ).fetchone()
        return jsonify({"item": _reimbursement_row_to_dict(row)})
    except Exception as e:
        logger.error("reimbursement_upsert 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


# ──────────────────────────────────────────────────────────────────────────────
# 허가문서 (PDF) 업로드 — 5국 (EMA/MHRA/PMDA/TGA/MFDS) 수동 보강
# (FDA 자동 sync 는 /api/admin/fda-sync, indication grid 는 /api/admin/indication-grid)
# ──────────────────────────────────────────────────────────────────────────────

UPLOAD_DIR = BASE_DIR / "data" / "uploads" / "approval_pdf"


@app.get("/api/admin/indication-grid")
@require_auth(role="admin")
def admin_indication_grid():
    """product 별 적응증 × 6국 agency grid. UI 매트릭스 데이터.

    GET /api/admin/indication-grid?product=keytruda
    응답: {product, indications: [{indication_id, title, agencies: {FDA: {...}, EMA: {...}, ...}}]}
    """
    product = (request.args.get("product") or "").strip().lower()
    if not product:
        return jsonify({"error": "product 파라미터 필요"}), 400
    try:
        indications = db.get_approval_grid(product)
        return jsonify({"product": product, "indications": indications})
    except Exception as e:
        logger.error("indication_grid 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.post("/api/admin/approval-document")
@require_auth(role="admin")
def admin_approval_document_upload():
    """PDF 업로드 + indications_by_agency 병행 갱신.

    multipart/form-data:
      file: PDF
      indication_id: indications_master 의 PK
      agency: FDA / EMA / MHRA / PMDA / TGA / MFDS
      approval_date: YYYY-MM-DD (선택)
      label_excerpt: 적응증 본문 발췌 (선택)
      label_url: 원본 사이트 URL (선택)
      notes: 자유 메모 (선택)
    """
    if "file" not in request.files:
        return jsonify({"error": "file 필드 누락", "code": "NO_FILE"}), 400
    file = request.files["file"]
    if not file.filename:
        return jsonify({"error": "filename 누락", "code": "NO_NAME"}), 400
    if not file.filename.lower().endswith(".pdf"):
        return jsonify({"error": "PDF 만 허용", "code": "BAD_EXT"}), 400

    indication_id = (request.form.get("indication_id") or "").strip()
    agency = (request.form.get("agency") or "").strip().upper()
    if not indication_id or not agency:
        return jsonify({"error": "indication_id + agency 필요", "code": "MISSING_FIELDS"}), 400
    valid_agencies = {"FDA", "EMA", "MHRA", "PMDA", "TGA", "MFDS"}
    if agency not in valid_agencies:
        return jsonify({"error": f"agency 는 {sorted(valid_agencies)} 중 하나",
                        "code": "BAD_AGENCY"}), 400

    # indications_master row 존재 검증
    with db._connect() as conn:
        if not conn.execute(
            "SELECT 1 FROM indications_master WHERE indication_id = ?",
            (indication_id,),
        ).fetchone():
            return jsonify({"error": "indication_id not found",
                            "code": "NOT_FOUND"}), 404

    approval_date = (request.form.get("approval_date") or "").strip() or None
    label_excerpt = (request.form.get("label_excerpt") or "").strip() or None
    label_url = (request.form.get("label_url") or "").strip() or None
    notes = (request.form.get("notes") or "").strip() or None
    user_email = getattr(request, "user", {}).get("sub") if hasattr(request, "user") else None

    # 파일 저장 — 영구 보존, 캐시 디렉토리 분리
    target_dir = UPLOAD_DIR / agency
    target_dir.mkdir(parents=True, exist_ok=True)
    from datetime import datetime as _dt
    ts = _dt.now().strftime("%Y%m%d-%H%M%S")
    safe_indication = re.sub(r"[^a-zA-Z0-9_]+", "_", indication_id)[:80]
    target = target_dir / f"{safe_indication}_{agency}_{ts}.pdf"
    try:
        file.save(str(target))
        size = target.stat().st_size
    except Exception as e:
        logger.error("PDF 저장 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e), "code": "SAVE_FAIL"}), 500

    # DB 등록
    try:
        rec = {
            "indication_id":     indication_id,
            "agency":            agency,
            "file_path":         str(target.relative_to(BASE_DIR)),
            "original_filename": file.filename,
            "file_size":         size,
            "content_type":      file.content_type or "application/pdf",
            "approval_date":     approval_date,
            "label_excerpt":     label_excerpt,
            "label_url":         label_url,
            "notes":             notes,
            "uploaded_by":       user_email,
        }
        doc_id = db.insert_approval_document(rec)

        # indications_by_agency 동시 갱신 — label_url 에 우리 PDF 경로, approval_date 보존
        from datetime import datetime as _dt2
        with db._connect() as conn:
            existing = conn.execute(
                "SELECT label_excerpt, label_url, approval_date "
                "FROM indications_by_agency "
                "WHERE indication_id = ? AND agency = ?",
                (indication_id, agency),
            ).fetchone()
            new_label_url = f"/api/admin/approval-document/{doc_id}/file"
            new_approval = approval_date or (existing[2] if existing else None)
            new_excerpt = label_excerpt or (existing[0] if existing else None)
            conn.execute(
                """
                INSERT INTO indications_by_agency
                    (indication_id, agency, biomarker_label, combination_label,
                     approval_date, label_excerpt, label_full_text, label_url,
                     restriction_note, raw_source, fetched_at)
                VALUES (?, ?, NULL, NULL, ?, ?, NULL, ?, NULL,
                        json_object('source','admin_pdf_upload','doc_id',?), ?)
                ON CONFLICT(indication_id, agency) DO UPDATE SET
                    approval_date = COALESCE(excluded.approval_date, indications_by_agency.approval_date),
                    label_excerpt = COALESCE(excluded.label_excerpt, indications_by_agency.label_excerpt),
                    label_url     = excluded.label_url,
                    fetched_at    = excluded.fetched_at
                """,
                (indication_id, agency, new_approval, new_excerpt, new_label_url,
                 doc_id, _dt2.now().isoformat(timespec="seconds")),
            )
            conn.commit()

        return jsonify({"ok": True, "doc_id": doc_id, "file_path": rec["file_path"]})
    except Exception as e:
        # 파일은 남기되 DB 실패는 알림
        logger.error("approval_document insert 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e), "code": "DB_FAIL"}), 500


@app.get("/api/admin/approval-document")
@require_auth(role="admin")
def admin_approval_document_list():
    """업로드된 PDF 메타 리스트.
    GET /api/admin/approval-document?indication_id=X / agency=X / product=X
    """
    indication_id = (request.args.get("indication_id") or "").strip() or None
    agency = (request.args.get("agency") or "").strip().upper() or None
    product = (request.args.get("product") or "").strip().lower() or None
    try:
        items = db.list_approval_documents(indication_id, agency, product)
        return jsonify({"items": items})
    except Exception as e:
        logger.error("approval_document_list 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/admin/approval-document/<int:doc_id>/file")
def admin_approval_document_file(doc_id: int):
    """업로드된 PDF 다운로드/표시. 인증 무관 (임베드 view 위해).

    UI 의 iframe / link 에서 직접 호출 가능.
    """
    doc = db.get_approval_document(doc_id)
    if not doc:
        return jsonify({"error": "not found"}), 404
    p = BASE_DIR / doc["file_path"]
    if not p.exists():
        return jsonify({"error": "file missing on disk", "expected": str(p)}), 404
    from flask import send_file as _send_file
    return _send_file(
        str(p),
        mimetype=doc.get("content_type") or "application/pdf",
        as_attachment=False,
        download_name=doc.get("original_filename") or p.name,
    )


@app.delete("/api/admin/approval-document/<int:doc_id>")
@require_auth(role="admin")
def admin_approval_document_delete(doc_id: int):
    """row + file 삭제."""
    file_path = db.delete_approval_document(doc_id)
    if file_path is None:
        return jsonify({"error": "not found"}), 404
    p = BASE_DIR / file_path
    try:
        if p.exists():
            p.unlink()
    except OSError as e:
        logger.warning("PDF unlink 실패 (DB row 는 이미 삭제됨): %s", e)
    return jsonify({"ok": True, "deleted_id": doc_id})


# ──────────────────────────────────────────────────────────────────────────────
# FDA 자동 sync — admin 트리거 (LLM/스크레이퍼 기반 build)
# ──────────────────────────────────────────────────────────────────────────────

@app.post("/api/admin/fda-sync")
@require_auth(role="admin")
def admin_fda_sync():
    """FDA 적응증 자동 build (ForeignApprovalAgent.build 의 FDA agency 만).

    body:
      {drug: 'pembrolizumab', product_slug: 'keytruda', wipe: false}
    """
    body = request.get_json(silent=True) or {}
    drug = (body.get("drug") or "").strip()
    product_slug = (body.get("product_slug") or "").strip().lower()
    wipe = bool(body.get("wipe", False))
    if not drug or not product_slug:
        return jsonify({"error": "drug + product_slug 필요"}), 400

    try:
        from agents.foreign_approval import ForeignApprovalAgent
        agent = ForeignApprovalAgent(db_path=db.db_path)
        summary = agent.build(
            drug=drug,
            product_slug=product_slug,
            brand_slug=product_slug,
            agencies=["FDA"],
            wipe=wipe,
        )
        # AgencyBuildResult dataclass 를 dict 화
        result = {
            "product_slug": product_slug,
            "drug":         drug,
            "agencies":     [{"agency": a.agency, "ok": a.ok, "skipped": a.skipped,
                              "errors": a.errors} for a in summary.agencies],
        }
        return jsonify(result)
    except Exception as e:
        logger.error("fda_sync 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


# ──────────────────────────────────────────────────────────────────────────────
# Reimbursement Intelligence Reports — 약평위·암질심 리포트 PDF 인제스트
#   PDF 드롭 위치: data/hira_pipeline/보고서/inbox/ → scan 시 LLM 분석 후 DB 반영
# ──────────────────────────────────────────────────────────────────────────────

from agents import reimb_reports as _reimb_reports
from agents import policy_intelligence as _policy_intelligence
from agents import policy_intelligence_ingest as _policy_intelligence_ingest

try:
    _reimb_reports.ensure_schema()
except Exception as _e:  # 빈 DB(최초 배포 등)에서 선행 테이블 부재 — 서버 부팅을 막지 않음
    logger.warning("reimb_reports.ensure_schema 스킵 (선행 테이블 부재 추정): %s", _e)


# ──────────────────────────────────────────────────────────────────────────────
# 약제 등재 아날로그 검색 (Listing Analog Search) — RAG 하이브리드
#   537 평가보고서 패싯+FTS 코어 / 임베딩 시맨틱 / 허가↔급여 갭 / 재심의 trajectory
# ──────────────────────────────────────────────────────────────────────────────

from agents.analog import store as _analog


@app.get("/api/analog/facets")
@require_auth()
def analog_facets():
    try:
        # cascade: 앞단 선택 필터를 받아 뒷단 옵션을 좁힌다
        cascade_keys = [
            "disease_category", "disease_category_detail", "cancer_type", "line_of_therapy",
            "review_result", "reimbursement_track_ko", "coverage_gap_type", "approval_driver",
        ]
        # 2026-11-09: 같은 칸 복수 선택 — 반복 파라미터(?k=a&k=b)
        filters = {k: [v for v in request.args.getlist(k) if v] for k in cascade_keys if request.args.get(k)}
        return jsonify(_analog.facet_values(filters))
    except Exception as e:
        logger.error("analog facets 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/analog/search")
@require_auth()
def analog_search():
    try:
        facet_keys = [
            "disease_category", "disease_category_detail", "cancer_type", "line_of_therapy",
            "committee", "review_result", "reimbursement_track_ko", "coverage_gap_type",
            "generic_name", "generic_name_en", "brand_name",
            "medical_necessity", "approval_driver",
            "has_rsa", "pe_waiver", "has_postmarket_condition",
        ]
        filters = {k: [v for v in request.args.getlist(k) if v] for k in facet_keys if request.args.get(k)}
        # 통합 검색어: q 우선, 하위호환으로 fts/semantic 도 수용
        q = (request.args.get("q") or request.args.get("fts")
             or request.args.get("semantic") or "").strip() or None
        limit = min(int(request.args.get("limit", "50")), 500)
        sort = (request.args.get("sort") or "").strip() or None
        if sort and sort not in _analog.SORT_COLS:
            return jsonify({"error": f"sort 는 {', '.join(_analog.SORT_COLS)} 중 하나", "code": "INVALID"}), 400
        order = (request.args.get("order") or "desc").strip().lower()
        if order not in ("asc", "desc"):
            return jsonify({"error": "order 는 asc 또는 desc", "code": "INVALID"}), 400
        return jsonify(_analog.search(filters=filters, q=q, limit=limit, sort=sort, order=order))
    except Exception as e:
        logger.error("analog search 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/analog/report/<int:report_id>")
@require_auth()
def analog_detail(report_id: int):
    try:
        d = _analog.get_detail(report_id)
        if not d:
            return jsonify({"error": "not found"}), 404
        return jsonify(d)
    except Exception as e:
        logger.error("analog detail 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.post("/api/analog/brief")
@require_auth()
def analog_brief():
    """선택/검색된 아날로그 사례를 LLM 으로 종합 → 전략 브리프 (캐시·인용 강제)."""
    try:
        from agents.analog import brief as _brief
        body = request.get_json(silent=True) or {}
        ids = body.get("report_ids") or []
        query = (body.get("query") or "").strip()
        if not ids:
            return jsonify({"error": "report_ids 필요"}), 400
        return jsonify(_brief.generate_brief(ids, query))
    except Exception as e:
        logger.error("analog brief 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


# ── 등재 아날로그 AI 질문형 분석 ─────────────────────────────────────────────
# 화면에 보이는 검색 결과(report_ids)를 범위로, 질문에 해당하는 표현을 본문에서 찾아 분류·인용한다.
# 한도: 사용자별 일일 횟수 · 팀 일일 비용 · 1회 비용 상한 (agents/analog/ai_analyze.py).
def _ai_owner() -> tuple[str, bool]:
    u = request.user  # type: ignore[attr-defined]
    return u["sub"], u.get("role") == "admin"


@app.get("/api/analog/ai-analyze/limits")
@require_auth()
def analog_ai_limits():
    try:
        from agents.analog import ai_analyze as _ai
        owner, _ = _ai_owner()
        return jsonify(_ai.usage_today(owner))
    except Exception as e:
        logger.error("analog ai limits 실패: %s", e, exc_info=True)
        return jsonify({"error": "한도를 불러오지 못했습니다."}), 500


@app.post("/api/analog/ai-analyze")
@require_auth()
def analog_ai_analyze():
    """질문 + 현재 검색 결과 id 목록 → 분석 작업 등록(비동기). 같은 질문·같은 범위는 이전 결과 재사용."""
    from agents.analog import ai_analyze as _ai
    try:
        owner, _ = _ai_owner()
        body = request.get_json(silent=True) or {}
        out = _ai.submit(owner, body.get("question") or "", body.get("report_ids") or [])
        return jsonify(out), 202 if out["status"] == "running" else 200
    except _ai.AnalysisError as e:
        status = 429 if e.code in ("USER_DAILY", "TEAM_COST_CAP", "BUSY", "ALREADY_RUNNING") else 400
        return jsonify({"error": str(e), "code": e.code}), status
    except Exception as e:
        logger.error("analog ai analyze 실패: %s", e, exc_info=True)
        return jsonify({"error": "분석을 시작하지 못했습니다."}), 500


@app.get("/api/analog/ai-analyze/<job_id>")
@require_auth()
def analog_ai_job(job_id: str):
    try:
        from agents.analog import ai_analyze as _ai
        owner, admin = _ai_owner()
        job = _ai.get_job(job_id, owner, admin)
        if not job:
            return jsonify({"error": "not found"}), 404
        return jsonify(job)
    except Exception as e:
        logger.error("analog ai job 실패: %s", e, exc_info=True)
        return jsonify({"error": "분석 상태를 불러오지 못했습니다."}), 500


@app.get("/api/analog/ai-analyze/<job_id>/export.xlsx")
@require_auth()
def analog_ai_export(job_id: str):
    try:
        import io as _io
        from agents.analog import ai_analyze as _ai
        owner, admin = _ai_owner()
        job = _ai.get_job(job_id, owner, admin)
        if not job or job["status"] != "done":
            return jsonify({"error": "완료된 분석만 내려받을 수 있습니다."}), 404
        data = _ai.build_xlsx(job["result"])
        return send_file(_io.BytesIO(data), as_attachment=True, download_name=f"analog-ai-{job_id}.xlsx",
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    except Exception as e:
        logger.error("analog ai export 실패: %s", e, exc_info=True)
        return jsonify({"error": "엑셀을 만들지 못했습니다."}), 500


@app.post("/api/analog/search-feedback")
@require_auth()
def analog_search_feedback_add():
    """검색 결과가 의도와 다를 때 사용자가 남기는 피드백 저장.

    검색어 시멘틱 → 실제 의도 약제 매핑을 축적 → 검색 로직 개선 근거.
    """
    try:
        body = request.get_json(silent=True) or {}
        intended = (body.get("intended_text") or "").strip()
        if not intended:
            return jsonify({"error": "intended_text(실제 찾던 약제) 필요"}), 400
        fid = _analog.add_search_feedback(
            query=body.get("query"),
            filters=body.get("filters") or {},
            returned_ids=body.get("returned_ids") or [],
            returned_top=body.get("returned_top"),
            intended_text=intended,
            note=body.get("note"),
        )
        return jsonify({"ok": True, "id": fid})
    except Exception as e:
        logger.error("analog search-feedback 저장 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/analog/search-feedback")
@require_auth(role="admin")
def analog_search_feedback_list():
    """저장된 검색 피드백 조회 (개발/분석용, 최신순). admin 전용."""
    try:
        limit = min(int(request.args.get("limit", "200")), 1000)
        only_unresolved = request.args.get("unresolved") in ("1", "true", "True")
        return jsonify({"items": _analog.list_search_feedback(
            limit=limit, only_unresolved=only_unresolved)})
    except Exception as e:
        logger.error("analog search-feedback 조회 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


# ──────────────────────────────────────────────────────────────────────────────
# 서비스 보완/개선 요청 (Service Request) MVP
#   사용자: 생성 + 본인 조회 / 관리자: 트리아지 + Claude 패키지 + 확인 + sent 마킹.
#   send-to-claude 는 외부 호출 없음 (마크다운 확정 저장/반환만).
#   위임 루프(B): outbox(sent) → claim(in_progress) → resolve(done|wont_fix).
#     에이전트 채널은 CLI(agents/service_requests/cli.py)가 1차, 아래 admin API 는 원격/수동용.
#     런북: docs/service_requests/AGENT_HANDOFF.md
#   Analog Search 피드백(/api/analog/search-feedback)과는 별개 기능.
# ──────────────────────────────────────────────────────────────────────────────

try:  # 방어적 import — store 미탑재 시 해당 엔드포인트만 503
    from agents.service_requests import store as _service_requests_store  # noqa: E402
except Exception as _e:  # pragma: no cover
    _service_requests_store = None
    logger.warning("agents.service_requests.store 미존재 — service-request 엔드포인트 비활성 (%s)", _e)


def _coerce_service_request_input(body: dict) -> dict | tuple[dict, str]:
    """생성 입력 검증 — 성공 시 kwargs dict, 실패 시 ({}, "msg")."""
    out: dict = {}
    title = (body.get("title") or "").strip()
    if not title:
        return ({}, "title required")
    out["title"] = title
    for field in ("body", "expected_outcome", "page_path", "page_label", "source_url"):
        if field in body:
            val = body.get(field)
            if val is not None and not isinstance(val, str):
                return ({}, f"{field} must be string")
            out[field] = (val or "").strip() or None
    if "request_type" in body and body.get("request_type"):
        if body["request_type"] not in _service_requests_store.REQUEST_TYPES:
            return ({}, "request_type must be bug|improvement|feature|data|other")
        out["request_type"] = body["request_type"]
    if "priority" in body and body.get("priority"):
        if body["priority"] not in _service_requests_store.PRIORITIES:
            return ({}, "priority must be low|medium|high|urgent")
        out["priority"] = body["priority"]
    if "context" in body and body.get("context") is not None:
        if not isinstance(body["context"], dict):
            return ({}, "context must be object")
        out["context"] = body["context"]
    return out


def _service_requests_unavailable():
    return jsonify({"error": "service_requests 모듈 미탑재", "code": "UNAVAILABLE"}), 503


# ── 개선 요청 처리 루틴(request_agent) — 조회 + 처리 계획 제출만 (최소 권한) ──────────────
# 계획 승인은 Joseph(대화)이 하고, claim·구현·resolve·배포는 승인 뒤 별도 세션이 한다. 이 역할은 그 어느 것도 못 한다.
@app.get("/api/agent/service-requests/pending")
@require_auth(role="request_agent")
def agent_service_requests_pending():
    if _service_requests_store is None:
        return _service_requests_unavailable()
    items = _service_requests_store.list_pending_proposals(limit=min(int(request.args.get("limit", "20")), 50))
    keep = ("id", "owner_email", "page_path", "page_label", "source_url", "request_type", "priority",
            "title", "body", "expected_outcome", "context", "created_at")
    return jsonify({"requests": [{k: it.get(k) for k in keep} for it in items]})


@app.post("/api/agent/service-requests/<int:request_id>/proposal")
@require_auth(role="request_agent")
def agent_service_request_proposal(request_id: int):
    if _service_requests_store is None:
        return _service_requests_unavailable()
    body = request.get_json(silent=True) or {}
    actor = request.user["sub"]  # type: ignore[attr-defined]
    result = _service_requests_store.add_proposal(
        request_id, actor,
        summary=body.get("summary") or "", plan=body.get("plan") or "", risks=body.get("risks") or "",
        effort=body.get("effort") or "", approval_needed=body.get("approval_needed") or "",
        needs_data_change=bool(body.get("needs_data_change")), needs_deploy=body.get("needs_deploy", True) is not False)
    if isinstance(result, tuple):
        msg = result[1]
        code = {"not found": 404, "not open": 409, "proposal exists": 409}.get(msg, 400)
        return jsonify({"error": msg, "code": "PROPOSAL_REJECTED"}), code
    return jsonify({"ok": True, "id": result["id"], "status": result["status"]})


@app.post("/api/service-requests")
@require_auth()
def service_request_create():
    if _service_requests_store is None:
        return _service_requests_unavailable()
    owner = request.user["sub"]  # type: ignore[attr-defined]
    body = request.get_json(silent=True) or {}
    result = _coerce_service_request_input(body)
    if isinstance(result, tuple):
        _, msg = result
        return jsonify({"error": msg, "code": "INVALID"}), 400
    try:
        item = _service_requests_store.create_request(owner, **result)
        return jsonify({"item": item}), 201
    except Exception as e:
        logger.error("service_request_create 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/service-requests/mine")
@require_auth()
def service_request_mine():
    if _service_requests_store is None:
        return _service_requests_unavailable()
    owner = request.user["sub"]  # type: ignore[attr-defined]
    try:
        return jsonify({"items": _service_requests_store.list_mine(owner)})
    except Exception as e:
        logger.error("service_request_mine 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/service-requests/<int:request_id>")
@require_auth()
def service_request_detail(request_id: int):
    if _service_requests_store is None:
        return _service_requests_unavailable()
    user = request.user  # type: ignore[attr-defined]
    try:
        item = _service_requests_store.get_request(request_id)
        if item is None:
            return jsonify({"error": "not found", "code": "NOT_FOUND"}), 404
        if item["owner_email"] != user["sub"] and user.get("role") != "admin":
            return jsonify({"error": "forbidden", "code": "AUTH_FORBIDDEN"}), 403
        return jsonify({"item": item, "events": _service_requests_store.list_events(request_id)})
    except Exception as e:
        logger.error("service_request_detail 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/admin/service-requests")
@require_auth(role="admin")
def service_request_admin_list():
    if _service_requests_store is None:
        return _service_requests_unavailable()
    try:
        limit = min(int(request.args.get("limit", 500)), 500)
        items = _service_requests_store.list_all(
            status=request.args.get("status") or None,
            priority=request.args.get("priority") or None,
            request_type=request.args.get("type") or None,
            limit=limit,
        )
        return jsonify({"items": items})
    except Exception as e:
        logger.error("service_request_admin_list 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.patch("/api/admin/service-requests/<int:request_id>")
@require_auth(role="admin")
def service_request_admin_update(request_id: int):
    if _service_requests_store is None:
        return _service_requests_unavailable()
    actor = request.user["sub"]  # type: ignore[attr-defined]
    body = request.get_json(silent=True) or {}
    if "status" in body and body.get("status") not in _service_requests_store.STATUSES:
        return jsonify({"error": "invalid status", "code": "INVALID"}), 400
    if "priority" in body and body.get("priority") not in _service_requests_store.PRIORITIES:
        return jsonify({"error": "invalid priority", "code": "INVALID"}), 400
    if "request_type" in body and body.get("request_type") not in _service_requests_store.REQUEST_TYPES:
        return jsonify({"error": "invalid request_type", "code": "INVALID"}), 400
    try:
        item = _service_requests_store.admin_update(
            request_id, actor,
            status=body.get("status"),
            priority=body.get("priority"),
            request_type=body.get("request_type"),
            admin_note=body.get("admin_note"),
        )
        if item is None:
            return jsonify({"error": "not found", "code": "NOT_FOUND"}), 404
        return jsonify({"item": item})
    except Exception as e:
        logger.error("service_request_admin_update 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.post("/api/admin/service-requests/<int:request_id>/claude-package")
@require_auth(role="admin")
def service_request_claude_package(request_id: int):
    if _service_requests_store is None:
        return _service_requests_unavailable()
    actor = request.user["sub"]  # type: ignore[attr-defined]
    body = request.get_json(silent=True) or {}
    try:
        result = _service_requests_store.save_package(
            request_id, actor,
            mode=body.get("mode") or "generate",
            markdown=body.get("markdown"),
        )
        if isinstance(result, tuple):
            _, msg = result
            if msg == "not found":
                return jsonify({"error": msg, "code": "NOT_FOUND"}), 404
            return jsonify({"error": msg, "code": "INVALID"}), 400
        return jsonify({"item": result, "markdown": result.get("package_markdown")})
    except Exception as e:
        logger.error("service_request_claude_package 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.post("/api/admin/service-requests/<int:request_id>/confirm")
@require_auth(role="admin")
def service_request_confirm(request_id: int):
    if _service_requests_store is None:
        return _service_requests_unavailable()
    actor = request.user["sub"]  # type: ignore[attr-defined]
    body = request.get_json(silent=True) or {}
    try:
        result = _service_requests_store.confirm_request(
            request_id, actor, body.get("checklist") or {})
        if isinstance(result, tuple):
            _, msg = result
            if msg == "not found":
                return jsonify({"error": msg, "code": "NOT_FOUND"}), 404
            return jsonify({"error": msg, "code": "CHECKLIST_INCOMPLETE"}), 400
        return jsonify({"item": result})
    except Exception as e:
        logger.error("service_request_confirm 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.post("/api/admin/service-requests/<int:request_id>/send-to-claude")
@require_auth(role="admin")
def service_request_send(request_id: int):
    """sent 마킹 — 외부 Claude 호출 없음. 최종 마크다운 저장/반환만."""
    if _service_requests_store is None:
        return _service_requests_unavailable()
    actor = request.user["sub"]  # type: ignore[attr-defined]
    try:
        result = _service_requests_store.send_to_claude(request_id, actor)
        if isinstance(result, tuple):
            _, msg = result
            if msg == "not found":
                return jsonify({"error": msg, "code": "NOT_FOUND"}), 404
            return jsonify({"error": msg, "code": "NOT_CONFIRMED"}), 409
        return jsonify({"item": result, "markdown": result.get("sent_markdown")})
    except Exception as e:
        logger.error("service_request_send 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/admin/service-requests/outbox")
@require_auth(role="admin")
def service_request_outbox():
    """위임 루프 outbox — status='sent' (에이전트 원격/수동 소비용. CLI 와 동일 소스)."""
    if _service_requests_store is None:
        return _service_requests_unavailable()
    try:
        return jsonify({"items": _service_requests_store.list_outbox()})
    except Exception as e:
        logger.error("service_request_outbox 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/admin/service-requests/outbox/count")
@require_auth(role="admin")
def service_request_outbox_count():
    """outbox 대기 건수 — 사이드바 배지/관리 페이지 배너용 경량 카운트."""
    if _service_requests_store is None:
        return _service_requests_unavailable()
    try:
        return jsonify({"count": _service_requests_store.count_outbox()})
    except Exception as e:
        logger.error("service_request_outbox_count 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.post("/api/admin/service-requests/<int:request_id>/claim")
@require_auth(role="admin")
def service_request_claim(request_id: int):
    """에이전트 픽업 — sent → in_progress."""
    if _service_requests_store is None:
        return _service_requests_unavailable()
    actor = request.user["sub"]  # type: ignore[attr-defined]
    try:
        item = _service_requests_store.claim_request(request_id, actor)
        if item is None:
            return jsonify({"error": "not claimable (status != sent)", "code": "NOT_CLAIMABLE"}), 409
        return jsonify({"item": item})
    except Exception as e:
        logger.error("service_request_claim 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.post("/api/admin/service-requests/<int:request_id>/resolve")
@require_auth(role="admin")
def service_request_resolve(request_id: int):
    """에이전트 결과 동기화 — in_progress|sent → done|wont_fix (+resolution_note/commit_ref)."""
    if _service_requests_store is None:
        return _service_requests_unavailable()
    actor = request.user["sub"]  # type: ignore[attr-defined]
    body = request.get_json(silent=True) or {}
    try:
        result = _service_requests_store.resolve_request(
            request_id, actor,
            status=body.get("status") or "",
            resolution_note=(body.get("resolution_note") or "").strip(),
            commit_ref=body.get("commit_ref"),
        )
        if isinstance(result, tuple):
            _, msg = result
            if msg == "not found":
                return jsonify({"error": msg, "code": "NOT_FOUND"}), 404
            if msg == "not resolvable":
                return jsonify({"error": msg, "code": "NOT_RESOLVABLE"}), 409
            return jsonify({"error": msg, "code": "INVALID"}), 400
        return jsonify({"item": result})
    except Exception as e:
        logger.error("service_request_resolve 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/policy-intelligence/overview")
@require_auth()
def policy_intelligence_overview():
    try:
        data = _policy_intelligence.load_policy_intelligence()
        return jsonify({
            "overview": data["overview"],
            "topics": data["topics"],
            "topic_ledgers": data.get("topic_ledgers", []),
            "impact_candidates": data["impact_candidates"],
            "change_records": data.get("change_records", []),
            "report_artifacts": data.get("report_artifacts", []),
        })
    except Exception as e:
        logger.error("policy intelligence overview 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/policy-intelligence/events")
@require_auth()
def policy_intelligence_events():
    try:
        return jsonify({"items": _policy_intelligence.load_policy_intelligence()["events"]})
    except Exception as e:
        logger.error("policy intelligence events 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/policy-intelligence/documents")
@require_auth()
def policy_intelligence_documents():
    try:
        return jsonify({"items": _policy_intelligence.load_policy_intelligence()["documents"]})
    except Exception as e:
        logger.error("policy intelligence documents 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/policy-intelligence/reports")
@require_auth()
def policy_intelligence_reports():
    try:
        return jsonify({"items": _policy_intelligence.load_policy_intelligence().get("report_artifacts", [])})
    except Exception as e:
        logger.error("policy intelligence reports 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/policy-intelligence/reports/<artifact_id>/download")
@require_auth()
def policy_intelligence_report_download(artifact_id):
    try:
        path = _policy_intelligence.resolve_report_artifact_path(artifact_id)
        response = send_file(path, as_attachment=True, download_name=path.name)
        response.headers["Cache-Control"] = "no-store, private, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        logger.error("policy intelligence report download 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/policy-intelligence/events/<event_id>")
@require_auth()
def policy_intelligence_event_detail(event_id):
    """단일 이벤트 상세 — 메일 본문 + 첨부 문서(추출텍스트/원본 가용성)."""
    try:
        return jsonify(_policy_intelligence.load_event_detail(event_id))
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        logger.error("policy intelligence event detail 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/policy-intelligence/documents/<doc_id>/text")
@require_auth()
def policy_intelligence_document_text(doc_id):
    """첨부 문서의 추출 텍스트(원본 파일 대신 안전한 텍스트 열람)."""
    try:
        filename, text = _policy_intelligence.resolve_document_text(doc_id)
        return jsonify({"id": doc_id, "filename": filename, "text": text})
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        logger.error("policy intelligence document text 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/policy-intelligence/documents/<doc_id>/download")
@require_auth()
def policy_intelligence_document_download(doc_id):
    """첨부 문서 원본 파일 다운로드."""
    try:
        filename, path = _policy_intelligence.resolve_document_file(doc_id)
        response = send_file(path, as_attachment=True, download_name=filename)
        response.headers["Cache-Control"] = "no-store, private, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        logger.error("policy intelligence document download 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/policy-intelligence/committee")
@require_auth()
def policy_intelligence_committee():
    """KRPIA 위원회 워크스페이스 — Monthly Meeting(월별 주제) + 4개 TF lane."""
    try:
        return jsonify(_policy_intelligence.load_committee_workspace())
    except Exception as e:
        logger.error("policy intelligence committee 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/policy-intelligence/search")
@require_auth()
def policy_intelligence_search():
    """정책/위원회 콘텐츠 키워드 검색(제목·주제·첨부 파일명·추출텍스트)."""
    try:
        q = request.args.get("q", "")
        limit = min(int(request.args.get("limit", 40)), 100)
        return jsonify(_policy_intelligence.search_policy(q, limit=limit))
    except Exception as e:
        logger.error("policy intelligence search 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/policy-intelligence/ingest-status")
@require_auth()
def policy_intelligence_ingest_status():
    try:
        root = _policy_intelligence._default_root()
        status_path = root / "manifests" / "latest_ingest_status.json"
        if not status_path.exists():
            return jsonify({"status": None})
        status = json.loads(status_path.read_text(encoding="utf-8"))
        safe_status = {k: v for k, v in status.items() if k != "manifest_path"}
        return jsonify(safe_status)
    except Exception as e:
        logger.error("policy intelligence ingest status 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.post("/api/admin/policy-intelligence/ingest")
@require_auth(role="admin")
def policy_intelligence_run_ingest():
    """Admin-only Gmail ingest for forwarded KRPIA/policy communications."""
    try:
        body = request.get_json(silent=True) or {}
        query = (body.get("query") or _policy_intelligence_ingest.DEFAULT_QUERY).strip()
        max_results = min(int(body.get("max_results") or body.get("max") or 20), 100)
        result = _policy_intelligence_ingest.run_ingest(query=query, max_results=max_results)
        dashboard_path = _policy_intelligence.write_dashboard_json(
            manifest_path=result["status"]["manifest_path"]
        )
        public = _policy_intelligence.load_policy_intelligence(
            manifest_path=result["status"]["manifest_path"]
        )
        return jsonify({
            "ok": True,
            "status": result["status"],
            "dashboard_json": str(dashboard_path),
            "overview": public["overview"],
        })
    except Exception as e:
        logger.error("policy intelligence ingest 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/reimbursement/reports")
@require_auth()
def reimb_reports_list():
    try:
        return jsonify({"items": _reimb_reports.list_reports(),
                        "inbox_dir": str(_reimb_reports.INBOX_DIR)})
    except Exception as e:
        logger.error("reimb reports list 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.delete("/api/admin/reimbursement/reports/<int:report_id>")
@require_auth(role="admin")
def reimb_report_delete(report_id: int):
    try:
        return jsonify(_reimb_reports.delete_report(report_id, actor=request.user.get("sub")))  # type: ignore[attr-defined]
    except LookupError as e:
        return jsonify({"error": str(e)}), 404


@app.get("/api/reimbursement/reports/<int:report_id>/pdf")
@require_auth()
def reimb_report_pdf(report_id: int):
    row = _reimb_reports.get_report(report_id)
    if not row:
        return jsonify({"error": "리포트 없음"}), 404
    # pdf_blob(DB) 우선, 없으면 파일 fallback — 배포 서버는 파일 없이 DB 만으로 서빙
    pdf_bytes = _reimb_reports.get_pdf_bytes(report_id)
    if not pdf_bytes:
        return jsonify({"error": "PDF 데이터 유실 (blob·파일 모두 없음)"}), 404
    from io import BytesIO
    return send_file(BytesIO(pdf_bytes), mimetype="application/pdf",
                     as_attachment=False, download_name=row["file_name"])


@app.post("/api/admin/reimbursement-reports/scan")
@require_auth(role="admin")
def reimb_reports_scan():
    """inbox 폴더 스캔 → 신규 PDF 전부 LLM 분석 + 등록."""
    try:
        results = _reimb_reports.scan_inbox()
        return jsonify({"results": results,
                        "ingested": sum(1 for r in results if r["status"] == "ingested")})
    except Exception as e:
        logger.error("reimb reports scan 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.post("/api/admin/reimbursement-reports/upload")
@require_auth(role="admin")
def reimb_reports_upload():
    """PDF 직접 업로드 → inbox 저장 → 즉시 인제스트."""
    f = request.files.get("file")
    if f is None or not (f.filename or "").lower().endswith(".pdf"):
        return jsonify({"error": "PDF 파일 필요 (multipart 'file')"}), 400
    try:
        _reimb_reports.ensure_schema()
        dest = _reimb_reports.INBOX_DIR / Path(f.filename).name
        f.save(str(dest))
        result = _reimb_reports.ingest_pdf(dest, source="upload")
        status_code = 200 if result["status"] in ("ingested", "duplicate") else 500
        return jsonify(result), status_code
    except Exception as e:
        logger.error("reimb report upload 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.post("/api/admin/reimbursement-reports/<int:report_id>/reanalyze")
@require_auth(role="admin")
def reimb_report_reanalyze(report_id: int):
    result = _reimb_reports.reanalyze(report_id)
    return jsonify(result), (200 if result.get("status") != "error" else 500)


# ──────────────────────────────────────────────────────────────────────────────
# Reimbursement Pipeline — 약평위·암질심 일정/파이프라인/차수 결과 + admin CRUD
#   비즈니스 로직: agents/reimb_pipeline.py (ValueError→400, LookupError→404)
# ──────────────────────────────────────────────────────────────────────────────

from agents import reimb_pipeline as _reimb_pipeline


def _reimb_pipeline_call(fn, *args, **kwargs):
    """공통 오류 매핑 래퍼."""
    try:
        return jsonify(fn(*args, **kwargs))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except LookupError as e:
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        logger.error("reimb pipeline 실패 (%s): %s", fn.__name__, e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/reimbursement/meetings")
@require_auth()
def reimb_pipeline_meetings():
    return _reimb_pipeline_call(
        lambda: {"items": _reimb_pipeline.list_meetings()})


@app.get("/api/reimbursement/pipeline")
@require_auth()
def reimb_pipeline_board():
    return _reimb_pipeline_call(_reimb_pipeline.get_pipeline)


@app.get("/api/reimbursement/meetings/<int:session_id>/results")
@require_auth()
def reimb_pipeline_meeting_results(session_id: int):
    return _reimb_pipeline_call(_reimb_pipeline.get_meeting_results, session_id)


@app.get("/api/reimbursement/nhis-negotiations")
@require_auth()
def reimb_nhis_negotiations():
    """건강보험공단 약가협상 공개자료 조회(아카이브 직접).
    params: status=completed|in_progress|all, list_type=신규|확대, q=제품/제약사 검색."""
    status = request.args.get("status", "completed")
    list_type = request.args.get("list_type") or None
    q = request.args.get("q") or None
    return _reimb_pipeline_call(
        _reimb_pipeline.list_nhis_negotiations, status, list_type, q)


@app.get("/api/admin/reimb-pipeline/nhis-unmatched")
@require_auth(role="admin")
def reimb_nhis_unmatched():
    """미매칭 NHIS 공개자료(audit) — 수동 등록 대상."""
    return _reimb_pipeline_call(_reimb_pipeline.list_nhis_unmatched)


@app.get("/api/admin/reimb-pipeline/drugs")
@require_auth(role="admin")
def reimb_pipeline_admin_drugs_list():
    return _reimb_pipeline_call(
        lambda: {"items": _reimb_pipeline.list_drugs_admin()})


@app.post("/api/admin/reimb-pipeline/drugs")
@require_auth(role="admin")
def reimb_pipeline_admin_drug_create():
    return _reimb_pipeline_call(
        _reimb_pipeline.create_drug, request.get_json(silent=True) or {})


@app.patch("/api/admin/reimb-pipeline/drugs/<int:drug_id>")
@require_auth(role="admin")
def reimb_pipeline_admin_drug_update(drug_id: int):
    return _reimb_pipeline_call(
        _reimb_pipeline.update_drug, drug_id, request.get_json(silent=True) or {})


@app.delete("/api/admin/reimb-pipeline/drugs/<int:drug_id>")
@require_auth(role="admin")
def reimb_pipeline_admin_drug_delete(drug_id: int):
    return _reimb_pipeline_call(_reimb_pipeline.delete_drug, drug_id)


@app.post("/api/admin/reimb-pipeline/drugs/<int:drug_id>/events")
@require_auth(role="admin")
def reimb_pipeline_admin_event_add(drug_id: int):
    return _reimb_pipeline_call(
        _reimb_pipeline.add_event, drug_id, request.get_json(silent=True) or {})


@app.delete("/api/admin/reimb-pipeline/events/<int:event_id>")
@require_auth(role="admin")
def reimb_pipeline_admin_event_delete(event_id: int):
    return _reimb_pipeline_call(_reimb_pipeline.delete_event, event_id)


@app.patch("/api/admin/reimb-pipeline/sessions/<int:session_id>")
@require_auth(role="admin")
def reimb_pipeline_admin_session_update(session_id: int):
    return _reimb_pipeline_call(
        _reimb_pipeline.update_session, session_id,
        request.get_json(silent=True) or {})


@app.post("/api/admin/reimb-pipeline/sessions")
@require_auth(role="admin")
def reimb_pipeline_admin_session_create():
    return _reimb_pipeline_call(
        _reimb_pipeline.create_session, request.get_json(silent=True) or {})


# 등재 차수(listing round) — 브랜드 1 : N 차수, 이벤트·공단 협상 행 연결 (agents/reimb_pipeline 차수 섹션)
@app.post("/api/admin/reimb-pipeline/drugs/<int:drug_id>/rounds")
@require_auth(role="admin")
def reimb_pipeline_admin_round_create(drug_id: int):
    return _reimb_pipeline_call(
        _reimb_pipeline.create_round, drug_id, request.get_json(silent=True) or {})


@app.patch("/api/admin/reimb-pipeline/rounds/<int:round_id>")
@require_auth(role="admin")
def reimb_pipeline_admin_round_update(round_id: int):
    return _reimb_pipeline_call(
        _reimb_pipeline.update_round, round_id, request.get_json(silent=True) or {})


@app.delete("/api/admin/reimb-pipeline/rounds/<int:round_id>")
@require_auth(role="admin")
def reimb_pipeline_admin_round_delete(round_id: int):
    return _reimb_pipeline_call(_reimb_pipeline.delete_round, round_id)


@app.post("/api/admin/reimb-pipeline/rounds/<int:round_id>/events")
@require_auth(role="admin")
def reimb_pipeline_admin_round_link_event(round_id: int):
    return _reimb_pipeline_call(
        _reimb_pipeline.link_event_admin, round_id, request.get_json(silent=True) or {})


@app.delete("/api/admin/reimb-pipeline/rounds/<int:round_id>/events/<int:event_id>")
@require_auth(role="admin")
def reimb_pipeline_admin_round_unlink_event(round_id: int, event_id: int):
    return _reimb_pipeline_call(_reimb_pipeline.unlink_event_admin, round_id, event_id)


@app.put("/api/admin/reimb-pipeline/nhis/<int:nhis_id>/round")
@require_auth(role="admin")
def reimb_pipeline_admin_nhis_round(nhis_id: int):
    return _reimb_pipeline_call(
        _reimb_pipeline.set_nhis_round_admin, nhis_id, request.get_json(silent=True) or {})


# ──────────────────────────────────────────────────────────────────────────────
# Access Insight — 미디어 signal momentum 집계 + journey/leaderboard (Phase 4 S2)
#   가설: 위원회(암질심/약평위) 세션 직전 signal 밀도 ↑ → 등재 가능성 ↑
#   집계 로직: agents/access_insight/aggregate.py (READ-ONLY, DB 는 S1 백필 데이터)
# ──────────────────────────────────────────────────────────────────────────────

from agents import access_insight as _access_insight
from agents.access_insight.aggregate import score_bands as _ai_score_bands


@app.get("/api/access-insight/leaderboard")
@require_auth()
def access_insight_leaderboard():
    try:
        window_days = request.args.get("window_days", default=90, type=int)
        limit = request.args.get("limit", default=30, type=int)
        # B6 — ?class=oncology|general 항암/일반 필터 (미지정 시 전체).
        drug_class = request.args.get("class", default=None, type=str)
        items = _access_insight.leaderboard(
            window_days=window_days, limit=limit, drug_class=drug_class
        )
        # A3 — score_bands: 프론트 legend/tooltip 이 예측 버킷(HIGH/MEDIUM)과
        # 동일 임계값을 쓰도록 단일 소스로 노출.
        return jsonify({"items": items, "score_bands": _ai_score_bands()})
    except Exception as e:
        logger.error("access_insight_leaderboard 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/access-insight/drugs")
@require_auth()
def access_insight_drugs():
    try:
        return jsonify({"items": _access_insight.list_drugs_with_signals()})
    except Exception as e:
        logger.error("access_insight_drugs 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/access-insight/drug/<int:drug_id>")
@require_auth()
def access_insight_drug_detail(drug_id: int):
    try:
        window_days = request.args.get("window_days", default=90, type=int)
        momentum = _access_insight.drug_momentum(drug_id, window_days=window_days)
        journey = _access_insight.journey(drug_id)
        return jsonify(
            {"momentum": momentum, "journey": journey, "score_bands": _ai_score_bands()}
        )
    except ValueError as e:
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        logger.error("access_insight_drug_detail 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


# ──────────────────────────────────────────────────────────────────────────────
# Access Insight — 신호 라벨 lexicon admin CRUD (B7)
#   amjilsim_signature_lexicon: classify.classify_signal_type() 가 priority 순
#   first-match 로 소비. write 시 lexicon 캐시 무효화 → 다음 분류부터 즉시 반영.
#   (재분류는 --reclassify-signals-now 또는 별도 트리거로 기존 행 UPDATE.)
# ──────────────────────────────────────────────────────────────────────────────
from agents.access_insight import classify as _ai_classify

_LEXICON_DB = str(_ai_classify.DEFAULT_DB_PATH)


def _lexicon_conn():
    import sqlite3 as _sqlite3
    c = _sqlite3.connect(_LEXICON_DB)
    c.row_factory = _sqlite3.Row
    _ai_classify.ensure_lexicon_schema(c)
    return c


@app.get("/api/admin/signal-lexicon")
@require_auth(role="admin")
def signal_lexicon_list():
    try:
        conn = _lexicon_conn()
        try:
            rows = conn.execute(
                "SELECT token, category, signal_type, weight, "
                "COALESCE(priority,100) AS priority, COALESCE(is_active,1) AS is_active, "
                "COALESCE(match_mode,'substring') AS match_mode, notes "
                "FROM amjilsim_signature_lexicon "
                "ORDER BY COALESCE(priority,100) ASC, token ASC"
            ).fetchall()
        finally:
            conn.close()
        return jsonify({"items": [dict(r) for r in rows]})
    except Exception as e:
        logger.error("signal_lexicon_list 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.post("/api/admin/signal-lexicon")
@require_auth(role="admin")
def signal_lexicon_create():
    try:
        body = request.get_json(silent=True) or {}
        token = (body.get("token") or "").strip()
        signal_type = (body.get("signal_type") or "").strip()
        if not token or not signal_type:
            return jsonify({"error": "token 과 signal_type 은 필수"}), 400
        conn = _lexicon_conn()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO amjilsim_signature_lexicon "
                "(token, category, signal_type, weight, priority, is_active, match_mode, "
                " last_calibrated_at, notes) VALUES (?,?,?,?,?,?,?, datetime('now'), ?)",
                (
                    token,
                    (body.get("category") or "custom"),
                    signal_type,
                    float(body.get("weight", 1.0)),
                    int(body.get("priority", 100)),
                    int(body.get("is_active", 1)),
                    (body.get("match_mode") or "substring"),
                    body.get("notes"),
                ),
            )
            conn.commit()
        finally:
            conn.close()
        _ai_classify.invalidate_lexicon_cache(_LEXICON_DB)
        return jsonify({"ok": True, "token": token})
    except Exception as e:
        logger.error("signal_lexicon_create 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.patch("/api/admin/signal-lexicon/<path:token>")
@require_auth(role="admin")
def signal_lexicon_update(token: str):
    try:
        body = request.get_json(silent=True) or {}
        fields = {
            k: body[k]
            for k in ("category", "signal_type", "weight", "priority", "is_active",
                      "match_mode", "notes")
            if k in body
        }
        if not fields:
            return jsonify({"error": "수정할 필드 없음"}), 400
        sets = ", ".join(f"{k}=?" for k in fields)
        conn = _lexicon_conn()
        try:
            cur = conn.execute(
                f"UPDATE amjilsim_signature_lexicon SET {sets}, "
                "last_calibrated_at=datetime('now') WHERE token=?",
                (*fields.values(), token),
            )
            conn.commit()
            n = cur.rowcount
        finally:
            conn.close()
        if not n:
            return jsonify({"error": "token 없음"}), 404
        _ai_classify.invalidate_lexicon_cache(_LEXICON_DB)
        return jsonify({"ok": True, "token": token})
    except Exception as e:
        logger.error("signal_lexicon_update 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.delete("/api/admin/signal-lexicon/<path:token>")
@require_auth(role="admin")
def signal_lexicon_delete(token: str):
    try:
        conn = _lexicon_conn()
        try:
            cur = conn.execute(
                "DELETE FROM amjilsim_signature_lexicon WHERE token=?", (token,)
            )
            conn.commit()
            n = cur.rowcount
        finally:
            conn.close()
        if not n:
            return jsonify({"error": "token 없음"}), 404
        _ai_classify.invalidate_lexicon_cache(_LEXICON_DB)
        return jsonify({"ok": True, "token": token})
    except Exception as e:
        logger.error("signal_lexicon_delete 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


# ──────────────────────────────────────────────────────────────────────────────
# Competitor News Archive — Tier 1 전문지 6개월 수집 + 1년 누적
#   브랜드 레지스트리/Tier 매핑: agents/competitor_news_agent.py / config/media_tiers.json
# ──────────────────────────────────────────────────────────────────────────────

from agents import competitor_news_agent as _comp_news

_comp_news.ensure_schema()


@app.get("/api/competitor-news")
@require_auth()
def competitor_news_list():
    """뉴스 아카이브 조회. ?brand= &company= &tier= &days= &limit="""
    brand = request.args.get("brand") or None
    company = request.args.get("company") or None
    tier = request.args.get("tier", type=int)
    days = request.args.get("days", type=int)
    limit = request.args.get("limit", default=100, type=int)
    try:
        return jsonify({"items": _comp_news.list_news(brand, company, tier, days, limit)})
    except Exception as e:
        logger.error("competitor-news list 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.get("/api/competitor-news/brands")
@require_auth()
def competitor_news_brands():
    """추적 브랜드 레지스트리 + 보유 뉴스 수 (필터 UI 용)."""
    return jsonify({"brands": _comp_news.brand_registry(), "stats": _comp_news.stats()})


@app.post("/api/admin/competitor-news/crawl")
@require_auth(role="admin")
def competitor_news_crawl():
    """Tier 1 경쟁사 뉴스 수집 트리거. body: {lookback_days?, t1_only?, brands?[]}"""
    body = request.get_json(silent=True) or {}
    look = int(body.get("lookback_days") or _comp_news.DEFAULT_LOOKBACK_DAYS)
    t1_only = bool(body.get("t1_only", True))
    brands = body.get("brands") or None
    try:
        return jsonify(_comp_news.crawl(lookback_days=look, t1_only=t1_only, brands=brands))
    except Exception as e:
        logger.error("competitor-news crawl 실패: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


# ──────────────────────────────────────────────────────────────────────────────
# 헬스체크
# ──────────────────────────────────────────────────────────────────────────────

_PROCESS_STARTED_AT = time.time()


def _health_db_ok() -> bool:
    try:
        conn = db._connect()
        try:
            conn.execute("SELECT 1").fetchone()
        finally:
            conn.close()
        return True
    except Exception as e:
        logger.error("health: DB 접근 실패: %s", e)
        return False


def _health_record_scheduler_stale(status: dict) -> None:
    """heartbeat stale 을 원장에 하루 1건 남긴다 — Fly 가 재시작해도 '그런 일이 있었다' 가 원장에 보이게. 실패는 삼킨다."""
    try:
        from agents.agent_tasks import heartbeat as _hb
        from agents.agent_tasks.jobs import resolve_db_path
        from agents.agent_tasks.signals import record_job_failure
        age = status.get("age_s")
        seen = f"age={age}s (>{_hb.STALE_AFTER_S}s)" if age is not None else "파일 없음 (부팅 유예 경과)"
        record_job_failure("scheduler_heartbeat", f"heartbeat {seen} — 스케줄러 정지/hang 의심",
                           db_path=resolve_db_path())
    except Exception as e:
        logger.warning("health: heartbeat stale 신호 기록 실패: %s", e)


@app.get("/api/health")
def health():
    """생존 헬스 (fly.toml [[http_service.checks]] 가 30초마다 친다).

    **503 은 DB 접근 불가 때만.** Fly 는 check 실패를 머신 unhealthy 로 처리해 프록시 라우팅에서 빼지만 자동 재시작은
    보장하지 않는다 — 스케줄러 hang(배경 작업 문제)에 503 을 내면 웹은 멀쩡한데 사용자에게 사이트가 안 보이는 상태로
    사람이 손쓸 때까지 남는다. 그래서 heartbeat stale 은 200 + status='degraded' + 원장 과제(하루 1건)로만 알린다.
    DB 불가는 어차피 어떤 요청도 처리 못 하므로 503 으로 두어, 볼륨·마운트가 깨진 배포가 롤아웃에서 실패(롤백)하게 한다.
    부팅 유예(BOOT_GRACE_S=5분) 안에는 heartbeat 가 없거나 옛것이어도 stale 로 보지 않는다(배포 직후 오탐 방지).
    원장 기록·job run 조회 실패는 응답을 바꾸지 않는다(신호 경계).
    """
    from agents.agent_tasks import heartbeat as _hb
    from agents.agent_tasks.jobs import recent_job_runs
    db_ok = _health_db_ok()
    st = _hb.heartbeat_status(now=time.time(), process_started_at=_PROCESS_STARTED_AT, path=_hb.HEARTBEAT_PATH)
    failed: list[str] = []
    try:
        failed = [r["job_id"] for r in recent_job_runs(hours=24) if not r["ok"]]
    except Exception as e:
        logger.warning("health: job run 조회 실패: %s", e)
    body = {
        "status": "ok" if (db_ok and not st["stale"]) else "degraded",
        "db_ok": db_ok,
        "scheduler_heartbeat_age_s": st["age_s"],
        "scheduler_stale": st["stale"],
        "frontend_build": (_SPA_DIR / "index.html").exists(),
        "jobs_failed_24h": failed,
        "available_countries": AVAILABLE_COUNTRIES,
    }
    if st["stale"]:
        _health_record_scheduler_stale(st)
    # status='degraded' 는 stale 도 포함하지만, HTTP 코드는 DB 불가에만 503 (위 docstring 근거)
    return jsonify(body), (200 if db_ok else 503)


if __name__ == "__main__":
    # 로컬 기본 127.0.0.1 — 컨테이너/배포에서는 HOST=0.0.0.0 환경변수로 오버라이드
    _host = os.environ.get("HOST", "127.0.0.1")
    _port = int(os.environ.get("PORT", "5001"))
    logger.info("대쉬보드 API 서버 시작: http://%s:%d", _host, _port)
    app.run(host=_host, port=_port, debug=False)
