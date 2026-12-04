"""
tests/test_stock_data_health.py
Unit tests verifying the Stock Data Health and Filing Completeness Audit subsystem:
- get_stale_stocks_audit()
- get_fresh_stocks_audit()
- get_stock_filings_detail()
- validate_and_restore_stock()
- Dashboard API endpoints
"""

import pytest
import sys
import time
from pathlib import Path

# Ensure paths
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import database as _db_mod
from database import (
    _find_missing_fundamental_fields,
    get_stale_stocks_audit,
    get_fresh_stocks_audit,
    get_stock_filings_detail,
    validate_and_restore_stock,
    remove_stale_stock_from_cooloff,
)
from dashboard_server import app, _session_cache


@pytest.fixture(autouse=True)
def _use_local_canonical_snapshot(monkeypatch):
    """Ensure local canonical_pit_rebuilt.parquet is used when DB parquet_cache is empty."""
    canon_path = Path(__file__).resolve().parent.parent / "data" / "canonical_pit_rebuilt.parquet"
    if canon_path.exists():
        monkeypatch.setattr(_db_mod, "_BOOT_SYNC_COMPLETE", True)
        monkeypatch.setattr(_db_mod, "_CANONICAL_DF_CACHE", None)
        monkeypatch.setattr(_db_mod, "_CANONICAL_DF_MTIME", None)


def test_get_stale_stocks_audit_structure():
    stale = get_stale_stocks_audit()
    assert isinstance(stale, list)
    if stale:
        item = stale[0]
        assert "symbol" in item
        assert "company_name" in item
        assert "reason" in item
        assert "missing_data_summary" in item
        assert "days_remaining" in item
        assert item["status"] in ("STALE_COOLOFF", "STALE_SNAPSHOT", "STALE_RAW_DATA", "STALE_SEBI_LODR", "STALE_LOCAL_CACHE")


def test_get_fresh_stocks_audit_structure():
    fresh = get_fresh_stocks_audit(limit=10)
    assert isinstance(fresh, list)
    assert len(fresh) > 0
    item = fresh[0]
    assert "symbol" in item
    assert "company_name" in item
    assert "latest_annual_period" in item
    assert "filings_count_in_db" in item
    assert item["status"] == "FRESH"


def test_get_stock_filings_detail():
    fresh = get_fresh_stocks_audit(limit=1)
    assert len(fresh) > 0
    test_sym = fresh[0]["symbol"]

    detail = get_stock_filings_detail(test_sym)
    assert isinstance(detail, dict)
    assert detail["symbol"] == test_sym
    assert "total_filings_count" in detail
    assert "filings" in detail
    assert "canonical_snapshot" in detail
    assert "is_stale" in detail


def test_validate_and_restore_stock():
    fresh = get_fresh_stocks_audit(limit=1)
    assert len(fresh) > 0
    test_sym = fresh[0]["symbol"]

    val = validate_and_restore_stock(test_sym)
    assert isinstance(val, dict)
    assert val["symbol"] == test_sym
    assert "is_data_perfect" in val
    assert "verdict" in val
    assert "missing_metrics" in val


def test_api_stock_data_health_endpoints():
    _session_cache[(999, "test_token_sdh")] = (True, time.time() + 9999)

    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess["user_id"] = 999
            sess["session_token"] = "test_token_sdh"
            sess["role"] = "admin"
            sess["logged_in"] = True

        # 1. Health Audit
        res1 = client.get("/api/admin/stock_data_health")
        assert res1.status_code == 200
        data1 = res1.get_json()
        assert data1["status"] == "success"
        assert "summary" in data1
        assert "stale_stocks" in data1
        assert data1["summary"]["total_universe"] > 0

        # Verify strict mutual exclusivity between stale and fresh stocks
        stale_syms = {s["symbol"] for s in data1["stale_stocks"]}
        fresh_syms = {f["symbol"] for f in data1["fresh_stocks"]}
        overlap = stale_syms.intersection(fresh_syms)
        assert len(overlap) == 0, f"Duplicate symbols found in both stale and fresh: {overlap}"
        assert data1["summary"]["total_universe"] == len(stale_syms) + len(fresh_syms)

        # 2. Stock Filings Detail
        res2 = client.get("/api/admin/stock_filings/INFY")
        assert res2.status_code == 200
        data2 = res2.get_json()
        assert data2["status"] == "success"
        assert data2["data"]["symbol"] == "INFY"

        # 3. On-demand validation
        res3 = client.post("/api/admin/validate_stock", json={"symbol": "INFY"})
        assert res3.status_code == 200
        data3 = res3.get_json()
        assert data3["status"] == "success"
        assert "result" in data3

        # 4. Remove stale stock from cool-off table
        res4 = client.post("/api/admin/remove_stale_stock", json={"symbol": "INFY"})
        assert res4.status_code == 200
        data4 = res4.get_json()
        assert data4["status"] == "success"
        assert "INFY" in data4["message"]

        # 5. Batch validate stocks
        res5 = client.post("/api/admin/batch_validate_stocks", json={"symbols": ["INFY", "TCS"]})
        assert res5.status_code == 200
        data5 = res5.get_json()
        assert data5["status"] == "success"
        assert data5["total_requested"] == 2
        assert "restored_count" in data5
        assert "results" in data5
        assert "INFY" in data5["results"]
        assert "TCS" in data5["results"]


