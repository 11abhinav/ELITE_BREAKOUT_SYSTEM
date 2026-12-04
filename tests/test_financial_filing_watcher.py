"""
tests/test_financial_filing_watcher.py
======================================
Comprehensive unit tests for the decoupled Financial Filing Watcher,
Event Detector, and Dependency-Based Snapshot Invalidator.

Verifies:
  - Event Detection: NEW_FILING, AMENDED_FILING, RESTATED_FILING, UNSEEN_PERIOD, NO_CHANGE
  - SHA256 immutability check
  - Dependency resolution: QUARTERLY vs ANNUAL metric invalidation graphs
  - Status contract: FRESH vs UPDATE_PENDING vs STALE
"""

import json
import os
import tempfile
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch
import pandas as pd
import pytest

from scripts.financial_filing_watcher import (
    FinancialFilingWatcher,
    FilingEventType,
    SnapshotFreshnessStatus,
    FilingEvent,
    get_historical_cutoff_date,
)


@pytest.fixture
def temp_watcher():
    with tempfile.TemporaryDirectory() as tmpdir:
        state_file = Path(tmpdir) / "test_watcher_state.json"
        events_log = Path(tmpdir) / "test_events.jsonl"
        watcher = FinancialFilingWatcher(state_file=state_file, events_log=events_log)
        yield watcher, tmpdir


def test_new_filing_event_detection(temp_watcher):
    watcher, tmpdir = temp_watcher
    symbol = "TCS"
    payload = b'{"filing_id": "TCS_20250630_Q1", "revenue": 62000, "net_profit": 12000}'
    filing_meta = {
        "filing_id": "TCS_20250630_Q1",
        "period_end_date": "2025-06-30",
        "statement_type": "QUARTERLY",
        "basis": "CONSOLIDATED",
    }

    event = watcher.detect_filing_changes(symbol, filing_meta, payload)
    assert event.event_type in (FilingEventType.UNSEEN_PERIOD, FilingEventType.NEW_FILING)
    assert event.symbol == "TCS"
    assert "rev_yoy_latest" in event.affected_metrics
    assert "eps_yoy_latest" in event.affected_metrics

    # Verify state was marked UPDATE_PENDING
    status = watcher.get_symbol_freshness_status("TCS")
    assert status == SnapshotFreshnessStatus.UPDATE_PENDING


def test_unchanged_payload_emits_no_change(temp_watcher):
    watcher, tmpdir = temp_watcher
    symbol = "INFY"
    payload = b'{"filing_id": "INFY_20250331_A", "revenue": 150000, "net_profit": 26000}'
    filing_meta = {
        "filing_id": "INFY_20250331_A",
        "period_end_date": "2025-03-31",
        "statement_type": "ANNUAL",
        "basis": "CONSOLIDATED",
    }

    # First event
    ev1 = watcher.detect_filing_changes(symbol, filing_meta, payload)
    assert ev1.event_type in (FilingEventType.UNSEEN_PERIOD, FilingEventType.NEW_FILING)

    # Identical second event -> NO_CHANGE
    ev2 = watcher.detect_filing_changes(symbol, filing_meta, payload)
    assert ev2.event_type == FilingEventType.NO_CHANGE


def test_amended_filing_detected(temp_watcher):
    watcher, tmpdir = temp_watcher
    symbol = "WIPRO"
    payload_v1 = b'{"filing_id": "WIPRO_20250331_A", "revenue": 90000, "cash": 10000}'
    filing_meta_v1 = {
        "filing_id": "WIPRO_20250331_A",
        "period_end_date": "2025-03-31",
        "statement_type": "ANNUAL",
        "basis": "CONSOLIDATED",
    }
    watcher.detect_filing_changes(symbol, filing_meta_v1, payload_v1)

    # Amendment with changed payload
    payload_v2 = b'{"filing_id": "WIPRO_20250331_A", "revenue": 90500, "cash": 10200, "amended": true}'
    filing_meta_v2 = {
        "filing_id": "WIPRO_20250331_A",
        "period_end_date": "2025-03-31",
        "statement_type": "ANNUAL",
        "basis": "CONSOLIDATED",
        "amended": True,
        "revision_number": 2,
    }
    ev_amend = watcher.detect_filing_changes(symbol, filing_meta_v2, payload_v2)
    assert ev_amend.event_type == FilingEventType.AMENDED_FILING
    assert "5y_sales_cagr" in ev_amend.affected_metrics
    assert "current_ev" in ev_amend.affected_metrics


def test_dependency_resolution_quarterly():
    watcher = FinancialFilingWatcher()
    deps = watcher.resolve_dependent_metrics("QUARTERLY", {"facts": {"revenue": 1000, "eps": 20}})
    assert "rev_yoy_latest" in deps
    assert "eps_yoy_latest" in deps
    assert "op_profit_yoy_latest" in deps
    assert "growth_score" in deps


def test_dependency_resolution_annual():
    watcher = FinancialFilingWatcher()
    deps = watcher.resolve_dependent_metrics("ANNUAL", {"facts": {"total_debt": 100, "cash_and_equivalents": 50}})
    assert "5y_sales_cagr" in deps
    assert "5y_pat_cagr" in deps
    assert "roce_5y_avg" in deps
    assert "cfo_pat_5y_ratio" in deps
    assert "current_ev" in deps
    assert "debt_to_equity" in deps


