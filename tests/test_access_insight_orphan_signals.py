"""개선요청 #10 (2026-12-10) 회귀 — 삭제된 약제 카드의 언론 신호가 남아
Access Insight 리더보드 전체가 'unknown drug_id' 로 깨지던 문제.

1) reimb_pipeline.delete_drug 는 amjilsim_media_signals 도 함께 지운다.
2) leaderboard 는 약제 마스터에 없는 drug_id(고아 신호)를 건너뛴다.
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

import agents.reimb_pipeline as rp
from agents.access_insight.aggregate import leaderboard
from tests.test_access_insight_aggregate import _SCHEMA


_SIGNAL_SQL = (
    "INSERT INTO amjilsim_media_signals (drug_id, tier, outlet, url, title, published_at, signal_type) "
    "VALUES (?, 'T1', 'outlet', ?, 't', '2026-05-20', 'MENTION')"
)


@pytest.fixture()
def db(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "orphan.db"
    conn = sqlite3.connect(str(path))
    conn.executescript(_SCHEMA)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS amjilsim_drug_queue_status "
        "(id INTEGER PRIMARY KEY AUTOINCREMENT, drug_id INTEGER, committee_type TEXT)"
    )
    conn.execute("INSERT INTO amjilsim_drugs (drug_id, brand_kr) VALUES (1, '정상약')")
    conn.execute("INSERT INTO amjilsim_drugs (drug_id, brand_kr) VALUES (2, '삭제될약')")
    conn.execute(_SIGNAL_SQL, (1, "https://a/1"))
    conn.execute(_SIGNAL_SQL, (2, "https://a/2"))
    conn.commit()
    conn.close()
    monkeypatch.setattr(rp, "DB_PATH", path)
    return path


def test_leaderboard_skips_orphan_signal(db):
    conn = sqlite3.connect(str(db))
    conn.execute(_SIGNAL_SQL, (100, "https://a/orphan"))  # 마스터에 없는 drug_id
    conn.commit()
    conn.close()
    items = leaderboard(db_path=db, window_days=90, limit=10, today="2026-06-01")
    ids = {i["drug_id"] for i in items}
    assert 100 not in ids
    assert {1, 2} <= ids


def test_delete_drug_removes_media_signals(db):
    out = rp.delete_drug(2)
    assert out["deleted_signals"] == 1
    conn = sqlite3.connect(str(db))
    left = conn.execute("SELECT drug_id FROM amjilsim_media_signals").fetchall()
    conn.close()
    assert left == [(1,)]
    items = leaderboard(db_path=db, window_days=90, limit=10, today="2026-06-01")
    assert [i["drug_id"] for i in items] == [1]


def test_delete_missing_drug_keeps_signals(db):
    with pytest.raises(LookupError):
        rp.delete_drug(999)
    conn = sqlite3.connect(str(db))
    n = conn.execute("SELECT COUNT(*) FROM amjilsim_media_signals").fetchone()[0]
    conn.close()
    assert n == 2