def test_remove_stale_stock_from_cooloff():
    res = remove_stale_stock_from_cooloff("TEST_MOCK_SYM")
    assert isinstance(res, dict)
    assert res["ok"] is True
    assert res["symbol"] == "TEST_MOCK_SYM"
    assert "message" in res


def test_unauthorized_endpoints_return_message():
    with app.test_client() as client:
        # Without session, should return 401 with informative 'message' and 'error'
        res = client.post("/api/admin/validate_stock", json={"symbol": "INFY"})
        assert res.status_code == 401
        data = res.get_json()
        assert "error" in data
        assert "message" in data
        assert "Unauthorized" in data["message"] or "expired" in data["message"]


def _base_healthy_snapshot_row(**overrides):
    row = {
        "symbol": "TESTSYM",
        "is_bfsi": False,
        "listing_age_years": 7.0,
        "annual_filing_count": 7,
        "roce_5y_avg": 18.0,
        "sales_cagr_5y": 14.0,
        "pat_cagr_5y": 16.0,
        "cfo_pat_5y_ratio": 1.05,
        "cfo_pat_5y": 1.05,
        "share_dilution_3y_pct": 1.2,
        "share_dilution_3y": 1.2,
        "debt_to_equity": 0.2,
        "current_pe": 22.0,
        "current_ev_ebitda": 14.0,
        "cmp": 500.0,
    }
    row.update(overrides)
    return row


def test_find_missing_fundamental_fields_eligibility_and_aliases():
    # 1. 3.16Y, 2 annual filings -> Not stale for dilution
    r1 = _base_healthy_snapshot_row(
        listing_age_years=3.16,
        annual_filing_count=2,
        share_dilution_3y_pct=None,
        share_dilution_3y=None,
    )
    assert "share_dilution_3y" not in _find_missing_fundamental_fields(r1)

    # 2. 3.21Y, 3 annual filings -> Not stale for dilution
    r2 = _base_healthy_snapshot_row(
        listing_age_years=3.21,
        annual_filing_count=3,
        share_dilution_3y_pct=None,
        share_dilution_3y=None,
    )
    assert "share_dilution_3y" not in _find_missing_fundamental_fields(r2)

    # 3. 4.5Y, 5 annual filings, dilution missing -> STALE
    r3 = _base_healthy_snapshot_row(
        listing_age_years=4.5,
        annual_filing_count=5,
        share_dilution_3y_pct=None,
        share_dilution_3y=None,
    )
    assert "share_dilution_3y" in _find_missing_fundamental_fields(r3)

    # 4. Dilution primary null, percentage alias populated -> FRESH for dilution
    r4 = _base_healthy_snapshot_row(
        share_dilution_3y=None,
        share_dilution_3y_pct=2.5,
    )
    assert "share_dilution_3y" not in _find_missing_fundamental_fields(r4)

    # 5. CFO primary null, ratio alias populated -> FRESH for CFO/PAT
    r5 = _base_healthy_snapshot_row(
        cfo_pat_5y=None,
        cfo_pat_5y_ratio=1.1,
    )
    assert "cfo_pat_5y_ratio" not in _find_missing_fundamental_fields(r5)

    # 6. Mature stock, both aliases missing (including infinity / NaN) -> STALE
    r6 = _base_healthy_snapshot_row(
        listing_age_years=8.0,
        annual_filing_count=8,
        share_dilution_3y=float("inf"),
        share_dilution_3y_pct=float("nan"),
        cfo_pat_5y=None,
        cfo_pat_5y_ratio=float("-inf"),
    )
    missing_r6 = _find_missing_fundamental_fields(r6)
    assert "share_dilution_3y" in missing_r6
    assert "cfo_pat_5y_ratio" in missing_r6

    # 7. Annual filing count unknown -> No automatic stale classification solely from listing age
    r7 = _base_healthy_snapshot_row(
        listing_age_years=8.0,
        annual_filing_count=None,
        annual_count=None,
        financial_periods_used=None,
        share_dilution_3y=None,
        share_dilution_3y_pct=None,
        cfo_pat_5y=None,
        cfo_pat_5y_ratio=None,
    )
    missing_r7 = _find_missing_fundamental_fields(r7)
    assert "share_dilution_3y" not in missing_r7
    assert "cfo_pat_5y_ratio" not in missing_r7

    # 8. Annual filing count precedence: annual_filing_count > annual_count > financial_periods_used
    r8_fallback_annual_count = _base_healthy_snapshot_row(
        listing_age_years=3.2,
        annual_filing_count=None,
        annual_count=5,
        financial_periods_used=2,
        share_dilution_3y=None,
        share_dilution_3y_pct=None,
    )
    assert "share_dilution_3y" in _find_missing_fundamental_fields(r8_fallback_annual_count)

    r8_fallback_periods = _base_healthy_snapshot_row(
        listing_age_years=3.2,
        annual_filing_count=None,
        annual_count=None,
        financial_periods_used=2,
        share_dilution_3y=None,
        share_dilution_3y_pct=None,
    )
    assert "share_dilution_3y" not in _find_missing_fundamental_fields(r8_fallback_periods)