def test_pre_buy_gate_blocks_when_update_pending(monkeypatch):
    from app.financial_data_integrity import pre_buy_data_integrity_gate, FieldProvenance, BUYEvidenceBundle, DataStatus

    # Mock FinancialFilingWatcher to simulate UPDATE_PENDING for TCS
    class MockWatcher:
        def __init__(self, *args, **kwargs):
            pass

        def get_symbol_freshness_status(self, symbol):
            if symbol == "TCS":
                return SnapshotFreshnessStatus.UPDATE_PENDING
            return SnapshotFreshnessStatus.FRESH

    monkeypatch.setattr("scripts.financial_filing_watcher.FinancialFilingWatcher", MockWatcher)
    monkeypatch.setattr("app.financial_data_integrity._mark_update_pending", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        "app.financial_data_integrity.get_multi_source_exchange_watermark",
        lambda *args, **kwargs: {
            "valid": True,
            "feed_heartbeat_sla_valid": True,
            "feed_heartbeat_sla_reasons": [],
            "symbol": "TCS",
            "latest_exchange_filing_timestamp": "2025-01-01T00:00:00",
            "latest_exchange_period_end": "2024-12-31",
            "source_watermarks": [],
            "failure_reason": None,
        }
    )

    bundle = BUYEvidenceBundle(
        scan_run_id="TEST_RUN",
        scanner="QUALITY_COMPOUNDER",
        symbol="TCS",
        cmp=3500.0,
        strategy_score=90.0,
        financial_metrics={
            "roce_5y_avg": FieldProvenance(
                symbol="TCS", scanner="QUALITY_COMPOUNDER", field="roce_5y_avg",
                value_used=35.0, unit="PERCENT", period_end="2025-03-31", basis="CONSOLIDATED",
                source_used="PIT", validation_status="PASSED"
            )
        }
    )
    result = pre_buy_data_integrity_gate(bundle)
    assert not result.ok
    assert any("UPDATE_PENDING" in r for r in bundle.blocking_reasons)


def test_stale_stock_restoration_on_new_filing(monkeypatch):
    import app.database as db
    from app.database import (
        mark_symbol_stale,
        get_active_cooloff_symbols,
        check_and_restore_stale_stock,
        remove_symbol_from_cooloff,
    )

    notifications_sent = []
    def mock_insert_notification(notif_type, title, message, symbol=None, alert_id=None):
        notifications_sent.append({
            "type": notif_type,
            "title": title,
            "message": message,
            "symbol": symbol
        })

    monkeypatch.setattr(db, "insert_notification", mock_insert_notification)

    sym = "TEST_RESTORE_UNIT"
    # Ensure starting clean
    remove_symbol_from_cooloff(sym, "ALL")
    remove_symbol_from_cooloff(sym, "FUNDAMENTAL")

    # 1. Place symbol into cooloff / mark stale
    res = mark_symbol_stale(sym, reason="STALE_DATA_TEST", scanner="FUNDAMENTAL", duration_days=7, notify_admin=True)
    assert res is True
    cooloffs = get_active_cooloff_symbols("FUNDAMENTAL")
    assert sym in cooloffs

    # Data Insufficient & Stale Data notifications are intentionally suppressed per user request
    assert len(notifications_sent) == 0

    # 2. Call check_and_restore_stale_stock -> Successfully restores symbol from cool-off
    restored = check_and_restore_stale_stock(sym, source="FILING_WATCHER", period_end="2025-03-31", notify_admin=True)
    assert restored is True

    # 3. Verify symbol is evicted from active cooloff
    cooloffs_after = get_active_cooloff_symbols("FUNDAMENTAL")
    assert sym not in cooloffs_after

    # 4. Calling again for the same now-clean symbol should return False (not stale)
    restored_again = check_and_restore_stale_stock(sym, source="FILING_WATCHER")
    assert restored_again is False


def test_event_logging_date_normalization_not_truncated(temp_watcher):
    watcher, tmpdir = temp_watcher
    symbol = "CEATLTD"

    # Raw exchange filing with dd-MMM-yyyy format in toDate
    filing_meta = {
        "filing_id": "CEATLTD_20150630_v1",
        "toDate": "30-Jun-2015",
        "statement_type": "QUARTERLY",
        "basis": "CONSOLIDATED",
        "facts": {"revenue": 1500, "net_profit": 120, "toDate": "30-Jun-2015"}
    }
    payload = b'{"filing_id": "CEATLTD_20150630_v1", "rev": 1500}'

    event = watcher.detect_filing_changes(symbol, filing_meta, payload)

    # 1. Verify FilingEvent has full normalized ISO date, NOT truncated 9-char '30-Jun-201'
    assert event.period_end_date == "2015-06-30"
    assert len(event.period_end_date) == 10
    assert event.to_dict()["period_end_date"] == "2015-06-30"

    # 2. Verify state file stored normalized date
    state_entry = watcher.state.get("CEATLTD", {})
    assert state_entry.get("latest_filing_date") == "2015-06-30"
    assert state_entry.get("filings", {}).get("CEATLTD_20150630_v1", {}).get("period_end_date") == "2015-06-30"

    # 3. Verify event log file contains normalized ISO date
    with open(watcher.events_log, "r") as f:
        log_line = f.readline()
        logged_event = json.loads(log_line)
        assert logged_event["period_end_date"] == "2015-06-30"
        assert len(logged_event["period_end_date"]) == 10


