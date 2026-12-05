import json
from pathlib import Path
from unittest.mock import patch

from app.stock_analyzer import has_qualifying_annual_pit
from app.live_fundamental_scanner import ApprovedUniverseRegistry


def test_has_qualifying_annual_pit_blocks_quarterly_only(tmp_path):
    raw_dir = tmp_path / "data" / "pit_raw_filings"
    raw_dir.mkdir(parents=True)
    # Quarterly-only recent IPO: must NOT qualify under Option 1
    (raw_dir / "NEWIPO.json").write_text(json.dumps([
        {
            "period_end_date": "2026-09-30",
            "statement_type": "QUARTERLY",
            "revenue": 100.0,
            "net_profit": 10.0,
            "total_equity": 200.0,
        }
    ]))
    assert has_qualifying_annual_pit("NEWIPO", base_dir=str(tmp_path)) is False


def test_has_qualifying_annual_pit_blocks_mislabeled_interim_annual(tmp_path):
    raw_dir = tmp_path / "data" / "pit_raw_filings"
    raw_dir.mkdir(parents=True)
    # Mislabeled -06-30 ANNUAL without FY-end (-03-31 / -12-31) must NOT qualify
    (raw_dir / "MISLABELED.json").write_text(json.dumps([
        {
            "period_end_date": "2026-06-30",
            "statement_type": "ANNUAL",
            "operating_profit": 50.0,
            "total_equity": 300.0,
        }
    ]))
    assert has_qualifying_annual_pit("MISLABELED", base_dir=str(tmp_path)) is False


def test_has_qualifying_annual_pit_accepts_valid_fy_annual_with_bs(tmp_path):
    raw_dir = tmp_path / "data" / "pit_raw_filings"
    raw_dir.mkdir(parents=True)
    (raw_dir / "VALIDCO.json").write_text(json.dumps([
        {
            "period_end_date": "2026-03-31",
            "statement_type": "ANNUAL",
            "operating_profit": 120.0,
            "net_profit": 80.0,
            "total_equity": 500.0,
        }
    ]))
    assert has_qualifying_annual_pit("VALIDCO", base_dir=str(tmp_path)) is True


def test_approved_universe_registry_excludes_pending_annual(tmp_path, monkeypatch):
    clean_json = tmp_path / "clean.json"
    quarantine_json = tmp_path / "quarantine.json"
    clean_json.write_text(json.dumps({"symbols": ["VALIDCO", "RECENTIPO"]}))
    quarantine_json.write_text(json.dumps({"symbols": []}))

    import app.live_fundamental_scanner as lfs
    monkeypatch.setattr(lfs, "CLEAN_UNIVERSE_JSON", str(clean_json))
    monkeypatch.setattr(lfs, "QUARANTINE_JSON", str(quarantine_json))

    fake_dyn = {
        "approved": {"VALIDCO"},
        "quarantined": set(),
        "pending": {"RECENTIPO"},
        "pending_annual": {"RECENTIPO"},
    }
    with patch("app.database.get_dynamic_approved_universe", return_value=fake_dyn):
        reg = ApprovedUniverseRegistry()
    assert "VALIDCO" in reg.approved_symbols
    assert "RECENTIPO" not in reg.approved_symbols