def test_derive_shares_same_sign_loss_and_quarterly_pit_fallback(tmp_path, monkeypatch):
    """Verify loss-year same-sign EPS derivation and PIT quarterly fallback in rebuild_pit_from_exchange."""
    import json
    from datetime import date
    from app.financial_data_integrity import derive_and_validate_shares, DataStatus
    import scripts.rebuild_pit_from_exchange as rpe

    # 1. Same-sign negative net_profit and eps should derive valid positive shares
    res_loss = derive_and_validate_shares("TESTLOSS", net_profit_cr=-50.0, eps=-5.0, shares_outstanding_raw=None)
    assert res_loss.status == DataStatus.VALID
    assert res_loss.shares_millions == pytest.approx(100.0, rel=1e-3)

    # 2. When annuals lack shares_outstanding and eps, fallback must check PIT-eligible quarterly filings
    filings = [
        {
            "period_end_date": "2025-03-31",
            "statement_type": "ANNUAL",
            "filing_date": "2025-05-20",
            "revenue": 500.0,
            "net_profit": 40.0,
            "operating_profit": 60.0,
            "total_debt": 10.0,
            "total_equity": 200.0,
            "shares_outstanding": None,
            "eps": None,
        },
        {
            "period_end_date": "2025-09-30",
            "statement_type": "QUARTERLY",
            "filing_date": "2025-11-10",
            "revenue": 140.0,
            "net_profit": 12.0,
            "eps": 2.0,
            "shares_outstanding": None,
        },
    ]
    raw_dir = tmp_path / "data" / "pit_raw_filings"
    raw_dir.mkdir(parents=True, exist_ok=True)
    raw_file = raw_dir / "TESTQSH.json"
    raw_file.write_text(json.dumps(filings), encoding="utf-8")
    monkeypatch.setattr(rpe, "BASE_DIR", str(tmp_path))

    row = rpe.compute_canonical_symbol_row("TESTQSH", date(2026, 12, 4))
    assert row["shares_outstanding_m"] == pytest.approx(60.0, rel=1e-3)