def test_gap_detection_heals_missing_intermediate_years(temp_watcher, monkeypatch):
    watcher, tmpdir = temp_watcher
    sym = "TEST_GAP"

    # 1. Simulate a stock that has 2026, but 2024 and 2025 are missing
    raw_dir = Path(tmpdir) / "pit_raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    watcher.pit_raw_dir = raw_dir

    stock_json = raw_dir / f"{sym}.json"
    initial_filings = [
        {"period_end_date": "2021-03-31", "statement_type": "ANNUAL", "revenue": 100, "net_profit": 10},
        {"period_end_date": "2022-03-31", "statement_type": "ANNUAL", "revenue": 110, "net_profit": 12},
        {"period_end_date": "2023-03-31", "statement_type": "ANNUAL", "revenue": 125, "net_profit": 15},
        # 2024 and 2025 are MISSING
        {"period_end_date": "2026-03-31", "statement_type": "ANNUAL", "revenue": 160, "net_profit": 22},
    ]
    with open(stock_json, "w") as f:
        json.dump(initial_filings, f)

    import pandas as pd
    requested_cutoffs = []
    class MockNSEProvider:
        def fetch_raw_financials(self, symbol, min_period_end_date=None, **kwargs):
            requested_cutoffs.append(min_period_end_date)
            from collections import namedtuple
            Rec = namedtuple("Rec", ["period_end_date", "period_type", "consolidation", "revenue", "net_profit", "ebit", "eps", "total_debt", "total_equity", "shares_outstanding", "availability_date", "broadcast_timestamp"])
            return [
                Rec("2024-03-31", "ANNUAL", "CONSOLIDATED", 135.0, 18.0, 25.0, 10.0, 50.0, 200.0, 1000000.0, "2024-05-15T00:00:00", "2024-05-15T00:00:00"),
                Rec("2025-03-31", "ANNUAL", "CONSOLIDATED", 150.0, 20.0, 30.0, 12.0, 45.0, 220.0, 1000000.0, "2025-05-15T00:00:00", "2025-05-15T00:00:00"),
            ]
        def discover_filings(self, symbol):
            return []

    mock_nse = MockNSEProvider()
    monkeypatch.setattr(watcher, "approved_symbols", [sym])

    from unittest.mock import patch
    with patch.object(watcher, "pit_raw_dir", raw_dir):
        with patch("pandas.read_parquet") as mock_read:
            mock_read.return_value = pd.DataFrame([{"symbol": sym, "latest_annual_period": "2026-03-31", "pit_freshness_status": "VALID", "sales_cagr_5y": 15.0}])
            with patch("app.data_providers.nse_xbrl_provider.NseXbrlProvider", return_value=mock_nse):
                with patch("app.data_providers.bse_corporate_provider.BseCorporateProvider", return_value=None):
                    watcher.poll_exchange_filings(target_symbols=[sym], max_workers=1)

    # 2. Verify bootstrap from historical cutoff was requested because 2024 and 2025 were missing!
    assert get_historical_cutoff_date() in requested_cutoffs, f"Expected {get_historical_cutoff_date()} cutoff due to intermediate annual gap, got {requested_cutoffs}"

    # 3. Verify missing 2024 and 2025 were healed and merged into JSON
    with open(stock_json) as f:
        updated_data = json.load(f)
    periods_present = [r["period_end_date"] for r in updated_data]
    assert "2024-03-31" in periods_present, "Missing 2024-03-31 was not healed!"
    assert "2025-03-31" in periods_present, "Missing 2025-03-31 was not healed!"
    assert "2026-03-31" in periods_present, "2026-03-31 was retained!"


def test_db_upload_on_fetching_and_rebuild_for_restart_resilience(temp_watcher, monkeypatch):
    """
    Verifies that whenever filings are polled or the snapshot is rebuilt,
    upload_pit_raw_bundle_to_db and upload_parquet_to_db are called so container
    restarts / redeployments immediately adopt the latest copy.
    """
    from unittest.mock import MagicMock, patch
    watcher, tmpdir = temp_watcher

    bundle_uploaded = []
    parquet_uploaded = []

    def mock_upload_bundle():
        bundle_uploaded.append(True)
        return True

    def mock_upload_parquet(name, path):
        parquet_uploaded.append((name, path))
        return True

    monkeypatch.setattr("app.database.upload_pit_raw_bundle_to_db", mock_upload_bundle)
    monkeypatch.setattr("app.database.upload_parquet_to_db", mock_upload_parquet)

    # 1. Test poll_exchange_filings calls upload_pit_raw_bundle_to_db unconditionally
    class EmptyProvider:
        def fetch_raw_financials(self, *args, **kwargs):
            return []
        def discover_filings(self, *args, **kwargs):
            return []

    with patch("app.data_providers.nse_xbrl_provider.NseXbrlProvider", return_value=EmptyProvider()):
        with patch("app.data_providers.bse_corporate_provider.BseCorporateProvider", return_value=EmptyProvider()):
            watcher.poll_exchange_filings(target_symbols=["SBIN"], max_workers=1)

    assert len(bundle_uploaded) >= 1, "upload_pit_raw_bundle_to_db was not called after polling filings!"

    # 2. Test invalidate_and_rebuild_snapshot calls both upload_parquet_to_db and upload_pit_raw_bundle_to_db
    import pandas as pd
    test_snap = Path(tmpdir) / "test_snap.parquet"
    pd.DataFrame([{"symbol": "SBIN", "status": "FRESH"}]).to_parquet(test_snap)

    with patch("scripts.financial_filing_watcher.SNAPSHOT_PATH", test_snap):
        with patch("scripts.rebuild_pit_from_exchange.rebuild_canonical_pit_dataset") as mock_rebuild:
            mock_rebuild.return_value = pd.DataFrame([{"symbol": "SBIN", "current_ev_ebitda": 10.0}])
            watcher.invalidate_and_rebuild_snapshot(symbol=["SBIN"])

    assert any(name == "canonical_pit_rebuilt" for name, _ in parquet_uploaded), "upload_parquet_to_db was not called after snapshot rebuild!"


def test_partial_missing_balance_sheet_facts_reconciled(temp_watcher):
    """
    Verifies that when a local record has revenue/pat but total_debt/total_equity/ebit
    is null, detect_filing_changes recognizes CHANGED_PAYLOAD and reconciles the missing facts.
    """
    from scripts.financial_filing_watcher import FilingEventType
    watcher, tmpdir = temp_watcher
    sym = "TEST_PARTIAL"

    raw_dir = Path(tmpdir) / "pit_raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    watcher.pit_raw_dir = raw_dir

    # Local record has revenue=100 and net_profit=10, but total_debt=None, total_equity=None, ebit=None
    stock_json = raw_dir / f"{sym}.json"
    with open(stock_json, "w") as f:
        json.dump([{
            "symbol": sym,
            "period_end_date": "2024-03-31",
            "statement_type": "ANNUAL",
            "basis": "CONSOLIDATED",
            "revenue": 100.0,
            "net_profit": 10.0,
            "total_debt": None,
            "total_equity": None,
            "operating_profit": None,
        }], f)

    # Incoming exchange filing provides total_debt=50.0, total_equity=200.0, operating_profit=25.0
    incoming = {
        "filing_id": f"NSE_{sym}_2024-03-31",
        "period_end_date": "2024-03-31",
        "statement_type": "ANNUAL",
        "basis": "CONSOLIDATED",
        "source_exchange": "NSE",
        "facts": {
            "revenue": 100.0,
            "net_profit": 10.0,
            "total_debt": 50.0,
            "total_equity": 200.0,
            "operating_profit": 25.0,
        }
    }
    raw_payload = json.dumps(incoming).encode("utf-8")

    event = watcher.detect_filing_changes(sym, incoming, raw_payload)
    assert event.event_type == FilingEventType.CHANGED_PAYLOAD, f"Expected CHANGED_PAYLOAD, got {event.event_type}"

    # Verify merge updates the missing facts
    watcher._merge_into_pit_raw_filings(sym, incoming["facts"], "2024-03-31", "ANNUAL", "CONSOLIDATED")
    with open(stock_json) as f:
        updated = json.load(f)
    assert updated[0]["total_debt"] == 50.0
    assert updated[0]["total_equity"] == 200.0
    assert updated[0]["operating_profit"] == 25.0


