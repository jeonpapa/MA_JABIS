"""MarketIntelligenceAgent — 약가 변동 사유 분석 메인 클래스.

주요 진입점: `analyze_price_change()` — 2단계 엔진(Perplexity → Naver+GPT-4o),
심층 리서치 에스컬레이션, rule enforcement, 캐시 저장.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Optional

from .llm import (
    openai_analyze,
    perplexity_analyze,
    synthesize_reason,
)
from .media import MEDIA_DB, score_source
from .mechanisms import classify_mechanism
from .naver import collect_news
from .rules_engine import BASE_DIR, MI_RULES_TEXT, enforce_rules, window_bounds

logger = logging.getLogger(__name__)


def apply_calibrated_weights() -> None:
    """MediaCalibrator 최신 결과가 있으면 MEDIA_DB weight 를 인메모리 갱신."""
    try:
        from agents.media_calibrator import get_calibrated_weights
        calibrated = get_calibrated_weights()
        if not calibrated:
            return
        updated = []
        for name, new_w in calibrated.items():
            if name in MEDIA_DB:
                old_w = MEDIA_DB[name]["weight"]
                if abs(new_w - old_w) > 0.01:
                    MEDIA_DB[name]["weight"] = new_w
                    updated.append(f"{name}: {old_w:.2f}→{new_w:.2f}")
        if updated:
            logger.info("[MI Agent] 캘리브레이션 가중치 적용: %s", ", ".join(updated))
        else:
            logger.debug("[MI Agent] 캘리브레이션 적용 — 변동 없음")
    except Exception as e:
        logger.debug("[MI Agent] 캘리브레이션 로드 건너뜀: %s", e)


class MarketIntelligenceAgent:
    """한국 의약전문 뉴스 매체 기반 약가 변동 사유 분석.

    초기화 시 최신 MediaCalibrator 결과를 자동으로 MEDIA_DB 에 반영.

    사용 예시:
        agent = MarketIntelligenceAgent()
        result = agent.analyze_price_change(
            drug_ko="키트루다주",
            ingredient_ko="펨브롤리주맙,유전자재조합",
            change_date="2022.03.01",
            delta_pct=-25.61,
        )
    """

    def __init__(self, cache_dir: Optional[Path] = None):
        # 파일 캐시(legacy fallback) — 신규 저장은 DB 우선
        self.cache_dir = cache_dir or BASE_DIR / "data" / "dashboard" / "reason_cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        # 영구 캐시는 메인 DB 테이블 (배포 시 컨테이너 재시작에도 보존 — feedback_cache_db_first)
        self._db_path = BASE_DIR / "data" / "db" / "drug_prices.db"
        self._ensure_cache_table()
        apply_calibrated_weights()

    def _ensure_cache_table(self) -> None:
        try:
            with sqlite3.connect(str(self._db_path)) as conn:
                conn.execute(
                    """CREATE TABLE IF NOT EXISTS change_reason_cache (
                        cache_key   TEXT PRIMARY KEY,
                        drug        TEXT,
                        change_date TEXT,
                        result_json TEXT NOT NULL,
                        created_at  TEXT
                    )""")
                conn.commit()
        except Exception as e:
            logger.warning("[MI Agent] change_reason_cache 테이블 보장 실패: %s", e)

    def _cache_key(self, drug_ko: str, change_date: str) -> str:
        return re.sub(r"[^\w]", "_", f"MI_{drug_ko}_{change_date}")

    def _cache_path(self, drug_ko: str, change_date: str) -> Path:
        return self.cache_dir / f"{self._cache_key(drug_ko, change_date)}.json"

    def get_cached(self, drug_ko: str, change_date: str) -> Optional[dict]:
        """영구 캐시 조회 — DB 우선, 미스 시 legacy 파일 fallback."""
        key = self._cache_key(drug_ko, change_date)
        try:
            with sqlite3.connect(str(self._db_path)) as conn:
                row = conn.execute(
                    "SELECT result_json FROM change_reason_cache WHERE cache_key = ?",
                    (key,)).fetchone()
            if row:
                data = json.loads(row[0])
                data["cached"] = True
                return data
        except Exception as e:
            logger.debug("[MI Agent] DB 캐시 조회 실패: %s", e)
        # legacy 파일 fallback (기존 *.json) — 발견 시 그대로 반환(다음 save 시 DB 승격)
        path = self._cache_path(drug_ko, change_date)
        if path.exists():
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            data["cached"] = True
            return data
        return None

    def save_cache(self, drug_ko: str, change_date: str, result: dict) -> None:
        """영구 캐시 저장 — DB upsert (배포 보존). 파일도 호환 위해 병행 기록."""
        key = self._cache_key(drug_ko, change_date)
        try:
            with sqlite3.connect(str(self._db_path)) as conn:
                conn.execute(
                    """INSERT OR REPLACE INTO change_reason_cache
                       (cache_key, drug, change_date, result_json, created_at)
                       VALUES (?,?,?,?,?)""",
                    (key, drug_ko, change_date,
                     json.dumps(result, ensure_ascii=False),
                     datetime.now().isoformat(timespec="seconds")))
                conn.commit()
        except Exception as e:
            logger.warning("[MI Agent] DB 캐시 저장 실패: %s", e)
        try:
            with open(self._cache_path(drug_ko, change_date), "w", encoding="utf-8") as f:
                json.dump(result, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def analyze_price_change(
        self,
        drug_ko: str,
        ingredient_ko: str,
        change_date: str,
        delta_pct: Optional[float] = None,
        drug_en: str = "",
        ingredient_en: str = "",
        force_refresh: bool = False,
        insurance_code: str = "",
    ) -> dict:
        """2단계 엔진: Perplexity → Naver+GPT-4o 폴백 → 캐시 저장.

        insurance_code 전달 시 가격 history 산수 분석 (KR-RULE-009 stage 매칭) 우선 적용.
        """
        if not force_refresh:
            cached = self.get_cached(drug_ko, change_date)
            if cached:
                return cached

        logger.info("[MI Agent] 분석 시작: %s %s (δ%s%%)", drug_ko, change_date, delta_pct)

        # ── Pre-LLM: 가격 시계열 KR-RULE-009 stage 산수 매칭 ────────────────
        # insurance_code 있으면 가격 history 의 LOE 패턴 검출 → mechanism 결정적 부여.
        loe_detection = None
        if insurance_code:
            try:
                from agents.db import DrugPriceDB
                from .loe_pattern import detect_loe_stage
                from .rules_engine import BASE_DIR
                db = DrugPriceDB(BASE_DIR / "data" / "db" / "drug_prices.db")
                history = db.get_price_history(insurance_code)
                if history:
                    loe_detection = detect_loe_stage(history, change_date)
                    if loe_detection.matched:
                        logger.info(
                            "[MI Agent] LOE pattern matched — %s (ratio=%.4f, %s)",
                            loe_detection.stage_label, loe_detection.actual_ratio,
                            loe_detection.kr_rule,
                        )
            except Exception as e:
                logger.warning("[MI Agent] LOE pattern detection 실패: %s", e)

        try:
            dt = datetime.strptime(change_date, "%Y.%m.%d")
        except ValueError:
            try:
                dt = datetime.strptime(change_date[:7], "%Y.%m")
            except ValueError:
                dt = datetime.now()

        # ── 1단계: Perplexity sonar-pro ─────────────────────────────────────
        result = perplexity_analyze(drug_ko, ingredient_ko, change_date, delta_pct)

        if result:
            refs = result.get("references", [])
            tier_counts: dict = {}
            for ref in refs:
                sc = score_source(ref.get("url", ""))
                t  = sc["tier"]
                tier_counts[t] = tier_counts.get(t, 0) + 1

            result["analysis_meta"] = {
                "source":            "perplexity-sonar-pro",
                "total_articles":    len(refs),
                "tier_a_count":      tier_counts.get("A", 0),
                "tier_b_count":      tier_counts.get("B", 0),
                "tier_c_count":      tier_counts.get("C", 0),
                "detected_mechanisms": (
                    [result["mechanism_label"]] if result.get("mechanism_label") else []
                ),
                "top_media": [
                    {"media": r.get("media", "기타"), "weight": r.get("weight", 0.5)}
                    for r in sorted(refs, key=lambda x: -x.get("weight", 0))[:5]
                ],
            }
            result = self._deep_research_if_low(result, drug_ko, ingredient_ko, change_date, delta_pct)
            result = enforce_rules(result, change_date, delta_pct=delta_pct)

            # 전문지 다양성 강화: refs 5건 미만이거나 Tier A 매체 부족 시 Naver 로 보강.
            # (이전: refs<=1 or mechanism=unknown 만 보강 → 전문지 1~2건만 노출되는 경우 다수)
            tier_a_refs = sum(1 for r in (result.get("references") or [])
                              if (r.get("weight") or 0) >= 2.5)
            if (
                len(result.get("references") or []) < 5
                or tier_a_refs < 2
                or (result.get("mechanism") or "unknown") in ("unknown", "", None)
            ):
                logger.info(
                    "[MI Agent] refs=%d, Tier A=%d → Naver 보강 시도",
                    len(result.get("references") or []), tier_a_refs,
                )
                result = self._augment_with_naver(result, drug_ko, ingredient_ko, change_date, delta_pct)
                result = enforce_rules(result, change_date, delta_pct=delta_pct)

            # LOE 산수 매칭 시 mechanism 강제 부여 (LLM stochastic 실패 우회)
            result = self._apply_loe_override(result, loe_detection)
            # 약평위 '확대' 통과 교차검증 — 적응증 확대 HIRA 공식 권위 근거 보강
            result = self._apply_committee_evidence(result, drug_ko, change_date)

            # RSA 키워드 자동 검출 — registry 미등록 약제에서 RSA 단서 발견 시 후보 flag
            self._detect_rsa_signal(result, drug_ko)

            result["cached"] = False
            self.save_cache(drug_ko, change_date, result)
            return result

        # ── 2단계: Naver + GPT-4o 폴백 ──────────────────────────────────────
        logger.info("[MI Agent] Naver+GPT-4o 폴백 실행")
        articles   = collect_news(drug_ko, ingredient_ko, dt)
        all_text   = " ".join(f"{a['title']} {a.get('snippet','')}" for a in articles)
        mechanisms = classify_mechanism(all_text)
        logger.info("[MI Agent] 탐지 기전: %s", [m["label"] for m in mechanisms])

        result = openai_analyze(drug_ko, change_date, delta_pct, articles, mechanisms)

        tier_counts = {}
        for a in articles:
            t = a.get("tier", "other")
            tier_counts[t] = tier_counts.get(t, 0) + 1

        result["analysis_meta"] = {
            "source":            "naver+gpt-4o",
            "total_articles":    len(articles),
            "tier_a_count":      tier_counts.get("A", 0),
            "tier_b_count":      tier_counts.get("B", 0),
            "tier_c_count":      tier_counts.get("C", 0),
            "detected_mechanisms": [m["label"] for m in mechanisms],
            "top_media": [
                {"media": a["media_name"], "weight": a["weight"]}
                for a in sorted(articles, key=lambda x: -x.get("weight", 0))[:5]
            ],
        }
        result = enforce_rules(result, change_date, delta_pct=delta_pct)
        result = self._deep_research_if_low(result, drug_ko, ingredient_ko, change_date, delta_pct)
        result = enforce_rules(result, change_date, delta_pct=delta_pct)
        result = self._apply_loe_override(result, loe_detection)
        result = self._apply_committee_evidence(result, drug_ko, change_date)
        result["cached"] = False
        self.save_cache(drug_ko, change_date, result)
        return result

    @staticmethod
    def _detect_rsa_signal(result: dict, drug_ko: str) -> None:
        """변동사유 분석 텍스트에서 RSA 단서 검출 → registry 미등록 시 후보 flag.

        registry 등록 자산은 skip. references title + reason 본문에서 RSA 키워드 1개 이상
        매치되면 result["rsa_candidate"] = {brand, signals, hint_type} 첨부.
        """
        try:
            from agents.kr_rsa_registry import lookup_rsa
            existing = lookup_rsa(drug_ko)
            if existing:  # 이미 registry 에 있음 — flag 불필요
                return
        except Exception:
            pass

        # 검색 텍스트 풀 — reason + evidence_summary + 참고문헌 title
        haystack = " ".join([
            (result.get("reason") or ""),
            (result.get("evidence_summary") or ""),
            *[(r.get("title") or "") for r in (result.get("references") or [])],
        ]).lower()

        # RSA 단서 키워드 (가중치 표시 위해 hint_type 추정)
        signals: list[str] = []
        type_hints: dict[str, list[str]] = {
            "refund":          ["환급형", "환급제", "refund"],
            "expenditure_cap": ["총액제한", "expenditure cap", "총액제한형"],
            "utilization":     ["사용량-약가 연동", "사용량 연동", "pva"],
            "conditional":     ["조건부 급여", "조건부 등재"],
            "combined":        ["환급형+", "환급+총액", "복합 위험분담", "rsa 복합"],
        }
        # 우선 일반 RSA 단어 검출
        for kw in ("위험분담", "rsa", "risk-sharing", "위험분담제"):
            if kw in haystack:
                signals.append(kw)
                break
        if not signals:
            return  # RSA 언급 없음

        # 유형 hint 추정 (검출된 첫 type)
        hint_type = None
        for typ, kws in type_hints.items():
            if any(kw in haystack for kw in kws):
                hint_type = typ
                break

        result["rsa_candidate"] = {
            "brand": drug_ko,
            "signals_detected": signals,
            "hint_type": hint_type,
            "note": "MI agent 변동사유 분석에서 RSA 단서 검출 — registry 미등록 상태. 사용자 확인 후 등록 권장.",
        }
        logger.info(
            "[MI Agent] RSA 후보 검출: %s (signals=%s, hint=%s)",
            drug_ko, signals, hint_type,
        )

    @staticmethod
    def _apply_loe_override(result: dict, loe_detection) -> dict:
        """가격 시계열 산수 매칭 결과를 LLM result 에 강제 적용.

        KR-RULE-009 stage 가 매칭되면 mechanism = patent_expiration 으로 override.
        LLM 이 다른 라벨 추정해도 산수가 우선 — stochastic 실패 안전망.
        """
        if not loe_detection or not getattr(loe_detection, "matched", False):
            return result
        result["mechanism"] = "patent_expiration"
        result["mechanism_label"] = "특허 만료"
        result["confidence"] = "high"
        # reason 본문 prepend (LLM 작성 reason 보존하되 산수 분석을 앞에 붙임)
        anchor_text = loe_detection.to_reason_text()
        existing_reason = (result.get("reason") or "").strip()
        result["reason"] = anchor_text + ("\n\n" + existing_reason if existing_reason else "")
        # notes 에 LOE 적용 사실 기록
        existing_notes = (result.get("notes") or "").strip()
        loe_note = f"[LOE override] 가격 산수 → {loe_detection.kr_rule} {loe_detection.stage_label}"
        result["notes"] = (existing_notes + " · " + loe_note).strip(" ·") if existing_notes else loe_note
        return result

    # ── 약평위 통과 교차검증 (적응증 확대 권위 근거) ─────────────────────────────
    @staticmethod
    def _brand_base(name: str) -> str:
        """제품명 → 브랜드 베이스 (괄호 성분·함량·제형 suffix 제거). 매칭용."""
        b = re.sub(r"\(.*?\)", "", name or "")
        b = re.sub(
            r"(정|주사|주|캡슐|액|시럽|서방정|필름코팅정|흡입제|흡입액|점안액)?\s*"
            r"\d[\d./·,~]*\s*(mg|밀리그램|㎎|g|그램|㎍|ug|mcg|mL|밀리리터|%|IU)?.*$",
            "", b)
        b = re.sub(r"(주사|주|정|캡슐|액|시럽)$", "", b).strip()
        return b

    def _committee_indication_evidence(self, drug_ko: str, change_date: str) -> Optional[dict]:
        """약평위 '확대' 통과 이력 교차검증 — 적응증 확대 기전의 HIRA 공식 권위 근거.

        amjilsim_drugs(listing_type='확대', yakpyungwi_pass_date) 중 브랜드 일치 +
        통과일이 변동일 ±6개월 윈도우 내면 매칭 (LOE 특허 산수처럼 결정적 근거).
        """
        base = self._brand_base(drug_ko)
        if len(base) < 2:
            return None
        # 2026-12-01(개선요청 #7, rules §2-A): 원인 사건은 변동일 이전이어야 한다 — 창 = [변동일-12개월, 변동일].
        # (이전: ±6개월이라 변동일 이후 통과도 '원인' 으로 붙었다.)
        wf, _, _, _ = window_bounds(change_date, months=12)
        try:
            wt = datetime.strptime(change_date, "%Y.%m.%d")
        except Exception:
            wt = None
        if not wf or not wt:
            return None
        try:
            with sqlite3.connect(str(self._db_path)) as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    """SELECT d.brand_kr, d.indication, d.yakpyungwi_pass_date,
                              q.evidence_url, s.ordinal_official, s.ordinal_assumed
                       FROM amjilsim_drugs d
                       LEFT JOIN amjilsim_drug_queue_status q
                         ON q.drug_id = d.drug_id AND q.committee_type='YAKPYUNGWI'
                            AND q.queue_state='APPROVED'
                       LEFT JOIN amjilsim_sessions s ON s.session_id = q.session_id
                       WHERE d.listing_type='확대' AND d.yakpyungwi_pass_date IS NOT NULL"""
                ).fetchall()
        except Exception as e:
            logger.debug("[MI Agent] 약평위 교차검증 조회 실패: %s", e)
            return None
        for r in rows:
            cb = self._brand_base(r["brand_kr"])
            if len(cb) < 2 or not (base in cb or cb in base):
                continue
            try:
                pd = datetime.strptime(r["yakpyungwi_pass_date"], "%Y-%m-%d")
            except Exception:
                continue
            if wf <= pd <= wt:
                return {
                    "brand": r["brand_kr"], "pass_date": r["yakpyungwi_pass_date"],
                    "indication": r["indication"],
                    "cycle": r["ordinal_official"] or r["ordinal_assumed"],
                    "evidence_url": r["evidence_url"],
                }
        return None

    def _apply_committee_evidence(self, result: dict, drug_ko: str, change_date: str) -> dict:
        """약평위 확대 통과 매칭 시 권위 근거 ref 추가 + (불확실 시) 적응증 확대 기전 보정."""
        ev = self._committee_indication_evidence(drug_ko, change_date)
        if not ev:
            return result
        pub = ev["pass_date"].replace("-", ".")  # YYYY.MM.DD (윈도우 게이트 호환)
        cycle_txt = f"{ev['cycle']}차 " if ev["cycle"] else ""
        # HIRA 공식(brdBltNo) vs 매체 보도 구분 — date_source 정직성 (CLAUDE.md)
        ev_url = ev.get("evidence_url") or ""
        hira_official = ev_url.startswith("HIRA")
        media = "약평위 (HIRA 공식)" if hira_official else "약평위 (매체 보도)"
        weight, tier = (3.0, "A") if hira_official else (2.0, "B")
        ref = {
            "url": "", "title": f"약평위 {cycle_txt}적응증 확대 통과(급여 적정성 인정): {ev.get('indication') or ''}".strip(),
            "media": media, "weight": weight, "tier": tier,
            "published_at": pub, "source_note": ev_url or "HIRA 약제급여평가위원회",
        }
        refs = result.get("references") or []
        if not any(r.get("media") == ref["media"] and r.get("published_at") == pub for r in refs):
            refs.insert(0, ref)
        result["references"] = refs

        verify_txt = "HIRA 공식" if hira_official else "매체 보도(HIRA 본문 미verified)"
        note = (f"[약평위 교차검증] {ev['brand']} {cycle_txt}약평위 적응증 확대 통과"
                f"({ev['pass_date']}, {verify_txt}) — 변동일 이전 12개월 내")
        mech = (result.get("mechanism") or "unknown").lower()
        if mech in ("unknown", "", "indication_expansion"):
            result["mechanism"] = "indication_expansion"
            result["mechanism_label"] = "적응증 확대"
            # HIRA 공식 통과 → high, 매체 보도 → medium (날조 방지)
            result["confidence"] = "high" if hira_official else "medium"
            existing = (result.get("reason") or "").strip()
            anchor = (f"변동일 이전 약평위 {cycle_txt}적응증 확대 통과(급여 적정성 인정, {ev['pass_date']})가 "
                      f"확인됨 — 이후 사용범위 확대 협상에 따른 약가 조정으로 판단.")
            result["reason"] = anchor + ("\n\n" + existing if existing else "")
        else:
            note += " (기전은 기존 분류 유지 — 근거만 보강)"
        existing_notes = (result.get("notes") or "").strip()
        result["notes"] = (existing_notes + " · " + note).strip(" ·") if existing_notes else note
        return result

    def _augment_with_naver(
        self,
        result: dict,
        drug_ko: str,
        ingredient_ko: str,
        change_date: str,
        delta_pct: Optional[float],
    ) -> dict:
        """Perplexity weak refs(0~1건) 시 Naver 뉴스로 보강."""
        try:
            dt = datetime.strptime(change_date, "%Y.%m.%d")
        except Exception:
            try:
                dt = datetime.strptime(change_date[:7], "%Y.%m")
            except Exception:
                return result

        wf, wt, _, _ = window_bounds(change_date, months=6)
        articles = collect_news(drug_ko, ingredient_ko, dt)
        if not articles:
            logger.info("[MI Agent] Naver 보강: 기사 0건")
            return result

        in_window = []
        for a in articles:
            pub = (a.get("published_at") or "").strip()
            if not pub:
                continue
            try:
                pd = datetime.strptime(pub, "%Y.%m.%d")
            except Exception:
                continue
            if wf and wt and (wf <= pd <= wt):
                in_window.append(a)

        logger.info("[MI Agent] Naver 보강: 전체 %d / 윈도우 내 %d", len(articles), len(in_window))
        if not in_window:
            return result

        all_text   = " ".join(f"{a['title']} {a.get('snippet','')}" for a in in_window)
        mechanisms = classify_mechanism(all_text)
        naver_result = openai_analyze(drug_ko, change_date, delta_pct, in_window, mechanisms)
        if not naver_result or not naver_result.get("references"):
            return result

        merged_refs = list(naver_result.get("references", []))
        existing = {r.get("url") for r in merged_refs}
        for r in result.get("references", []) or []:
            if r.get("url") and r["url"] not in existing:
                merged_refs.append(r)
                existing.add(r["url"])

        synthesized = synthesize_reason(
            drug_ko=drug_ko,
            change_date=change_date,
            delta_pct=delta_pct,
            primary_reason=result.get("reason", ""),
            deep_answer=naver_result.get("reason", ""),
        )
        result["reason"]           = synthesized or naver_result.get("reason") or result.get("reason")
        result["references"]       = merged_refs
        if (naver_result.get("mechanism") or "unknown") not in ("unknown", "", None):
            result["mechanism"]       = naver_result["mechanism"]
            result["mechanism_label"] = naver_result.get("mechanism_label") or result.get("mechanism_label")
            if (result.get("confidence") or "low") == "low":
                result["confidence"] = "medium"
        result["evidence_summary"] = naver_result.get("evidence_summary") or result.get("evidence_summary", "")
        existing_notes = (result.get("notes") or "").strip()
        result["notes"] = (
            f"{existing_notes} · [Naver 보강] 윈도우 내 기사 {len(in_window)}건 채택"
            if existing_notes else f"[Naver 보강] 윈도우 내 기사 {len(in_window)}건 채택"
        )
        return result

    def _deep_research_if_low(
        self,
        result: dict,
        drug_ko: str,
        ingredient_ko: str,
        change_date: str,
        delta_pct: Optional[float],
    ) -> dict:
        """confidence=low 또는 mechanism=unknown 시 Perplexity 시장조사 에스컬레이션."""
        confidence = (result.get("confidence") or "").lower()
        mechanism  = (result.get("mechanism") or "").lower()
        if confidence != "low" and mechanism != "unknown":
            return result

        try:
            from agents.perplexity_research_agent import research
            logger.info("[MI Agent] 심층 리서치 에스컬레이션 (confidence=%s, mech=%s)",
                        confidence, mechanism)

            short_ing  = (ingredient_ko or drug_ko).split(",")[0].strip()
            brand_base = re.sub(r"(주|정|캡슐|액|주사|시럽)$", "", drug_ko).strip()
            delta_str  = f"{delta_pct:+.2f}%" if delta_pct is not None else "미상"
            try:
                dt = datetime.strptime(change_date, "%Y.%m.%d")
            except Exception:
                dt = datetime.strptime(change_date[:7], "%Y.%m")
            year  = dt.year
            month = dt.month
            window_from = f"{year}.{max(1, month-6):02d}"
            window_to   = f"{year}.{min(12, month+6):02d}" if month+6 <= 12 else f"{year+1}.{(month+6)%12:02d}"

            strict_query = f"""[조사 대상]