def test_young_ipo_dilution_and_cfo_pat_non_positive_den_exemptions():
    """Young IPOs (<3Y) must not be flagged for share_dilution_3y, and non-positive 5Y PAT sum must not flag cfo_pat_5y_ratio."""
    from app.database import _find_missing_fundamental_fields

    r_young = _base_healthy_snapshot_row(
        listing_age_years=1.8,
        annual_filing_count=4,
        share_dilution_3y=None,
        share_dilution_3y_pct=None,
    )
    assert "share_dilution_3y" not in _find_missing_fundamental_fields(r_young)

    r_cfo_neg = _base_healthy_snapshot_row(
        listing_age_years=8.0,
        annual_filing_count=8,
        cfo_pat_5y_ratio=None,
        cfo_pat_5y=None,
        cfo_pat_5y_non_positive_den=True,
    )
    assert "cfo_pat_5y_ratio" not in _find_missing_fundamental_fields(r_cfo_neg)


def test_rebuild_quarterly_only_ipo_and_dilution_quarterly_enrichment(tmp_path, monkeypatch):
    """Verify quarterly-only IPO facts fallback, 3Y dilution quarterly enrichment, and cfo_pat_5y_non_positive_den."""
    import json
    from datetime import date
    import scripts.rebuild_pit_from_exchange as rpe

    monkeypatch.setattr(rpe, "BASE_DIR", str(tmp_path))
    raw_dir = tmp_path / "data" / "pit_raw_filings"
    raw_dir.mkdir(parents=True, exist_ok=True)

    # 1. Brand-new IPO with only 2026-09-30 quarterly filing (zero annuals)
    ipo_filings = [
        {
            "period_end_date": "2026-09-30",
            "statement_type": "QUARTERLY",
            "filing_date": "2026-11-12",
            "revenue": 120.0,
            "net_profit": 15.0,
            "operating_profit": 22.0,
            "total_debt": 10.0,
            "total_equity": 100.0,
            "eps": 1.5,
            "shares_outstanding": 100.0,
        }
    ]
    (raw_dir / "NEWIPO.json").write_text(json.dumps(ipo_filings), encoding="utf-8")
    ipo_row = rpe.compute_canonical_symbol_row("NEWIPO", date(2026, 12, 4))
    assert ipo_row["revenue"] == pytest.approx(120.0)
    assert ipo_row["net_profit"] == pytest.approx(15.0)
    assert ipo_row["roce"] == pytest.approx(20.0)
    assert ipo_row["debt_to_equity"] == pytest.approx(0.1)
    assert ipo_row["shares_outstanding_m"] == pytest.approx(100.0)
    assert ipo_row["pit_freshness_status"] == "VALID"

    # 2. Old stock where 2023-03-31 and 2026-03-31 annuals lack shares/eps, but Q4 quarterlies have them,
    #    and 5Y cumulative PAT <= 0 -> cfo_pat_5y_non_positive_den=True
    old_filings = [
        {"period_end_date": "2022-03-31", "statement_type": "ANNUAL", "filing_date": "2022-05-20", "revenue": 100.0, "net_profit": -30.0, "operating_cash_flow": 5.0, "total_equity": 80.0, "total_debt": 10.0},
        {"period_end_date": "2023-03-31", "statement_type": "ANNUAL", "filing_date": "2023-05-20", "revenue": 110.0, "net_profit": -20.0, "operating_cash_flow": 8.0, "total_equity": 90.0, "total_debt": 10.0, "shares_outstanding": None, "eps": None},
        {"period_end_date": "2023-03-31", "statement_type": "QUARTERLY", "filing_date": "2023-05-20", "revenue": 30.0, "net_profit": 10.0, "eps": 1.0, "shares_outstanding": None},
        {"period_end_date": "2024-03-31", "statement_type": "ANNUAL", "filing_date": "2024-05-20", "revenue": 120.0, "net_profit": 10.0, "operating_cash_flow": 12.0, "total_equity": 100.0, "total_debt": 10.0},
        {"period_end_date": "2025-03-31", "statement_type": "ANNUAL", "filing_date": "2025-05-20", "revenue": 130.0, "net_profit": 15.0, "operating_cash_flow": 15.0, "total_equity": 110.0, "total_debt": 10.0},
        {"period_end_date": "2026-03-31", "statement_type": "ANNUAL", "filing_date": "2026-05-20", "revenue": 140.0, "net_profit": 20.0, "operating_cash_flow": 18.0, "total_equity": 120.0, "total_debt": 10.0, "shares_outstanding": None, "eps": None},
        {"period_end_date": "2026-03-31", "statement_type": "QUARTERLY", "filing_date": "2026-05-20", "revenue": 40.0, "net_profit": 11.0, "eps": 1.0, "shares_outstanding": None},
    ]
    (raw_dir / "OLDDIL.json").write_text(json.dumps(old_filings), encoding="utf-8")
    old_row = rpe.compute_canonical_symbol_row("OLDDIL", date(2026, 12, 4))
    assert old_row["share_dilution_3y"] == pytest.approx(10.0, rel=1e-3)
    assert old_row["cfo_pat_5y_ratio"] == -999.0
    assert old_row["cfo_pat_5y_non_positive_den"] is True