def test_quarterly_gap_triggers_bootstrap(temp_watcher, monkeypatch):
    """
    Verifies that if an intermediate quarter is missing in the trailing 24 months
    (e.g. Q1 and Q3 present, but Q2 missing with > 120 days gap), bootstrap from 2015-01-01 is triggered.
    """
    from unittest.mock import patch
    watcher, tmpdir = temp_watcher
    sym = "TEST_Q_GAP"

    raw_dir = Path(tmpdir) / "pit_raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    watcher.pit_raw_dir = raw_dir

    # Has continuous annual filings from 2018 to 2024, BUT in 2024/2025:
    # 2024-06-30 (Q1) and 2024-12-31 (Q3) are present, but 2024-09-30 (Q2) is missing! (gap = 184 days)
    filings = [
        {"period_end_date": f"{y}-03-31", "statement_type": "ANNUAL", "revenue": 100, "net_profit": 10, "total_debt": 10, "total_equity": 50}
        for y in range(2018, 2025)
    ]
    filings.append({"period_end_date": "2024-06-30", "statement_type": "QUARTERLY", "revenue": 30, "net_profit": 3})
    filings.append({"period_end_date": "2024-12-31", "statement_type": "QUARTERLY", "revenue": 35, "net_profit": 4})

    with open(raw_dir / f"{sym}.json", "w") as f:
        json.dump(filings, f)

    watcher.approved_symbols = [sym]
    requested_cutoffs = []
    class MockNSE:
        def fetch_raw_financials(self, symbol, min_period_end_date=None, **kwargs):
            requested_cutoffs.append(min_period_end_date)
            return []
        def discover_filings(self, symbol):
            return []

    import pandas as pd
    with patch.object(watcher, "pit_raw_dir", raw_dir):
        with patch("pandas.read_parquet") as mock_read:
            mock_read.return_value = pd.DataFrame([{
                "symbol": sym, "latest_annual_period": "2024-03-31", "pit_freshness_status": "VALID",
                "sales_cagr_5y": 12.0, "current_ev_ebitda": 15.0, "debt_to_equity": 0.2, "roce_5y_avg": 18.0,
                "provenance_status": "CERTIFIED", "is_bfsi": False, "is_structural_ineligible": False, "filing_gap_detected": False
            }])
            with patch("app.data_providers.nse_xbrl_provider.NseXbrlProvider", return_value=MockNSE()):
                with patch("app.data_providers.bse_corporate_provider.BseCorporateProvider", return_value=None):
                    watcher.poll_exchange_filings(target_symbols=[sym], max_workers=1)

    assert requested_cutoffs and requested_cutoffs[0] == "2024-03-31", (
        f"Expected scoped gap cutoff '2024-03-31' due to quarterly gap, got {requested_cutoffs}"
    )


def test_missing_canonical_metrics_triggers_bootstrap(temp_watcher, monkeypatch):
    """
    Verifies that if a stock has valid continuous raw files, but its canonical row
    is UNCERTIFIED or missing EV/EBITDA, bootstrap from 2015-01-01 is triggered to recover it.
    """
    from unittest.mock import patch
    watcher, tmpdir = temp_watcher
    sym = "TEST_UNCERT"

    raw_dir = Path(tmpdir) / "pit_raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    watcher.pit_raw_dir = raw_dir

    filings = [
        {"period_end_date": f"{y}-03-31", "statement_type": "ANNUAL", "revenue": 100, "net_profit": 10, "total_debt": 10, "total_equity": 50}
        for y in range(2018, 2027)
    ]
    with open(raw_dir / f"{sym}.json", "w") as f:
        json.dump(filings, f)

    watcher.approved_symbols = [sym]
    requested_cutoffs = []
    class MockNSE:
        def fetch_raw_financials(self, symbol, min_period_end_date=None, **kwargs):
            requested_cutoffs.append(min_period_end_date)
            return []
        def discover_filings(self, symbol):
            return []

    import pandas as pd
    with patch.object(watcher, "pit_raw_dir", raw_dir):
        with patch("pandas.read_parquet") as mock_read:
            # Row has valid annual period, but provenance_status is UNCERTIFIED and EV/EBITDA is NaN!
            mock_read.return_value = pd.DataFrame([{
                "symbol": sym, "latest_annual_period": "2026-03-31", "pit_freshness_status": "VALID",
                "sales_cagr_5y": 15.0, "current_ev_ebitda": None, "debt_to_equity": 0.2, "roce_5y_avg": 20.0,
                "provenance_status": "UNCERTIFIED", "is_bfsi": False, "is_structural_ineligible": False, "filing_gap_detected": False
            }])
            with patch("app.data_providers.nse_xbrl_provider.NseXbrlProvider", return_value=MockNSE()):
                with patch("app.data_providers.bse_corporate_provider.BseCorporateProvider", return_value=None):
                    watcher.poll_exchange_filings(target_symbols=[sym], max_workers=1)

    assert get_historical_cutoff_date() in requested_cutoffs, f"Expected {get_historical_cutoff_date()} cutoff due to UNCERTIFIED status, got {requested_cutoffs}"


