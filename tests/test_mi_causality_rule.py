"""개선요청 #7(2026-11-12) — 변동일 이후 위원회 심의(암질심 첫 관문 등)를 약가 인하 원인으로 연결하지 않는다."""
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents.market_intelligence import rules_engine as re_  # noqa: E402


def _noverify(monkeypatch):
    import agents.market_intelligence.url_verifier as uv
    monkeypatch.setattr(uv, "verify_references", lambda refs, **k: {"corrected": 0, "dropped": 0, "suspicious": 0})


def test_post_change_committee_ref_removed_and_downgraded(monkeypatch):
    _noverify(monkeypatch)
    res = {"mechanism": "indication_expansion", "mechanism_label": "적응증 확대", "confidence": "medium",
           "reason": "임핀지는 암질심 첫 관문을 통과해 급여가 확대되어 약가가 인하되었다.",
           "references": [{"title": "임핀지 담도암, 암질심 첫 관문 통과", "published_at": "2024.11.13", "media": "데일리팜", "weight": 3}]}
    out = re_.enforce_rules(res, "2024.06.01", delta_pct=-25.0)
    assert out["references"] == [] and out["mechanism"] == "unknown" and out["confidence"] == "low"
    assert out["reason"].startswith("추정") and "원인 불가" in out["notes"]


def test_pre_change_committee_ref_and_post_change_non_committee_kept(monkeypatch):
    _noverify(monkeypatch)
    res = {"mechanism": "indication_expansion", "mechanism_label": "적응증 확대", "confidence": "high",
           "reason": "변동일 이전 약평위 통과 후 사용범위 확대 협상.",
           "references": [{"title": "약평위 3차 적응증 확대 통과(급여 적정성 인정)", "published_at": "2024.03.07", "weight": 3},
                          {"title": "임핀지 사용범위 확대 약가 인하 시행", "published_at": "2024.06.03", "weight": 2}]}
    out = re_.enforce_rules(res, "2024.06.01", delta_pct=-25.0)
    assert len(out["references"]) == 2 and out["mechanism"] == "indication_expansion"


def test_committee_evidence_window_is_before_change_only(tmp_path):
    from agents.market_intelligence.agent import MarketIntelligenceAgent
    db = tmp_path / "m.db"
    c = sqlite3.connect(db)
    c.executescript("""CREATE TABLE amjilsim_drugs (drug_id INTEGER PRIMARY KEY, brand_kr TEXT, indication TEXT, listing_type TEXT,
        yakpyungwi_pass_date TEXT);
        CREATE TABLE amjilsim_drug_queue_status (id INTEGER PRIMARY KEY, drug_id INTEGER, session_id INTEGER, committee_type TEXT,
        queue_state TEXT, evidence_url TEXT);
        CREATE TABLE amjilsim_sessions (session_id INTEGER PRIMARY KEY, ordinal_official INTEGER, ordinal_assumed INTEGER);
        INSERT INTO amjilsim_drugs VALUES (1,'임핀지주','담도암','확대','2024-11-07');""")
    c.commit(); c.close()
    agent = MarketIntelligenceAgent.__new__(MarketIntelligenceAgent)
    agent._db_path = db
    assert agent._committee_indication_evidence("임핀지주 0.12g/2.4mL", "2024.06.01") is None   # 변동일 이후 통과 → 원인 아님
    c = sqlite3.connect(db); c.execute("UPDATE amjilsim_drugs SET yakpyungwi_pass_date='2023-09-07'"); c.commit(); c.close()
    ev = agent._committee_indication_evidence("임핀지주 0.12g/2.4mL", "2024.06.01")   # 9개월 전 통과 → 근거
    assert ev and ev["pass_date"] == "2023-09-07"