- 약제명: {drug_ko} (브랜드: {brand_base})
- 성분명: {short_ing}
- 약가 변동 시점: {change_date}
- 변동률: {delta_str}
- 국가: 대한민국
- 윈도우: {window_from} ~ {window_to} (이 범위 밖 사실 인용 금지)

[반드시 아래 룰 원문을 그대로 준수할 것]
{MI_RULES_TEXT}

[답변 구조 한국어 500자 이내]
[기전 판정] / [핵심 근거 (윈도우 내, 매체·일자)] / [보완 설명] / [출처 URL]
"""
            deep = research(
                strict_query,
                mode="pro",
                drug_name=drug_ko,
                country="대한민국",
                save=True,
                temperature=0.1,
            )
            deep_answer = (deep.get("answer") or "").strip()
            if not deep_answer:
                return result

            original_reason = result.get("reason", "")
            synthesized = synthesize_reason(
                drug_ko=drug_ko,
                change_date=change_date,
                delta_pct=delta_pct,
                primary_reason=original_reason,
                deep_answer=deep_answer,
            )
            if synthesized:
                result["reason"] = synthesized
            else:
                result["reason"] = original_reason or deep_answer
            result["deep_research"] = {
                "source":    "perplexity-sonar-pro-research",
                "model":     deep.get("model"),
                "citations": deep.get("citations", []),
                "created_at": deep.get("created_at"),
            }
            existing = {r.get("url", "") for r in result.get("references", [])}
            for url in deep.get("citations", []):
                if url and url not in existing:
                    sc = score_source(url)
                    result.setdefault("references", []).append({
                        "title":  url.split("/")[-1][:60] or url,
                        "url":    url,
                        "media":  sc["media_name"],
                        "weight": sc["weight"],
                    })
            if confidence == "low":
                result["confidence"] = "medium"
            logger.info("[MI Agent] 심층 리서치 완료 — citations: %d건",
                        len(deep.get("citations", [])))
        except Exception as e:
            logger.warning("[MI Agent] 심층 리서치 실패: %s", e)
        return result

    def get_media_leaderboard(self) -> list:
        """매체 신뢰도 리더보드 (가중치 정렬, 캘리브레이션 날짜 포함)."""
        try:
            from agents.media_calibrator import load_latest_calibration
            cal = load_latest_calibration()
            last_calibrated = cal["calibrated_at"][:10] if cal else "미보정"
        except Exception:
            last_calibrated = "미보정"

        rows = sorted(
            [{"media": k, **{f: v for f, v in info.items() if f != "domain"}}
             for k, info in MEDIA_DB.items()],
            key=lambda x: -x["weight"]
        )
        return {"last_calibrated": last_calibrated, "leaderboard": rows}