def test_incremental_sweep_uses_latest_period_cutoff(temp_watcher):
    """
    Verifies that when a stock has complete and certified multi-year data:
    1. The sweep uses min_period_end_date = latest_local_period (incremental sweep, not 2015-01-01).
    2. In the next run if polled recently, it skips in 0ms without hitting exchange API.
    """
    from unittest.mock import patch, MagicMock
    import pandas as pd
    from datetime import datetime, timezone

    watcher, tmpdir = temp_watcher
    sym = "TEST_COMPLETE"

    raw_dir = Path(tmpdir) / "pit_raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    watcher.pit_raw_dir = raw_dir

    # Full annuals 2018-2025, and quarterly filings through 2026-06-30 (missing 2026-09-30)
    filings = []
    for y in range(2018, 2026):
        filings.append({
            "period_end_date": f"{y}-03-31",
            "statement_type": "ANNUAL",
            "revenue": 1000 * (y - 2017),
            "net_profit": 100 * (y - 2017),
            "ebit": 150 * (y - 2017),
            "total_debt": 50,
            "total_equity": 500,
        })
        for q_month in ["06-30", "09-30", "12-31"]:
            filings.append({
                "period_end_date": f"{y}-{q_month}",
                "statement_type": "QUARTERLY",
                "revenue": 250,
                "net_profit": 25,
                "ebit": 40,
                "total_debt": 50,
                "total_equity": 500,
            })
    # 2026 FY: Annual 2026-03-31 and Q1 2026-06-30 (leaving 2026-09-30 missing to trigger incremental fetch from 2026-06-30)
    filings.append({
        "period_end_date": "2026-03-31",
        "statement_type": "ANNUAL",
        "revenue": 9000,
        "net_profit": 900,
        "ebit": 1350,
        "total_debt": 50,
        "total_equity": 500,
    })
    filings.append({
        "period_end_date": "2026-06-30",
        "statement_type": "QUARTERLY",
        "revenue": 250,
        "net_profit": 25,
        "ebit": 40,
        "total_debt": 50,
        "total_equity": 500,
    })
    with open(raw_dir / f"{sym}.json", "w") as f:
        json.dump(filings, f)

    watcher.approved_symbols = [sym]
    requested_cutoffs = []
    class MockNSE:
        def fetch_raw_financials(self, symbol, min_period_end_date=None, **kwargs):
            requested_cutoffs.append(min_period_end_date)
            return []
        def discover_filings(self, symbol):
            return []

    with patch.object(watcher, "pit_raw_dir", raw_dir):
        with patch("pandas.read_parquet") as mock_read:
            mock_read.return_value = pd.DataFrame([{
                "symbol": sym, "latest_annual_period": "2026-03-31", "pit_freshness_status": "VALID",
                "sales_cagr_5y": 15.0, "current_ev_ebitda": 12.5, "debt_to_equity": 0.1, "roce_5y_avg": 22.0,
                "provenance_status": "CERTIFIED", "is_bfsi": False, "is_structural_ineligible": False, "filing_gap_detected": False
            }])
            with patch("app.data_providers.nse_xbrl_provider.NseXbrlProvider", return_value=MockNSE()):
                with patch("app.data_providers.bse_corporate_provider.BseCorporateProvider", return_value=None):
                    # Run 1: Not polled recently and missing 2026-09-30 -> fetch with min_period_end_date = "2026-06-30" (latest local period)
                    watcher.poll_exchange_filings(target_symbols=[sym], max_workers=1)

    assert len(requested_cutoffs) == 1
    assert requested_cutoffs[0] == "2026-06-30", f"Expected incremental cutoff 2026-06-30, got {requested_cutoffs[0]}"

    # State now has last_polled_at set
    assert sym in watcher.state
    assert "last_polled_at" in watcher.state[sym]

    # Run 2: Polled recently within 6 hours -> MUST skip completely with 0 exchange calls
    requested_cutoffs.clear()
    with patch.object(watcher, "pit_raw_dir", raw_dir):
        with patch("pandas.read_parquet") as mock_read:
            mock_read.return_value = pd.DataFrame([{
                "symbol": sym, "latest_annual_period": "2026-03-31", "pit_freshness_status": "VALID",
                "sales_cagr_5y": 15.0, "current_ev_ebitda": 12.5, "debt_to_equity": 0.1, "roce_5y_avg": 22.0,
                "provenance_status": "CERTIFIED", "is_bfsi": False, "is_structural_ineligible": False, "filing_gap_detected": False
            }])
            with patch("app.data_providers.nse_xbrl_provider.NseXbrlProvider", return_value=MockNSE()):
                with patch("app.data_providers.bse_corporate_provider.BseCorporateProvider", return_value=None):
                    watcher.poll_exchange_filings(target_symbols=[sym], max_workers=1)

    assert len(requested_cutoffs) == 0, "Expected complete skip on subsequent run within 6 hours"


def test_periodic_sync_and_progress_telemetry(temp_watcher, monkeypatch):
    """
    Verifies that periodic sync / batch progress saves data to DB and emits
    progress and pending count telemetry via update_scanner_run_progress and upsert_scanner_health.
    """
    from unittest.mock import patch, MagicMock
    import pandas as pd
    from types import SimpleNamespace

    watcher, tmpdir = temp_watcher
    syms = ["SYM_A", "SYM_B"]

    raw_dir = Path(tmpdir) / "pit_raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    watcher.pit_raw_dir = raw_dir

    for s in syms:
        with open(raw_dir / f"{s}.json", "w") as f:
            json.dump([], f)

    progress_calls = []
    def mock_update_progress(run_id, processed_count, total_count, summary_notes, metrics_json=None):
        progress_calls.append({
            "run_id": run_id,
            "processed": processed_count,
            "total": total_count,
            "pending": total_count - processed_count,
            "notes": summary_notes,
            "metrics": metrics_json,
        })

    health_calls = []
    def mock_upsert_health(**kwargs):
        health_calls.append(kwargs)

    run_ctx = SimpleNamespace(run_id="test_run_progress_123")

    monkeypatch.setenv("FILING_WATCHER_TIME_SYNC_INTERVAL", "0.001") # Force time sync trigger
    monkeypatch.setenv("FILING_WATCHER_BATCH_SYNC_SIZE", "1")       # Force batch size trigger

    class MockNSE:
        def fetch_raw_financials(self, symbol, **kwargs):
            return []
        def discover_filings(self, symbol):
            return []

    with patch.object(watcher, "pit_raw_dir", raw_dir):
        with patch("pandas.read_parquet") as mock_read:
            mock_read.return_value = pd.DataFrame()
            with patch("app.data_providers.nse_xbrl_provider.NseXbrlProvider", return_value=MockNSE()):
                with patch("app.data_providers.bse_corporate_provider.BseCorporateProvider", return_value=None):
                    with patch("app.database.update_scanner_run_progress", side_effect=mock_update_progress):
                        with patch("app.database.upsert_scanner_health", side_effect=mock_upsert_health):
                            with patch.object(watcher, "invalidate_and_rebuild_snapshot", return_value=True):
                                watcher.poll_exchange_filings(target_symbols=syms, max_workers=1, run_ctx=run_ctx)

    assert len(progress_calls) >= 1
    last_prog = progress_calls[-1]
    assert last_prog["run_id"] == "test_run_progress_123"
    assert last_prog["processed"] == 2
    assert last_prog["total"] == 2
    assert last_prog["pending"] == 0
    assert last_prog["metrics"]["pending_count"] == 0
    assert last_prog["metrics"]["processed_count"] == 2