def test_pdf_fallback_does_not_abort_before_annual_pdf(monkeypatch):
    """Tier-3 PDF fallback must prioritize annual PDFs and not break after 1 quarterly PDF."""
    from app.data_providers.exchange_pdf_parser import ExchangePdfParser
    from app.data_providers.fundamental_models import RawFinancialRecord, ConsolidationType

    parser = ExchangePdfParser()
    monkeypatch.setattr(parser, "download_pdf", lambda url, announcement_metadata=None: b"%PDF-1.4 dummy")
    calls = []

    def _fake_parse(pdf_bytes, sym_u, announcement_metadata=None):
        pe = announcement_metadata.get("period_end_date")
        calls.append(pe)
        pt = "ANNUAL" if pe.endswith("-03-31") else "QUARTERLY"
        return [
            RawFinancialRecord(
                symbol=sym_u,
                period_end_date=pe,
                period_type=pt,
                consolidation=ConsolidationType.STANDALONE,
                source="NSE_ANNOUNCEMENT_PDF",
                revenue=100.0,
                net_profit=10.0,
                availability_date=pe,
            )
        ]

    monkeypatch.setattr(parser, "parse_sebi_reg33_pdf", _fake_parse)
    anns = [
        {"period_end_date": "2025-12-31", "desc": "Outcome of Board Meeting - Financial Results", "attchmntFile": "https://example.com/q3.pdf"},
        {"period_end_date": "2026-03-31", "desc": "Outcome of Board Meeting - Financial Results", "attchmntFile": "https://example.com/fy26.pdf"},
    ]
    recs = parser.fetch_pdf_fallback_records("TESTBANK", anns, existing_xml_periods=set(), min_cutoff="2020-01-01")
    assert "2026-03-31" in calls
    assert any(r.period_end_date == "2026-03-31" and r.period_type == "ANNUAL" for r in recs)


def test_q1_june30_mislabeled_annual_is_downgraded_to_quarterly(tmp_path, monkeypatch):
    """Mislabeled -06-30 ANNUAL records must be downgraded to QUARTERLY so FY-end stays -03-31."""
    import json
    from datetime import date
    import scripts.rebuild_pit_from_exchange as rpe

    monkeypatch.setattr(rpe, "BASE_DIR", str(tmp_path))
    raw_dir = tmp_path / "data" / "pit_raw_filings"
    raw_dir.mkdir(parents=True, exist_ok=True)
    filings = [
        {"period_end_date": "2023-03-31", "statement_type": "ANNUAL", "filing_date": "2023-05-20", "revenue": 100.0, "net_profit": 10.0, "shares_outstanding": 20.0},
        {"period_end_date": "2024-03-31", "statement_type": "ANNUAL", "filing_date": "2024-05-20", "revenue": 110.0, "net_profit": 12.0, "shares_outstanding": 20.0},
        {"period_end_date": "2025-03-31", "statement_type": "ANNUAL", "filing_date": "2025-05-20", "revenue": 120.0, "net_profit": 14.0, "shares_outstanding": 20.0},
        {"period_end_date": "2026-03-31", "statement_type": "ANNUAL", "filing_date": "2026-05-20", "revenue": 130.0, "net_profit": 16.0, "shares_outstanding": 20.0, "total_debt": 5.0, "total_equity": 100.0},
        {"period_end_date": "2026-06-30", "statement_type": "ANNUAL", "filing_date": "2026-08-10", "revenue": 35.0, "net_profit": 4.0, "shares_outstanding": 20.0},
    ]
    (raw_dir / "TESTQ1.json").write_text(json.dumps(filings), encoding="utf-8")
    row = rpe.compute_canonical_symbol_row("TESTQ1", date(2026, 12, 4))
    assert row["latest_annual_period"] == "2026-03-31"
    assert row["share_dilution_3y"] == pytest.approx(0.0)