def test_calendar_year_tail_gap_not_flagged(temp_watcher, monkeypatch):
    """Verify calendar-year companies (ending Dec 31) are not falsely flagged as missing completed FY."""
    watcher, tmpdir = temp_watcher
    sym = "ABB"
    monkeypatch.setattr(watcher, "approved_symbols", [sym])

    raw_dir = Path(tmpdir) / "pit_raw_filings"
    raw_dir.mkdir(parents=True, exist_ok=True)

    abb_filings = [
        {"period_end_date": f"{y}-12-31", "statement_type": "ANNUAL", "revenue": 1000 + y, "net_profit": 100 + y, "exchange": "NSE"}
        for y in range(2020, 2026)
    ]
    # Add calendar-year completed quarters for 2026 (Q1 March, Q2 June, Q3 Sept)
    for q_month in ["03-31", "06-30", "09-30"]:
        abb_filings.append({"period_end_date": f"2026-{q_month}", "statement_type": "QUARTERLY", "revenue": 300, "net_profit": 30, "exchange": "NSE"})
    with open(raw_dir / f"{sym}.json", "w") as f:
        json.dump(abb_filings, f)

    watcher.state[sym] = {"bootstrap_completed": True}

    mock_bse = MagicMock()
    mock_nse = MagicMock()
    mock_nse.fetch_raw_financials.return_value = []

    with patch.object(watcher, "pit_raw_dir", raw_dir):
        with patch("pandas.read_parquet") as mock_read:
            mock_read.return_value = pd.DataFrame([{
                "symbol": sym,
                "is_bfsi": False,
                "latest_annual_period": "2025-12-31",
                "pit_freshness_status": "FRESH",
                "filing_gap_detected": False,
                "provenance_status": "CERTIFIED",
                "sales_cagr_5y": 12.5,
                "pat_cagr_5y": 15.0,
                "roce_5y_avg": 18.0,
                "debt_to_equity": 0.05,
                "current_ev_ebitda": 25.0,
                "is_structural_ineligible": False,
            }])
            with patch("app.data_providers.nse_xbrl_provider.NseXbrlProvider", return_value=mock_nse):
                with patch("app.data_providers.bse_corporate_provider.BseCorporateProvider", return_value=mock_bse):
                    watcher.poll_exchange_filings(target_symbols=[sym], as_of_date=date(2026, 10, 21), max_workers=1)

    assert mock_bse.fetch_raw_financials.call_count == 0


def test_skip_bse_when_nse_provides_filings(temp_watcher, monkeypatch):
    """Verify that BSE API is NOT queried when NSE returns valid filings or stock is NSE-primary."""
    watcher, tmpdir = temp_watcher
    sym = "TESTSYM"
    monkeypatch.setattr(watcher, "approved_symbols", [sym])

    raw_dir = Path(tmpdir) / "pit_raw_filings"
    raw_dir.mkdir(parents=True, exist_ok=True)

    mock_record = MagicMock()
    mock_record.period_end_date = "2026-06-30"
    mock_record.period_type = "QUARTERLY"
    mock_record.consolidation.value = "CONSOLIDATED"
    mock_record.revenue = 100.0
    mock_record.net_profit = 10.0
    mock_record.ebit = 15.0
    mock_record.eps = 2.0
    mock_record.total_debt = 0.0
    mock_record.total_equity = 50.0
    mock_record.operating_cash_flow = None
    mock_record.shares_outstanding = 1000
    mock_record.availability_date = "2026-07-15T00:00:00"
    mock_record.filing_id = "NSE_TESTSYM_2026-06-30"
    mock_record.broadcast_timestamp = "2026-07-15T00:00:00"

    mock_annual = MagicMock()
    mock_annual.period_end_date = "2026-03-31"
    mock_annual.period_type = "ANNUAL"
    mock_annual.consolidation.value = "CONSOLIDATED"
    mock_annual.revenue = 400.0
    mock_annual.net_profit = 40.0
    mock_annual.ebit = 60.0
    mock_annual.eps = 8.0
    mock_annual.total_debt = 0.0
    mock_annual.total_equity = 50.0
    mock_annual.operating_cash_flow = 35.0
    mock_annual.shares_outstanding = 1000
    mock_annual.availability_date = "2026-05-15T00:00:00"
    mock_annual.filing_id = "NSE_TESTSYM_2026-03-31_ANN"
    mock_annual.broadcast_timestamp = "2026-05-15T00:00:00"

    mock_nse = MagicMock()
    mock_nse.fetch_raw_financials.return_value = [mock_annual, mock_record]

    mock_bse = MagicMock()

    with patch.object(watcher, "pit_raw_dir", raw_dir):
        with patch("pandas.read_parquet") as mock_read:
            mock_read.return_value = pd.DataFrame()
            with patch("app.data_providers.nse_xbrl_provider.NseXbrlProvider", return_value=mock_nse):
                with patch("app.data_providers.bse_corporate_provider.BseCorporateProvider", return_value=mock_bse):
                    with patch.object(watcher, "invalidate_and_rebuild_snapshot"):
                        with patch("app.database.upload_pit_raw_bundle_to_db"):
                            with patch("app.database.update_scanner_run_progress"):
                                watcher.poll_exchange_filings(target_symbols=[sym], as_of_date=date(2026, 10, 21), max_workers=1)

    assert mock_bse.resolve_bse_scrip_code.call_count == 0
    assert mock_bse.fetch_raw_financials.call_count == 0
    assert mock_bse.discover_filings.call_count == 0


def test_nse_xbrl_skip_keys_avoids_redownload_of_half_year_and_standalone():
    """Verify HALF_YEARLY/HALF_YEAR and STANDALONE filings are skipped via skip_keys without re-downloading."""
    from app.data_providers.nse_xbrl_provider import NseXbrlProvider

    prov = NseXbrlProvider()
    filings = [
        {
            "symbol": "ETHOSLTD",
            "fromDate": "01-Apr-2024",
            "toDate": "30-Sep-2024",
            "period": "Half-Yearly",
            "consolidated": "Consolidated",
            "reInd": "N",
            "xbrl": "https://example.com/hy.xml",
            "broadCastDate": "10-Nov-2024 12:00:00",
        },
        {
            "symbol": "ETHOSLTD",
            "fromDate": "01-Apr-2023",
            "toDate": "31-Mar-2024",
            "period": "Annual",
            "consolidated": "Standalone",
            "reInd": "N",
            "xbrl": "https://example.com/sa_annual.xml",
            "broadCastDate": "20-May-2024 12:00:00",
        },
        {
            "symbol": "ETHOSLTD",
            "fromDate": "01-Apr-2023",
            "toDate": "31-Dec-2023",
            "period": "Nine Months",
            "consolidated": "Standalone",
            "reInd": "N",
            "xbrl": "https://example.com/9m_sa.xml",
            "broadCastDate": "10-Feb-2024 12:00:00",
        },
        {
            "symbol": "ETHOSLTD",
            "fromDate": "01-Apr-2025",
            "toDate": "30-Jun-2025",
            "period": "Quarterly",
            "consolidated": "Consolidated",
            "reInd": "N",
            "xbrl": "https://example.com/missing_q1.xml",
            "broadCastDate": "10-Aug-2025 12:00:00",
        },
    ]

    skip_keys = {
        ("2024-09-30", "CONSOLIDATED", "HALF_YEARLY"),
        ("2024-03-31", "STANDALONE", "ANNUAL"),
        ("2023-12-31", "STANDALONE", "HALF_YEAR"),
    }

    with patch.object(prov, "discover_filings", return_value=filings), \
         patch.object(prov, "deduplicate_and_filter_filings", return_value=filings), \
         patch.object(prov, "download_xbrl_file", return_value=None) as mock_dl:
        prov.fetch_raw_financials("ETHOSLTD", min_period_end_date="2020-01-01", skip_keys=skip_keys)

    # Only the genuinely missing 2025-06-30 Q1 XBRL should be downloaded
    mock_dl.assert_called_once_with("https://example.com/missing_q1.xml")


def test_old_reind_y_filing_skipped_when_in_skip_keys():
    """Verify >2Y old reInd='Y' revisions already in skip_keys are not re-downloaded."""
    from app.data_providers.nse_xbrl_provider import NseXbrlProvider

    prov = NseXbrlProvider()
    filings = [
        {
            "symbol": "AARTIIND",
            "fromDate": "01-Apr-2022",
            "toDate": "31-Mar-2023",
            "period": "Annual",
            "consolidated": "Consolidated",
            "reInd": "Y",
            "xbrl": "https://example.com/old_rev.xml",
            "broadCastDate": "20-May-2023 12:00:00",
        },
        {
            "symbol": "AARTIIND",
            "fromDate": "01-Apr-2025",
            "toDate": "30-Jun-2025",
            "period": "Quarterly",
            "consolidated": "Consolidated",
            "reInd": "N",
            "xbrl": "https://example.com/new_q1.xml",
            "broadCastDate": "10-Aug-2025 12:00:00",
        },
    ]
    skip_keys = {("2023-03-31", "CONSOLIDATED", "ANNUAL")}

    with patch.object(prov, "discover_filings", return_value=filings), \
         patch.object(prov, "deduplicate_and_filter_filings", return_value=filings), \
         patch.object(prov, "download_xbrl_file", return_value=None) as mock_dl:
        prov.fetch_raw_financials("AARTIIND", min_period_end_date="2020-01-01", skip_keys=skip_keys)

    mock_dl.assert_called_once_with("https://example.com/new_q1.xml")


def test_data_insufficient_with_6y_annuals_scopes_cutoff_to_quarterly_gap(temp_watcher):
    """Verify DATA_INSUFFICIENT snapshot with >=6 annuals and a 2025 quarterly gap scopes cutoff to 2025-03-31."""
    watcher, tmpdir = temp_watcher
    sym = "TEST_SCOPED_Q"
    raw_dir = Path(tmpdir) / "pit_raw_scoped"
    raw_dir.mkdir(parents=True, exist_ok=True)
    watcher.pit_raw_dir = raw_dir

    filings = [
        {"period_end_date": f"{y}-03-31", "statement_type": "ANNUAL", "revenue": 100, "net_profit": 10, "total_debt": 5, "total_equity": 50}
        for y in range(2020, 2027)
    ]
    # Include an old >2Y quarterly record with null rev/pat (should still be in skip_keys)
    filings.append({"period_end_date": "2020-09-30", "statement_type": "QUARTERLY", "revenue": None, "net_profit": None})
    for qp in ("2024-06-30", "2024-09-30", "2024-12-31", "2025-03-31", "2025-09-30"):
        filings.append({"period_end_date": qp, "statement_type": "QUARTERLY", "revenue": 30, "net_profit": 3})

    with open(raw_dir / f"{sym}.json", "w") as f:
        json.dump(filings, f)

    watcher.approved_symbols = [sym]
    captured = []

    class MockNSE:
        def fetch_raw_financials(self, symbol, min_period_end_date=None, skip_keys=None, **kwargs):
            captured.append((min_period_end_date, skip_keys or set()))
            return []
        def discover_filings(self, symbol):
            return []

    with patch.object(watcher, "pit_raw_dir", raw_dir):
        with patch("pandas.read_parquet") as mock_read:
            mock_read.return_value = pd.DataFrame([{
                "symbol": sym, "latest_annual_period": "2026-03-31", "pit_freshness_status": "DATA_INSUFFICIENT",
                "sales_cagr_5y": 12.0, "current_ev_ebitda": 15.0, "debt_to_equity": 0.2, "roce_5y_avg": 18.0,
                "provenance_status": "PARTIAL", "is_bfsi": False, "is_structural_ineligible": False, "filing_gap_detected": True
            }])
            with patch("app.data_providers.nse_xbrl_provider.NseXbrlProvider", return_value=MockNSE()):
                with patch("app.data_providers.bse_corporate_provider.BseCorporateProvider", return_value=None):
                    watcher.poll_exchange_filings(target_symbols=[sym], as_of_date=date(2026, 12, 4), max_workers=1)

    assert captured, "Expected NSE fetch call"
    cutoff_used, keys_used = captured[0]
    assert cutoff_used == "2025-03-31", f"Expected scoped cutoff '2025-03-31', got {cutoff_used}"
    assert ("2020-09-30", "CONSOLIDATED", "QUARTERLY") in keys_used


def test_sme_half_yearly_and_bse_only_handling(temp_watcher):
    """Verify SME half-yearly filers skip in 0ms without false 120d gap, and BSE-only skips NSE."""
    watcher, tmpdir = temp_watcher
    sme_sym = "KODYTECH"
    bse_sym = "543210"
    raw_dir = Path(tmpdir) / "pit_raw_arch"
    raw_dir.mkdir(parents=True, exist_ok=True)
    watcher.pit_raw_dir = raw_dir

    # SME half-yearly filer: only -03-31 and -09-30 (183d apart), evaluated on Q3 date (2026-01-15 -> target 2025-09-30)
    sme_filings = [
        {"period_end_date": "2023-03-31", "statement_type": "ANNUAL", "revenue": 40, "net_profit": 4, "total_debt": 1, "total_equity": 15},
        {"period_end_date": "2023-09-30", "statement_type": "HALF_YEARLY", "revenue": 25, "net_profit": 2},
        {"period_end_date": "2024-03-31", "statement_type": "ANNUAL", "revenue": 50, "net_profit": 5, "total_debt": 1, "total_equity": 20},
        {"period_end_date": "2024-09-30", "statement_type": "HALF_YEARLY", "revenue": 30, "net_profit": 3},
        {"period_end_date": "2025-03-31", "statement_type": "ANNUAL", "revenue": 60, "net_profit": 6, "total_debt": 1, "total_equity": 25},
        {"period_end_date": "2025-09-30", "statement_type": "HALF_YEARLY", "revenue": 35, "net_profit": 4},
    ]
    (raw_dir / f"{sme_sym}.json").write_text(json.dumps(sme_filings))

    watcher.approved_symbols = [sme_sym, bse_sym]
    nse_called_for = []
    bse_called_for = []

    class MockNSE:
        def fetch_raw_financials(self, symbol, **kwargs):
            nse_called_for.append(symbol)
            return []
        def discover_filings(self, symbol):
            return []

    class MockBSE:
        def resolve_bse_scrip_code(self, symbol):
            bse_called_for.append(symbol)
            return symbol
        def fetch_raw_financials(self, symbol):
            return []
        def discover_filings(self, symbol):
            return []

    with patch.object(watcher, "pit_raw_dir", raw_dir):
        with patch("pandas.read_parquet") as mock_read:
            mock_read.return_value = pd.DataFrame([
                {
                    "symbol": sme_sym, "latest_annual_period": "2025-03-31", "pit_freshness_status": "VALID",
                    "listing_age_years": 2.5,
                    "sales_cagr_5y": None, "current_ev_ebitda": 15.0, "debt_to_equity": 0.1, "roce_5y_avg": 20.0,
                    "provenance_status": "CERTIFIED", "is_bfsi": False, "is_structural_ineligible": True, "filing_gap_detected": False
                }
            ])
            with patch("app.data_providers.nse_xbrl_provider.NseXbrlProvider", return_value=MockNSE()):
                with patch("app.data_providers.bse_corporate_provider.BseCorporateProvider", return_value=MockBSE()):
                    with patch.object(watcher, "invalidate_and_rebuild_snapshot"):
                        with patch("app.database.upload_pit_raw_bundle_to_db"):
                            with patch("app.database.update_scanner_run_progress"):
                                watcher.poll_exchange_filings(target_symbols=[sme_sym, bse_sym], as_of_date=date(2026, 1, 15), max_workers=1)

    assert sme_sym not in nse_called_for, f"SME half-yearly filer should skip in 0ms, but NSE was called: {nse_called_for}"
    assert bse_sym not in nse_called_for, f"BSE-only symbol should skip NSE, but NSE was called: {nse_called_for}"
    assert bse_sym in bse_called_for, f"BSE-only symbol should poll BSE: {bse_called_for}"


def test_merge_batch_into_pit_raw_filings_single_pass(temp_watcher):
    """Verify _merge_batch_into_pit_raw_filings persists 25 filings in one pass preserving facts."""
    watcher, tmpdir = temp_watcher
    raw_dir = Path(tmpdir) / "pit_raw_batch"
    raw_dir.mkdir(parents=True, exist_ok=True)
    watcher.pit_raw_dir = raw_dir

    # Seed one existing record with total_debt=42.0 that incoming partial update lacks
    (raw_dir / "BATCHSYM.json").write_text(json.dumps([
        {
            "symbol": "BATCHSYM",
            "period_end_date": "2024-03-31",
            "statement_type": "ANNUAL",
            "basis": "CONSOLIDATED",
            "revenue": 100.0,
            "net_profit": 10.0,
            "total_debt": 42.0,
            "total_equity": 80.0,
        }
    ]))

    entries = [
        ({"revenue": 110.0, "net_profit": 12.0, "total_debt": None}, "2024-03-31", "ANNUAL", "CONSOLIDATED")
    ]
    for y in range(2020, 2026):
        for m in ("06-30", "09-30", "12-31", "03-31"):
            entries.append(({"revenue": 25.0, "net_profit": 3.0}, f"{y}-{m}", "QUARTERLY", "CONSOLIDATED"))

    watcher._merge_batch_into_pit_raw_filings("BATCHSYM", entries, defer_db_sync=True, defer_state_save=True)

    saved = json.loads((raw_dir / "BATCHSYM.json").read_text())
    assert len(saved) == 25
    ann_2024 = [r for r in saved if r["period_end_date"] == "2024-03-31" and r["statement_type"] == "ANNUAL"][0]
    assert ann_2024["revenue"] == 110.0
    assert ann_2024["total_debt"] == 42.0
    assert watcher.state["BATCHSYM"]["latest_filing_date"] == "2025-12-31"




