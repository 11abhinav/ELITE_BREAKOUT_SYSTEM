#!/usr/bin/env python3
"""
scripts/financial_filing_watcher.py
===================================
Periodic Financial Filing Watcher, Event Detector & Dependency-Based Snapshot Invalidator.

PURPOSE:
  Solves the financial data freshness problem:
  "Do we know whether a newer or amended financial filing now exists?"
  
  Does NOT run heavy fetches inside the 17:00 scan loop.
  Instead runs as a decoupled event watcher that:
    1. DISCOVERS: Polls NSE/BSE corporate announcements & integrated filings.
    2. DETECTS: Categorizes events as NEW, AMENDED, RESTATED, or UNSEEN_PERIOD.
    3. INGESTS: Immutable raw payload storage, SHA256 hashing, fact normalization.
    4. INVALIDATES & REBUILDS: Dependency-based granular metric recalculation,
       updating the canonical financial snapshot for the next scanner run.

SCANNER CONTRACT:
  - 17:00 Scanner checks canonical snapshot status:
      • FRESH / VALID      -> Evaluate normally
      • UPDATE_PENDING     -> DATA_INSUFFICIENT -> Block BUY
      • STALE              -> DATA_STALE        -> Block BUY
      • NEW INGESTED       -> Immediately consume updated snapshot

Usage:
  python3 scripts/financial_filing_watcher.py [--poll] [--symbol SYMBOL] [--force-rebuild]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import os
import sys
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple, Union
from zoneinfo import ZoneInfo

# Ensure repository root is position 0 on sys.path
BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))
APP_DIR = BASE_DIR / "app"
if str(APP_DIR) in sys.path:
    sys.path.remove(str(APP_DIR))
sys.path.append(str(APP_DIR))

import numpy as np
import pandas as pd

try:
    from app.financial_data_integrity import (
        DataStatus,
        StatementBasis,
        check_pit_freshness,
        detect_annual_fiscal_gaps,
        compute_cagr_pit,
        compute_ev_ebitda,
        derive_and_validate_shares,
        validate_share_count,
        reconcile_nse_bse_fact,
        classify_statement_type,
        is_half_yearly_filer,
    )
except ImportError:
    from financial_data_integrity import (
        DataStatus,
        StatementBasis,
        check_pit_freshness,
        detect_annual_fiscal_gaps,
        compute_cagr_pit,
        compute_ev_ebitda,
        derive_and_validate_shares,
        validate_share_count,
        reconcile_nse_bse_fact,
        classify_statement_type,
        is_half_yearly_filer,
    )

try:
    from app.live_fundamental_scanner import (
        ApprovedUniverseRegistry,
        _get_pit_filings,
    )
except ImportError:
    from live_fundamental_scanner import (
        ApprovedUniverseRegistry,
        _get_pit_filings,
    )

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("filling scanner")

STATE_FILE = BASE_DIR / "data" / "filing_watcher_state.json"
EVENTS_LOG_FILE = BASE_DIR / "data" / "filing_invalidation_events.jsonl"
SNAPSHOT_PATH = BASE_DIR / "data" / "canonical_pit_rebuilt.parquet"
EXCHANGE_DIR = BASE_DIR / "data" / "exchange_financials"

# [RULE 67 CHANGE-RATIONALE: OPTIMAL_FILING_LOOKBACK_v1.0]
# The maximum fundamental lookback needed by ANY scanner in the Elite Breakout System is 5 years
# (5Y Sales CAGR, 5Y PAT CAGR, 5Y ROCE average, 5Y CFO/PAT cumulative).
# Per user requirement (max_years + 1 = 6 years):
# We fetch 6 years of historical filings (e.g. from (current_year - 6)-01-01 -> 2020-01-01 in 2026).
# Ingestion from 2015 was downloading 11 years (50+ XBRL XML documents per stock), causing massive
# network latency (2+ hours runtime) for disclosures from 2015-2019 that no scanner ever inspects.
MAX_SCANNER_LOOKBACK_YEARS = 5
BUFFER_YEARS = 1
HISTORICAL_LOOKBACK_YEARS = MAX_SCANNER_LOOKBACK_YEARS + BUFFER_YEARS  # 6 years


def get_historical_cutoff_date(reference_date: Optional[date] = None) -> str:
    """Returns the ISO start date for historical filing ingestion (e.g. '2020-01-01')."""
    ref_year = (reference_date or date.today()).year
    cutoff_year = ref_year - HISTORICAL_LOOKBACK_YEARS
    return f"{cutoff_year}-01-01"


def get_latest_concluded_quarter(reference_date: Optional[Union[date, str]] = None) -> str:
    """
    Dynamically returns the ISO period end date (YYYY-MM-DD) of the latest closed
    fiscal quarter in the Indian market relative to reference_date.
    
    Indian quarters end on March 31 (-03-31), June 30 (-06-30), September 30 (-09-30),
    and December 31 (-12-31). A quarter cannot have official earnings filings until that
    quarter has officially concluded.
    """
    if reference_date is None:
        try:
            from zoneinfo import ZoneInfo
            dt = datetime.now(ZoneInfo("Asia/Kolkata")).date()
        except Exception:
            dt = date.today()
    elif isinstance(reference_date, str):
        try:
            dt = datetime.strptime(reference_date[:10], "%Y-%m-%d").date()
        except Exception:
            dt = date.today()
    elif isinstance(reference_date, datetime):
        dt = reference_date.date()
    else:
        dt = reference_date

    y = dt.year
    m = dt.month

    if m in (1, 2, 3):
        return f"{y - 1}-12-31"
    elif m in (4, 5, 6):
        return f"{y}-03-31"
    elif m in (7, 8, 9):
        return f"{y}-06-30"
    else:
        return f"{y}-09-30"


class FilingEventType(str, Enum):
    NEW_FILING             = "NEW_FILING"
    AMENDED_FILING         = "AMENDED_FILING"
    RESTATED_FILING        = "RESTATED_FILING"
    UNSEEN_PERIOD          = "UNSEEN_PERIOD"
    CHANGED_PAYLOAD        = "CHANGED_PAYLOAD"
    NO_CHANGE              = "NO_CHANGE"


class SnapshotFreshnessStatus(str, Enum):
    FRESH           = "FRESH"
    UPDATE_PENDING  = "UPDATE_PENDING"
    STALE           = "STALE"
    INVALID         = "INVALID"


@dataclass
class FilingEvent:
    """Represents a discovered financial filing event."""
    symbol: str
    exchange: str
    filing_id: str
    period_end_date: str
    statement_type: str        # ANNUAL or QUARTERLY
    basis: str                 # CONSOLIDATED or STANDALONE
    event_type: FilingEventType
    broadcast_timestamp: str
    retrieved_timestamp: str
    source_hash: str
    payload_path: str
    affected_metrics: List[str] = field(default_factory=list)
    raw_facts: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        norm = _normalize_iso_date(self.period_end_date)
        if norm:
            self.period_end_date = norm
        elif self.raw_facts and isinstance(self.raw_facts, dict):
            raw_to = self.raw_facts.get("toDate") or self.raw_facts.get("period_end_date") or self.raw_facts.get("periodEnd")
            norm_raw = _normalize_iso_date(raw_to)
            if norm_raw:
                self.period_end_date = norm_raw

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["event_type"] = self.event_type.value if hasattr(self.event_type, "value") else str(self.event_type)
        norm = _normalize_iso_date(d.get("period_end_date"))
        if norm:
            d["period_end_date"] = norm
        elif self.raw_facts and isinstance(self.raw_facts, dict):
            raw_to = self.raw_facts.get("toDate") or self.raw_facts.get("period_end_date") or self.raw_facts.get("periodEnd")
            norm_raw = _normalize_iso_date(raw_to)
            if norm_raw:
                d["period_end_date"] = norm_raw
        return d


def _normalize_iso_date(val: Any) -> Optional[str]:
    """Normalizes any exchange date string (e.g. '31-Mar-2020', '31-03-2020') into standard ISO YYYY-MM-DD.
    [RULE 67 CHANGE-RATIONALE: Enforces strict calendar sanity (1990 <= year <= current_year + 1). Auto-heals
    clerical century keyboard slips (e.g. 3025 -> 2025 where clerk hit key 3 adjacent to 2). Prevents future date corruptions.]
    """
    if not val:
        return None
    s = str(val).strip()
    import re
    from zoneinfo import ZoneInfo
    now_year = datetime.now(ZoneInfo("Asia/Kolkata")).year
    max_year = now_year + 1

    def _sanitize_iso(iso_cand: str) -> Optional[str]:
        if not iso_cand or not re.match(r"^\d{4}-\d{2}-\d{2}$", iso_cand):
            return None
        try:
            dt = datetime.strptime(iso_cand, "%Y-%m-%d")
            y, m, d = dt.year, dt.month, dt.day
            if 3000 <= y <= 3099:
                y = 2000 + (y - 3000)
                iso_cand = f"{y:04d}-{m:02d}-{d:02d}"
            if 1990 <= y <= max_year:
                return iso_cand
            return None
        except ValueError:
            return None

    if re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        san = _sanitize_iso(s)
        if san:
            return san

    try:
        from app.data_providers.nse_xbrl_provider import _parse_date_to_iso
        res = _parse_date_to_iso(s)
        if res:
            san = _sanitize_iso(res)
            if san:
                return san
    except Exception:
        pass

    for fmt in ("%d-%b-%Y", "%d-%b-%y", "%d-%B-%Y", "%d-%B-%y", "%d-%m-%Y", "%d-%m-%y", "%Y/%m/%d", "%d/%m/%Y", "%Y-%m-%d %H:%M:%S", "%Y%m%d"):
        try:
            clean_token = s.split()[0]
            d = datetime.strptime(clean_token, fmt).strftime("%Y-%m-%d")
            san = _sanitize_iso(d)
            if san:
                return san
        except Exception:
            pass
    return None


_WATCHER_LOCK = threading.Lock()
_WATCHER_LOCK_ACQUIRED_AT: Optional[float] = None
_WATCHER_LOCK_OWNER: Optional[str] = None
_ACTIVE_WATCHER_STOP_CTX: Any = None


class FinancialFilingWatcher:
    """
    Decoupled financial filing watcher, detector, and dependency-based invalidator.
    """

    def __init__(
        self,
        state_file: Path = STATE_FILE,
        events_log: Path = EVENTS_LOG_FILE,
        pit_raw_dir: Optional[Path] = None,
    ):
        self.state_file = Path(state_file)
        self.events_log = Path(events_log)
        if pit_raw_dir is not None:
            self.pit_raw_dir = Path(pit_raw_dir)
        elif self.state_file == STATE_FILE:
            self.pit_raw_dir = BASE_DIR / "data" / "pit_raw_filings"
        else:
            self.pit_raw_dir = self.state_file.parent / "pit_raw_filings"
        self.registry = ApprovedUniverseRegistry()
        self.approved_symbols = sorted(list(self.registry.approved_symbols))
        self.state: Dict[str, Dict[str, Any]] = self._load_state()
        self._state_lock = threading.RLock()
        self._snapshot_rebuild_lock = threading.Lock()

    def _load_state(self) -> Dict[str, Dict[str, Any]]:
        """Loads persistent watcher state with automated healing of legacy truncated dates and DB restoration."""
        if not self.state_file.exists() or os.path.getsize(self.state_file) < 5:
            if self.state_file == STATE_FILE:
                try:
                    try:
                        from app.database import get_connection
                    except ImportError:
                        from database import get_connection
                    with get_connection() as conn:
                        with conn.cursor() as cur:
                            cur.execute("SELECT data FROM parquet_cache WHERE name = 'filing_watcher_state' ORDER BY date DESC LIMIT 1")
                            row = cur.fetchone()
                            if row and row[0]:
                                raw_bytes = bytes(row[0])
                                os.makedirs(self.state_file.parent, exist_ok=True)
                                with open(self.state_file, "wb") as f:
                                    f.write(raw_bytes)
                                logger.info("✅ [WATCHER] Restored filing_watcher_state from DB parquet_cache")
                except Exception as _e_restore:
                    logger.debug(f"[WATCHER] Could not restore state from DB: {_e_restore}")

        if self.state_file.exists():
            try:
                import re as _re_state
                with open(self.state_file, "r") as f:
                    data = json.load(f)
                dirty = False
                for sym, sdata in data.items():
                    l_date = str(sdata.get("latest_filing_date") or "")
                    if l_date and not _re_state.match(r"^\d{4}-\d{2}-\d{2}$", l_date):
                        norm_l = _normalize_iso_date(l_date)
                        if norm_l:
                            sdata["latest_filing_date"] = norm_l
                            dirty = True
                        else:
                            valid_p = []
                            for fmeta in sdata.get("filings", {}).values():
                                p = _normalize_iso_date(fmeta.get("period_end_date"))
                                if p:
                                    valid_p.append(p)
                            sdata["latest_filing_date"] = max(valid_p) if valid_p else None
                            dirty = True
                    for fid, fmeta in sdata.get("filings", {}).items():
                        p = str(fmeta.get("period_end_date") or "")
                        if p and not _re_state.match(r"^\d{4}-\d{2}-\d{2}$", p):
                            norm_p = _normalize_iso_date(p)
                            if norm_p:
                                fmeta["period_end_date"] = norm_p
                                dirty = True
                if dirty:
                    tmp_state = f"{self.state_file}.tmp.{os.getpid()}_{threading.get_ident()}"
                    with open(tmp_state, "w") as f:
                        json.dump(data, f, indent=2)
                    os.replace(tmp_state, self.state_file)
                return data
            except Exception as e:
                logger.warning(f"Failed to load filing watcher state: {e}. Starting fresh.")
        return {}

    def _save_state(self, force_db: bool = False) -> None:
        """Persists watcher state atomically to disk and backs up to DB (throttled unless force_db=True)."""
        with self._state_lock:
            os.makedirs(self.state_file.parent, exist_ok=True)
            # Create a shallow/item copy of state while under lock to prevent RuntimeError: dictionary changed size during iteration
            state_snapshot = {k: dict(v) if isinstance(v, dict) else v for k, v in self.state.items()}
            # Use unique temp file per thread to prevent collision crashes ([Errno 2] No such file or directory)
            tmp_fd, tmp_state = tempfile.mkstemp(
                dir=str(self.state_file.parent),
                prefix=f"fw_state_{os.getpid()}_{threading.get_ident()}_",
                suffix=".tmp"
            )
            try:
                with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
                    json.dump(state_snapshot, f, indent=2)
                os.replace(tmp_state, self.state_file)
            except Exception:
                if os.path.exists(tmp_state):
                    try:
                        os.remove(tmp_state)
                    except Exception:
                        pass
                raise

        # Atomically backup state to PostgreSQL parquet_cache (throttled to >=30s unless force_db=True)
        now_ts = time.time()
        last_db_ts = getattr(self, "_last_state_db_save_ts", 0.0)
        if not force_db and (now_ts - last_db_ts) < 30.0:
            return
        if self.state_file == STATE_FILE and len(state_snapshot) > 0:
            try:
                try:
                    from app.database import get_connection, _DB_WRITE_LOCK, init_db, IST
                except ImportError:
                    from database import get_connection, _DB_WRITE_LOCK, init_db, IST
                init_db()
                import psycopg2
                today_str = datetime.now(IST).strftime("%Y-%m-%d")
                state_bytes = json.dumps(state_snapshot).encode("utf-8")
                with _DB_WRITE_LOCK:
                    with get_connection() as conn:
                        with conn.cursor() as cur:
                            cur.execute("""
                                INSERT INTO parquet_cache (name, date, data)
                                VALUES (%s, %s, %s)
                                ON CONFLICT (name, date) DO UPDATE SET data = EXCLUDED.data
                            """, ("filing_watcher_state", today_str, psycopg2.Binary(state_bytes)))
                            cur.execute("DELETE FROM parquet_cache WHERE name = 'filing_watcher_state' AND date < %s", (today_str,))
                        conn.commit()
                self._last_state_db_save_ts = time.time()
            except Exception as _db_s_err:
                logger.debug(f"[WATCHER] State DB backup notice: {_db_s_err}")

    def _log_event(self, event: FilingEvent) -> None:
        """Appends event to audit log with guaranteed normalized period_end_date."""
        norm_date = _normalize_iso_date(event.period_end_date)
        if norm_date:
            event.period_end_date = norm_date
        elif event.raw_facts and isinstance(event.raw_facts, dict):
            raw_to = event.raw_facts.get("toDate") or event.raw_facts.get("period_end_date")
            norm_raw = _normalize_iso_date(raw_to)
            if norm_raw:
                event.period_end_date = norm_raw
        os.makedirs(self.events_log.parent, exist_ok=True)
        with open(self.events_log, "a") as f:
            f.write(json.dumps(event.to_dict()) + "\n")

    # -------------------------------------------------------------------------
    # 1. DISCOVER & DETECT
    # -------------------------------------------------------------------------

    def detect_filing_changes(
        self,
        symbol: str,
        incoming_filing: Dict[str, Any],
        raw_payload: bytes,
        run_id: Optional[str] = None,
        defer_state_save: bool = False,
    ) -> FilingEvent:
        """
        Detects whether an incoming filing is NEW, AMENDED, RESTATED, or UNCHANGED
        by comparing against BOTH local PIT raw filings (data/pit_raw_filings/<sym>.json)
        and the watcher state registry (data/financial_filing_watcher_state.json).

        Whenever an incoming filing does not match local data (missing period, null/empty
        local metrics, or numerical discrepancy), it is flagged for local reconciliation,
        merged into local data, and recorded into corporate_filings_log under today's date.
        """
        sym = symbol.strip().upper()
        filing_id = str(incoming_filing.get("filing_id", "UNKNOWN_FILING"))
        raw_period = str(incoming_filing.get("period_end_date") or incoming_filing.get("toDate") or incoming_filing.get("periodEnd") or "")
        period_end = _normalize_iso_date(raw_period)
        st_type = classify_statement_type(incoming_filing.get("statement_type", "QUARTERLY"), period_end_date=period_end)
        basis = str(incoming_filing.get("basis", StatementBasis.CONSOLIDATED)).upper()
        broadcast_time = str(incoming_filing.get("broadcast_timestamp") or incoming_filing.get("filing_date") or datetime.now().isoformat())
        payload_hash = hashlib.sha256(raw_payload).hexdigest()

        if not period_end or period_end < "2015-01-01":
            logger.debug(f"[WATCHER] Rejected filing with invalid period_end '{raw_period}' for {sym}")
            return FilingEvent(
                symbol=sym,
                exchange=str(incoming_filing.get("source_exchange", "NSE")),
                filing_id=filing_id,
                period_end_date="INVALID_DATE",
                statement_type=st_type,
                basis=basis,
                event_type=FilingEventType.NO_CHANGE,
                broadcast_timestamp=broadcast_time,
                retrieved_timestamp=datetime.now().isoformat(),
                source_hash=payload_hash,
                payload_path="",
                affected_metrics=[],
                raw_facts=incoming_filing.get("facts", {}),
            )

        known = self.state.get(sym, {})
        known_filings = known.get("filings", {})


        facts = incoming_filing.get("facts", {})
        if not facts and isinstance(incoming_filing, dict):
            facts = dict(incoming_filing)

        # Also attempt to parse facts from raw_payload if facts dict is sparse
        try:
            payload_json = json.loads(raw_payload.decode("utf-8"))
            if isinstance(payload_json, dict):
                for pk, pv in payload_json.items():
                    if pk not in facts:
                        facts[pk] = pv
        except Exception:
            pass

        inc_rev = facts.get("revenue") or facts.get("revenueFromOperations") or facts.get("totalIncome") or facts.get("revenue_cr")
        inc_pat = facts.get("net_profit") or facts.get("netProfitLossForPeriod") or facts.get("profitBeforeTax") or facts.get("pat") or facts.get("pat_cr")
        inc_ebit = facts.get("operating_profit") or facts.get("ebit") or facts.get("operatingProfit")
        inc_eps = facts.get("eps") or facts.get("basicEps")

        # 1. Compare against local data: self.pit_raw_dir / f"{sym}.json"
        local_raw_path = self.pit_raw_dir / f"{sym}.json"
        local_period_found = False
        local_matched_row = None
        if local_raw_path.exists():
            try:
                with open(local_raw_path, "r", encoding="utf-8") as f:
                    local_data = json.load(f)
                    if isinstance(local_data, list):
                        for row in local_data:
                            r_per = _normalize_iso_date(row.get("period_end_date"))
                            r_typ = str(row.get("statement_type") or "").upper()
                            r_bas = str(row.get("basis") or ("STANDALONE" if "standalone" in str(row.get("source", "")).lower() else "CONSOLIDATED")).upper()
                            if r_per and r_per == period_end and r_typ == st_type and r_bas == basis:
                                local_period_found = True
                                local_matched_row = row
                                break
            except Exception as e:
                logger.debug(f"[filling scanner] Local file read note for {sym}: {e}")

        event_type = FilingEventType.NO_CHANGE
        unmatching_reason = None

        if local_raw_path.exists():
            if not local_period_found:
                # Case A: Period completely missing from local data -> UNMATCHING!
                event_type = FilingEventType.UNSEEN_PERIOD
                unmatching_reason = f"Period {period_end} ({st_type}) missing from local PIT raw filings"
            elif local_matched_row:
                # Case B: Local record exists, but check if local facts are missing or unmatching
                loc_rev = local_matched_row.get("revenue") or local_matched_row.get("mapped_revenue")
                loc_pat = local_matched_row.get("net_profit") or local_matched_row.get("pat")
                loc_eps = local_matched_row.get("eps")
                loc_debt = local_matched_row.get("total_debt") or local_matched_row.get("debt")
                loc_equity = local_matched_row.get("total_equity") or local_matched_row.get("equity")
                loc_ebit = local_matched_row.get("operating_profit") or local_matched_row.get("ebit")
                loc_shares = local_matched_row.get("shares_outstanding")
                loc_ocf = local_matched_row.get("operating_cash_flow") or local_matched_row.get("ocf")

                inc_debt = facts.get("total_debt") or facts.get("debt")
                inc_equity = facts.get("total_equity") or facts.get("equity")
                inc_ebit = facts.get("operating_profit") or facts.get("ebit") or facts.get("operatingProfit")
                inc_shares = facts.get("shares_outstanding")
                inc_ocf = facts.get("operating_cash_flow") or facts.get("ocf")

                # Check if local has nulls while exchange has actual figures (Partial Missing Fact Recovery)
                has_reconcilable_fact = (
                    (loc_rev is None and inc_rev is not None)
                    or (loc_pat is None and inc_pat is not None)
                    or (loc_debt is None and inc_debt is not None)
                    or (loc_equity is None and inc_equity is not None)
                    or (loc_ebit is None and inc_ebit is not None)
                    or (loc_shares is None and inc_shares is not None)
                    or (loc_ocf is None and inc_ocf is not None)
                )

                if has_reconcilable_fact:
                    event_type = FilingEventType.CHANGED_PAYLOAD
                    unmatching_reason = "Local record has missing/null financial statement facts; reconciled from exchange facts"
                # Check for numerical discrepancy (> 0.1 Cr)
                elif inc_rev is not None and loc_rev is not None:
                    try:
                        if abs(float(inc_rev) - float(loc_rev)) > 0.1:
                            event_type = FilingEventType.AMENDED_FILING
                            unmatching_reason = f"Revenue discrepancy: local={loc_rev} vs exchange={inc_rev}"
                    except Exception:
                        pass
                if event_type == FilingEventType.NO_CHANGE and inc_pat is not None and loc_pat is not None:
                    try:
                        if abs(float(inc_pat) - float(loc_pat)) > 0.1:
                            event_type = FilingEventType.AMENDED_FILING
                            unmatching_reason = f"PAT discrepancy: local={loc_pat} vs exchange={inc_pat}"
                    except Exception:
                        pass

        # Case C: Check watcher state and payload hash
        if event_type == FilingEventType.NO_CHANGE:
            if filing_id in known_filings:
                prev = known_filings[filing_id]
                prev_hash = prev.get("source_hash")
                if prev_hash != payload_hash:
                    if incoming_filing.get("amended", False):
                        event_type = FilingEventType.AMENDED_FILING
                    elif incoming_filing.get("restated", False):
                        event_type = FilingEventType.RESTATED_FILING
                    else:
                        event_type = FilingEventType.CHANGED_PAYLOAD
                    unmatching_reason = "Payload hash changed from previous version"
            elif not local_period_found:
                known_periods = {v.get("period_end_date") for v in known_filings.values()}
                if period_end not in known_periods:
                    event_type = FilingEventType.UNSEEN_PERIOD
                    unmatching_reason = "Period unseen in watcher state registry"
                else:
                    event_type = FilingEventType.NEW_FILING
                    unmatching_reason = "New filing identifier discovered on exchange"

        # Determine affected metrics based on dependency graph
        affected_metrics = self.resolve_dependent_metrics(st_type, incoming_filing)

        # Store raw payload immutably
        sym_raw_dir = EXCHANGE_DIR / sym / "raw"
        os.makedirs(sym_raw_dir, exist_ok=True)
        version_str = f"v{incoming_filing.get('revision_number', 1)}"
        payload_file = sym_raw_dir / f"{filing_id}_{version_str}.payload"
        sha_file = sym_raw_dir / f"{filing_id}_{version_str}.sha256"

        if not payload_file.exists() or event_type != FilingEventType.NO_CHANGE:
            with open(payload_file, "wb") as f:
                f.write(raw_payload)
            with open(sha_file, "w") as f:
                f.write(payload_hash)

        event = FilingEvent(
            symbol=sym,
            exchange=str(incoming_filing.get("source_exchange", "NSE")),
            filing_id=filing_id,
            period_end_date=period_end,
            statement_type=st_type,
            basis=basis,
            event_type=event_type,
            broadcast_timestamp=broadcast_time,
            retrieved_timestamp=datetime.now().isoformat(),
            source_hash=payload_hash,
            payload_path=str(payload_file.relative_to(BASE_DIR)),
            affected_metrics=affected_metrics,
            raw_facts=incoming_filing.get("facts", {}),
        )

        if event_type != FilingEventType.NO_CHANGE:
            with self._state_lock:
                # Update state
                if sym not in self.state:
                    self.state[sym] = {"filings": {}, "latest_filing_date": None, "snapshot_status": SnapshotFreshnessStatus.FRESH.value}
                norm_p_end = _normalize_iso_date(period_end) or period_end
                self.state[sym]["filings"][filing_id] = {
                    "period_end_date": norm_p_end,
                    "statement_type": st_type,
                    "broadcast_timestamp": broadcast_time,
                    "source_hash": payload_hash,
                    "last_updated": datetime.now().isoformat(),
                }
                prev_latest = self.state[sym].get("latest_filing_date")
                if _normalize_iso_date(norm_p_end):
                    if not prev_latest or not _normalize_iso_date(prev_latest) or norm_p_end > prev_latest:
                        self.state[sym]["latest_filing_date"] = norm_p_end
                self.state[sym]["snapshot_status"] = SnapshotFreshnessStatus.UPDATE_PENDING.value
                if not defer_state_save:
                    self._save_state()
                self._log_event(event)

            # Only persist discovery report for the latest filing discovered for this stock
            if prev_latest and _normalize_iso_date(prev_latest) and norm_p_end < prev_latest:
                logger.debug(f"[filling scanner] Skipping finding report log for older quarter {sym} {norm_p_end} (latest is {prev_latest})")
                return event

            # Persist finding to corporate_filings_log database table & local cache
            # Only persist to database when running in production (self.state_file == STATE_FILE)
            if self.state_file == STATE_FILE:
                try:
                    try:
                        from app.database import upsert_corporate_filing_finding
                    except ImportError:
                        from database import upsert_corporate_filing_finding

                    from zoneinfo import ZoneInfo
                    today_ist = datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d")

                    rev_f = float(inc_rev) if inc_rev is not None else None
                    pat_f = float(inc_pat) if inc_pat is not None else None
                    ebit_f = float(inc_ebit) if inc_ebit is not None else None
                    eps_f = float(inc_eps) if inc_eps is not None else None

                    headline_parts = []
                    if rev_f is not None: headline_parts.append(f"Rev ₹{rev_f:,.1f} Cr")
                    if pat_f is not None: headline_parts.append(f"PAT ₹{pat_f:,.1f} Cr")
                    stats_str = ", ".join(headline_parts)
                    headline = f"{sym} {period_end} ({st_type}): {stats_str}" if stats_str else f"{sym} {period_end} ({st_type}) Filing Reconciled"
                    if unmatching_reason:
                        headline += f" [{event_type.value}]"

                    # [RULE 67 CHANGE-RATIONALE: Resolve true filing/broadcast date instead of hardcoding today_ist.
                    # Prevents historical backfills/amendments for past periods (e.g. FY2021) from being falsely
                    # reported in corporate_filings_log as if declared today. Audit discovery timestamp is preserved in discovered_at.]
                    true_filing_date = None
                    if broadcast_time and str(broadcast_time).strip():
                        b_str = str(broadcast_time).strip()
                        b_norm = _normalize_iso_date(b_str)
                        if b_norm:
                            true_filing_date = b_norm
                    if not true_filing_date and facts.get("availability_date"):
                        true_filing_date = _normalize_iso_date(facts.get("availability_date"))
                    if not true_filing_date and facts.get("filingDate"):
                        true_filing_date = _normalize_iso_date(facts.get("filingDate"))
                    if not true_filing_date and facts.get("filing_date"):
                        true_filing_date = _normalize_iso_date(facts.get("filing_date"))
                    if not true_filing_date:
                        true_filing_date = period_end or today_ist

                    # Mark FORENSIC_PENDING for new/unseen filings so Earnings Forensic Worker can analyze it
                    initial_status = "FORENSIC_PENDING" if event_type.value in ("NEW_FILING", "UNSEEN_PERIOD", "AMENDED_FILING") else "SNAPSHOT_UPDATED"
                    finding_payload = {
                        "filing_date": true_filing_date,
                        "discovered_at": datetime.now(ZoneInfo("Asia/Kolkata")).isoformat(),
                        "symbol": sym,
                        "company_name": sym,
                        "filing_id": filing_id,
                        "exchange": event.exchange,
                        "period_end": period_end,
                        "statement_type": st_type,
                        "basis": basis,
                        "event_type": event_type.value,
                        "revenue_cr": rev_f,
                        "operating_profit_cr": ebit_f,
                        "pat_cr": pat_f,
                        "eps": eps_f,
                        "roce_pct": float(facts.get("roce")) if facts.get("roce") is not None else None,
                        "roe_pct": float(facts.get("roe")) if facts.get("roe") is not None else None,
                        "debt_to_equity": float(facts.get("total_debt") or facts.get("debt_to_equity")) if (facts.get("total_debt") or facts.get("debt_to_equity")) is not None else None,
                        "operating_margin_pct": float(facts.get("operating_margin")) if facts.get("operating_margin") is not None else None,
                        "net_margin_pct": float(facts.get("net_margin")) if facts.get("net_margin") is not None else None,
                        "shares_outstanding": float(facts.get("shares_outstanding")) if facts.get("shares_outstanding") is not None else None,
                        "filing_broadcast_date": broadcast_time,
                        "status": initial_status,
                        "headline": headline,
                        "run_id": run_id,
                        "raw_facts": facts,
                        "affected_metrics": affected_metrics,
                    }
                    try:
                        upsert_corporate_filing_finding(finding_payload, defer_restore=defer_state_save)
                    except TypeError:
                        upsert_corporate_filing_finding(finding_payload)
                except Exception as _log_err:
                    logger.debug(f"[filling scanner] Failed to log corporate filing event: {_log_err}")

            logger.info(
                f"📢 [filling scanner] [FILING_EVENT: {event_type.value}] {sym}: filing_id={filing_id} "
                f"period={period_end} ({st_type}) | {unmatching_reason or ''} | affected={len(affected_metrics)} metrics"
            )

        return event

    # -------------------------------------------------------------------------
    # 2. DEPENDENCY-BASED METRIC INVALIDATION ENGINE
    # -------------------------------------------------------------------------

    @staticmethod
    def resolve_dependent_metrics(
        statement_type: str,
        filing_data: Dict[str, Any],
    ) -> List[str]:
        """
        Determines exactly which downstream metrics must be recalculated.
        Implements the dependency graph specified in the architecture.
        """
        st_upper = statement_type.upper()
        facts = filing_data.get("facts", {})
        deps: Set[str] = set()

        if st_upper == "QUARTERLY":
            # Quarterly P&L affects YoY growth & earnings acceleration
            deps.update([
                "rev_yoy_latest", "rev_yoy_prev",
                "op_profit_yoy_latest", "op_profit_yoy_prev",
                "eps_yoy_latest", "eps_yoy_prev",
                "prior_eps", "growth_score",
                "ttm_revenue", "ttm_operating_profit", "ttm_pat",
                "quarterly_margins",
            ])
            # If quarterly balance sheet items provided:
            if "total_debt" in facts or "cash_and_equivalents" in facts:
                deps.update(["current_ev", "current_ev_ebitda", "debt_to_equity"])
            if "shares_outstanding" in facts:
                deps.update(["shares_outstanding", "market_cap", "current_ev", "current_pe"])

        elif st_upper == "ANNUAL":
            # Annual balance sheet and cash flow statement affects long-term quality
            deps.update([
                "5y_sales_cagr", "5y_pat_cagr",
                "roce_5y_avg", "cfo_pat_5y_ratio",
                "operating_cash_flow",
                "debt_to_equity",
                "total_debt", "total_equity", "cash_and_equivalents",
                "current_ev", "current_ev_ebitda", "ev_ebitda_3y_median",
                "current_pe", "pe_3y_median",
                "shares_outstanding", "market_cap",
                "pit_freshness_status",
            ])

        return sorted(list(deps))

    # -------------------------------------------------------------------------
    # 3. REBUILD CANONICAL SNAPSHOT
    # -------------------------------------------------------------------------

    def invalidate_and_rebuild_snapshot(
        self,
        symbol: Optional[str] = None,
        as_of_date: Optional[date] = None,
        run_ctx: Any = None,
    ) -> bool:
        """
        Recalculates dependent metrics and updates the canonical PIT dataset.
        Sets snapshot status to FRESH when successfully built.
        Supports delta updates for individual or pending symbols.
        """
        as_of = as_of_date or date.today()
        target_list = None
        if isinstance(symbol, (list, set, tuple)):
            target_list = []
            for s in symbol:
                for sub_s in str(s).split(","):
                    if sub_s.strip():
                        target_list.append(sub_s.strip().upper())
            target_list = sorted(list(dict.fromkeys(target_list)))
        elif symbol:
            target_list = [s.strip().upper() for s in str(symbol).split(",") if s.strip()]

        sym_target = ",".join(target_list) if target_list else (str(symbol) if symbol else "ALL_PENDING")
        logger.info(f"🔄 [filling scanner] [SNAPSHOT_REBUILD] Target: {sym_target} as of {as_of.isoformat()}...")

        try:
            from scripts.rebuild_pit_from_exchange import rebuild_canonical_pit_dataset
            from app.financial_data_integrity import clear_shared_snapshot_cache

            if target_list is None and SNAPSHOT_PATH.exists():
                pending_symbols = [
                    s for s, v in self.state.items()
                    if v.get("snapshot_status") == SnapshotFreshnessStatus.UPDATE_PENDING.value
                ]
                if 0 < len(pending_symbols) < len(self.approved_symbols):
                    target_list = pending_symbols

            df = rebuild_canonical_pit_dataset(
                as_of_date=as_of,
                target_symbols=target_list,
                run_ctx=run_ctx,
            )
            clear_shared_snapshot_cache()
            try:
                from app.database import clear_unified_stock_data_health_cache
                clear_unified_stock_data_health_cache()
            except Exception:
                try:
                    from database import clear_unified_stock_data_health_cache
                    clear_unified_stock_data_health_cache()
                except Exception:
                    pass
            try:
                from app.dashboard_server import _invalidate_all_stock_data_health_caches
                _invalidate_all_stock_data_health_caches()
            except Exception:
                try:
                    from dashboard_server import _invalidate_all_stock_data_health_caches
                    _invalidate_all_stock_data_health_caches()
                except Exception:
                    pass

            # Invariant: BUILD COMPLETE != DATA COMPLETE != SCANNER READY
            # Verify completeness before declaring FRESH.
            ev_count = int(df["current_ev_ebitda"].notna().sum()) if ("current_ev_ebitda" in df.columns) else 0
            if ev_count == 0 and len(df) > 0:
                logger.error(
                    f"❌ [filling scanner] [SNAPSHOT_REBUILD: DATA_INCOMPLETE] Rebuilt {len(df)} rows, "
                    f"but Current EV/EBITDA is 0/{len(df)}. Refusing to mark snapshot FRESH!"
                )
                sym_list = list(target_list) if target_list else []
                for sym_u in sym_list:
                    if sym_u in self.state:
                        self.state[sym_u]["snapshot_status"] = SnapshotFreshnessStatus.INVALID.value
                if not sym_list:
                    for s in self.state.values():
                        if s.get("snapshot_status") == SnapshotFreshnessStatus.UPDATE_PENDING.value:
                            s["snapshot_status"] = SnapshotFreshnessStatus.INVALID.value
                self._save_state()
                return False

            # Mark state as FRESH only when data completeness invariants pass
            sym_list = list(target_list) if target_list else []
            for sym_u in sym_list:
                if sym_u in self.state:
                    self.state[sym_u]["snapshot_status"] = SnapshotFreshnessStatus.FRESH.value
            if not sym_list:
                for s in self.state.values():
                    if s.get("snapshot_status") == SnapshotFreshnessStatus.UPDATE_PENDING.value:
                        s["snapshot_status"] = SnapshotFreshnessStatus.FRESH.value
            self._save_state()

            logger.info(f"✅ [filling scanner] [SNAPSHOT_REBUILD: SUCCESS] Rebuilt {len(df)} rows. Current EV/EBITDA Complete: {ev_count}/{len(df)}. Status set to FRESH.")

            # [RULE 67: RESTART RESILIENCE]
            # Upload newly rebuilt canonical snapshot and raw filings bundle to DB parquet_cache
            # so container restarts adopt the latest verified copy without data loss.
            try:
                try:
                    from app.database import upload_parquet_to_db, upload_pit_raw_bundle_to_db
                except ImportError:
                    from database import upload_parquet_to_db, upload_pit_raw_bundle_to_db
                if SNAPSHOT_PATH.exists():
                    upload_parquet_to_db("canonical_pit_rebuilt", str(SNAPSHOT_PATH))
                # Upload full 892-file raw bundle only for broad/batch rebuilds; small per-symbol deltas sync via sync_raw_filings_cache_for_symbol
                if not target_list or len(target_list) >= 15:
                    upload_pit_raw_bundle_to_db()
                    logger.info("💾 [filling scanner] Uploaded latest canonical snapshot & raw filings bundle to Postgres DB.")
                else:
                    logger.info(f"💾 [filling scanner] Uploaded incremental canonical snapshot ({len(target_list)} symbols) to Postgres DB.")
            except Exception as _db_up_err:
                logger.warning(f"[filling scanner] DB snapshot upload notice: {_db_up_err}")

            # If rebuilding for specific symbol(s), check and restore if previously stale
            if sym_list:
                try:
                    try:
                        from app.database import (
                            check_and_restore_stale_stock,
                            clear_unified_stock_data_health_cache,
                            reconcile_and_purge_restored_cooloffs,
                        )
                    except ImportError:
                        from database import (
                            check_and_restore_stale_stock,
                            clear_unified_stock_data_health_cache,
                            reconcile_and_purge_restored_cooloffs,
                        )
                    for sym_u in sym_list:
                        try:
                            check_and_restore_stale_stock(
                                symbol=sym_u,
                                source="SNAPSHOT_REBUILD",
                                notify_admin=True,
                                force=True,
                            )
                        except Exception:
                            pass
                    try:
                        reconcile_and_purge_restored_cooloffs()
                        clear_unified_stock_data_health_cache()
                    except Exception:
                        pass
                except Exception:
                    pass

            return True
        except Exception as e:
            logger.error(f"❌ [filling scanner] [SNAPSHOT_REBUILD: FAILED] {e}")
            sym_list = list(target_list) if target_list else []
            for sym_u in sym_list:
                if sym_u in self.state:
                    self.state[sym_u]["snapshot_status"] = SnapshotFreshnessStatus.INVALID.value
            self._save_state()
            return False

    # -------------------------------------------------------------------------
    # 4. SCANNER STATUS QUERY
    # -------------------------------------------------------------------------

    def get_symbol_freshness_status(self, symbol: str) -> SnapshotFreshnessStatus:
        """
        Called by the 17:00 Scanner to verify if a stock's snapshot is valid.
        Returns: FRESH, UPDATE_PENDING, STALE, or INVALID.
        """
        if os.path.exists(self.state_file):
            disk_state = self._load_state()
            self.state = {**disk_state, **self.state}
        sym = symbol.strip().upper()
        entry = self.state.get(sym)
        if not entry:
            return SnapshotFreshnessStatus.FRESH  # Default to baseline if un-updated

        status_str = entry.get("snapshot_status", SnapshotFreshnessStatus.FRESH.value)
        if status_str == SnapshotFreshnessStatus.INVALID.value:
            # Self-healing reconciliation: check if canonical snapshot is actually certified and fresh
            try:
                if SNAPSHOT_PATH.exists():
                    import pandas as _pd_heal
                    _df_heal = _pd_heal.read_parquet(
                        SNAPSHOT_PATH,
                        columns=["symbol", "provenance_status", "pit_freshness_status", "filing_gap_detected"]
                    )
                    _row = _df_heal[_df_heal["symbol"] == sym]
                    if not _row.empty:
                        _r = _row.iloc[0]
                        if (
                            _r.get("provenance_status") == "CERTIFIED"
                            and _r.get("pit_freshness_status") in ("VALID", "FRESH")
                            and not bool(_r.get("filing_gap_detected", False))
                        ):
                            logger.info(f"🛡️ [WATCHER] Auto-healed snapshot status from INVALID to FRESH for {sym} (canonical dataset is CERTIFIED & FRESH).")
                            entry["snapshot_status"] = SnapshotFreshnessStatus.FRESH.value
                            self._save_state()
                            return SnapshotFreshnessStatus.FRESH
            except Exception as _heal_err:
                logger.debug(f"[WATCHER] Freshness healing probe notice for {sym}: {_heal_err}")

        return SnapshotFreshnessStatus(status_str)

    # -------------------------------------------------------------------------
    # 4b. LIVE EXCHANGE FILINGS POLLING & DISCOVERY
    # -------------------------------------------------------------------------

    def poll_exchange_filings(
        self,
        target_symbols: Optional[List[str]] = None,
        as_of_date: Optional[date] = None,
        max_symbols: Optional[int] = None,
        max_workers: Optional[int] = None,
        run_ctx: Optional[Any] = None,
        force_backfill: bool = False,
        rebuild_on_batch: bool = True,
        on_batch_synced: Optional[Any] = None,
    ) -> List[Dict[str, Any]]:
        """
        Actively polls exchange sources (NSE XBRL API, BSE Corporate API, and FundamentalSourceRouter)
        for newly published filings/earnings disclosures using a concurrent worker pool.
        For every discovered filing:
          1. Detects filing changes (NEW_FILING, UNSEEN_PERIOD, AMENDED_FILING, NO_CHANGE).
          2. Immutably hashes and archives raw exchange payloads to data/exchange_financials/<SYM>/raw/.
          3. Upserts raw facts into data/pit_raw_filings/<SYM>.json.
          4. Logs discovery into corporate_filings_log database table & JSONL.
          5. Marks snapshot_status = UPDATE_PENDING for symbol if new/amended data ingested.
        """
        from concurrent.futures import ThreadPoolExecutor

        as_of = as_of_date or date.today()
        as_of_str = as_of.isoformat()
        symbols = target_symbols or self.approved_symbols
        if max_symbols:
            symbols = symbols[:max_symbols]

        targeted_symbols_set = {str(s).strip().upper() for s in target_symbols} if (target_symbols and len(target_symbols) < len(self.approved_symbols)) else set()

        if max_workers is None:
            max_workers = int(os.getenv("FILING_WATCHER_WORKERS", "8"))
        max_workers = max(1, min(max_workers, 12))

        logger.info(f"🌐 [filling scanner] Actively polling exchange filings (NSE/BSE) for {len(symbols)} symbols as of {as_of_str} (concurrency={max_workers}, targeted={bool(targeted_symbols_set)})...")

        # [RULE 67 CHANGE-RATIONALE: Guarantee every execution creates an entry in scanner_execution_history]
        # If poll_exchange_filings is invoked standalone (e.g. from dashboard or test script) without run_ctx,
        # auto-create a dedicated execution run context so execution history is 100% captured and never orphaned.
        own_run_ctx = False
        if run_ctx is None:
            try:
                try:
                    from app.database import start_scanner_execution_run
                except ImportError:
                    from database import start_scanner_execution_run
                run_ctx = start_scanner_execution_run(
                    scanner_name="FILING_WATCHER",
                    trigger_type="STANDALONE_POLL",
                    scheduler_name="WATCHER",
                    total_stocks=len(symbols),
                    allow_concurrent=True
                )
                own_run_ctx = True
            except Exception as _e_ctx:
                logger.debug(f"[filling scanner] Standalone execution context init note: {_e_ctx}")

        # Ensure pit_raw_bundle from Postgres DB is restored/merged before checking local files
        # (prevents fresh containers or dashboard_server triggers from seeing latest_local=NONE
        # and re-downloading all historical filings from 2020-01-01).
        if self.pit_raw_dir == BASE_DIR / "data" / "pit_raw_filings":
            try:
                try:
                    from app.database import restore_pit_raw_bundle_from_db
                except ImportError:
                    from database import restore_pit_raw_bundle_from_db
                restore_pit_raw_bundle_from_db()
            except Exception as _rb_err:
                logger.debug(f"[filling scanner] DB pit_raw_bundle pre-poll restore note: {_rb_err}")

        # Pre-load snapshot cache ONCE in memory to avoid repeated parquet disk reads
        snap_lookup: Dict[str, Any] = {}
        try:
            if SNAPSHOT_PATH.exists():
                import pandas as _pd_p
                _target_cols = [
                    "symbol", "is_bfsi", "latest_annual_period", "latest_quarterly_period",
                    "pit_freshness_status", "filing_gap_detected", "provenance_status",
                    "sales_cagr_5y", "pat_cagr_5y", "roce_5y_avg", "debt_to_equity",
                    "current_ev_ebitda", "total_debt", "annual_filing_count", "is_structural_ineligible"
                ]
                try:
                    _sdf_head = _pd_p.read_parquet(SNAPSHOT_PATH, nrows=1)
                    _avail_cols = [c for c in _target_cols if c in _sdf_head.columns]
                    _sdf = _pd_p.read_parquet(SNAPSHOT_PATH, columns=_avail_cols)
                except Exception:
                    _sdf = _pd_p.read_parquet(SNAPSHOT_PATH)
                for _, _r in _sdf.iterrows():
                    snap_lookup[str(_r["symbol"]).strip().upper()] = _r.to_dict()
        except Exception as _snap_err:
            logger.debug(f"[filling scanner] Could not pre-load snapshot lookup: {_snap_err}")

        # ── FAST MARKET-WIDE FILINGS PRE-SWEEP (1-2s for whole market) ──
        # Skip the 45-day full-market sweep on targeted runs so admin/user targeted polls
        # start scanning the requested symbols immediately instead of blocking on market-wide HTTP timeouts.
        is_targeted_poll = bool(targeted_symbols_set)
        market_sweep_filings: Dict[str, List[Dict[str, Any]]] = {}
        market_sweep_ok = False
        if not is_targeted_poll:
            try:
                _t_sweep_start = time.time()
                try:
                    from app.data_providers.nse_xbrl_provider import NseXbrlProvider
                except ImportError:
                    from data_providers.nse_xbrl_provider import NseXbrlProvider
                _sweep_prov = NseXbrlProvider()
                sweep_lookback = int(os.getenv("FILING_WATCHER_SWEEP_LOOKBACK_DAYS", "45"))
                market_sweep_filings = _sweep_prov.discover_market_filings_sweep(as_of_date=as_of, lookback_days=sweep_lookback)
                _sweep_elapsed = max(0.1, time.time() - _t_sweep_start)
                if market_sweep_filings:
                    market_sweep_ok = True
                    total_market_disclosures = sum(len(v) for v in market_sweep_filings.values())
                    logger.info(
                        f"⚡ [filling scanner] Market-wide announcement sweep complete in {_sweep_elapsed:.1f}s: "
                        f"Found {total_market_disclosures} disclosures across {len(market_sweep_filings)} market symbols."
                    )
                    try:
                        try:
                            from app.financial_data_integrity import record_exchange_watermark
                        except ImportError:
                            from financial_data_integrity import record_exchange_watermark
                        _now_iso = datetime.now().isoformat()
                        max_sweep_bcast = None
                        for s_items in market_sweep_filings.values():
                            for it in s_items:
                                b_ts = it.get("broadCastDate") or it.get("filingDate") or it.get("broadcast_timestamp")
                                if b_ts:
                                    b_str = str(b_ts)
                                    if not max_sweep_bcast or b_str > max_sweep_bcast:
                                        max_sweep_bcast = b_str
                        record_exchange_watermark(source_name="NSE", last_successful_check_at=_now_iso, latest_filing_timestamp=max_sweep_bcast)
                        record_exchange_watermark(source_name="BSE", last_successful_check_at=_now_iso)
                        logger.info(f"🛡️ [WATERMARK] Recorded fresh exchange watermarks (NSE latest={max_sweep_bcast}, checked={_now_iso}).")
                    except Exception as _wm_err:
                        logger.debug(f"[filling scanner] Watermark update note: {_wm_err}")
            except Exception as _sweep_err:
                logger.warning(f"⚠️ [filling scanner] Market sweep notice: {_sweep_err}")
        else:
            logger.info(f"🎯 [filling scanner] Targeted poll ({len(targeted_symbols_set)} symbols: {list(targeted_symbols_set)[:5]}). Skipping 45-day entire market sweep.")

        _tls = threading.local()

        # [FIX-4] Pre-warmed shared NSE provider from market sweep — reuse across worker threads.
        # Without this, every NseXbrlProvider() construction hits NSE homepage for Akamai cookies
        # (30 workers × homepage handshake = 30 simultaneous NSE homepage requests at startup).
        # _sweep_prov already has an authenticated session from discover_market_filings_sweep above.
        _shared_nse_provider = _sweep_prov if market_sweep_ok and '_sweep_prov' in locals() else None

        def _get_thread_providers():
            if not hasattr(_tls, "nse_provider"):
                try:
                    # [FIX-4] Reuse pre-warmed _sweep_prov for the first thread to grab it.
                    # For subsequent threads, create a lightweight NseXbrlProvider but skip _init_session
                    # by copying the authenticated session from the shared provider.
                    if _shared_nse_provider is not None and not hasattr(_get_thread_providers, "_primary_assigned"):
                        _get_thread_providers._primary_assigned = True
                        _tls.nse_provider = _shared_nse_provider
                    else:
                        try:
                            from app.data_providers.nse_xbrl_provider import NseXbrlProvider
                        except ImportError:
                            from data_providers.nse_xbrl_provider import NseXbrlProvider
                        _tls.nse_provider = NseXbrlProvider()
                        # [FIX-4] Thread-safe isolated session: copy cookies & headers from pre-warmed session to avoid urllib3 socket deadlocks
                        if _shared_nse_provider is not None and hasattr(_shared_nse_provider, "session"):
                            import requests as _req
                            th_session = _req.Session()
                            th_session.cookies.update(_shared_nse_provider.session.cookies)
                            th_session.headers.update(_shared_nse_provider.session.headers)
                            _tls.nse_provider.session = th_session
                            _tls.nse_provider._initialized = True
                    # [RULE 67 CHANGE-RATIONALE: THREAD_SWEEP_CACHE_SHARING_v1.0]
                    # Share market sweep announcements with worker threads to prevent worker threads
                    # from executing redundant per-symbol network discovery calls.
                    if market_sweep_ok and market_sweep_filings is not None:
                        _tls.nse_provider._sweep_announcements_cache = dict(market_sweep_filings)
                except Exception as e:
                    logger.warning(f"[filling scanner] Could not initialize NseXbrlProvider in worker thread: {e}")
                    _tls.nse_provider = None

            if not hasattr(_tls, "bse_provider"):
                try:
                    try:
                        from app.data_providers.bse_corporate_provider import BseCorporateProvider
                    except ImportError:
                        from data_providers.bse_corporate_provider import BseCorporateProvider
                    _tls.bse_provider = BseCorporateProvider()
                except Exception as e:
                    logger.warning(f"[filling scanner] Could not initialize BseCorporateProvider in worker thread: {e}")
                    _tls.bse_provider = None

            # [FIX-D] Reuse ExchangePdfParser per thread — avoids re-instantiating on every symbol
            if not hasattr(_tls, "pdf_parser"):
                try:
                    try:
                        from app.data_providers.exchange_pdf_parser import ExchangePdfParser
                    except ImportError:
                        from data_providers.exchange_pdf_parser import ExchangePdfParser
                    _tls.pdf_parser = ExchangePdfParser()
                except Exception:
                    _tls.pdf_parser = None

            return _tls.nse_provider, _tls.bse_provider

        completed_count = [0]
        skipped_complete_count = [0]
        bootstrap_ingested_count = [0]
        error_count = [0]
        start_poll_time = time.time()
        counter_lock = threading.Lock()
        events_lock = threading.Lock()
        batch_sync_lock = threading.Lock()
        discovered_events: List[Dict[str, Any]] = []
        pending_rebuild_syms: Set[str] = set()
        actually_fetched_syms: Set[str] = set()
        synced_symbols: Set[str] = set()
        last_synced_count = [0]
        synced_batch_num = [0]
        last_synced_time = [time.time()]
        TIME_SYNC_INTERVAL = float(os.getenv("FILING_WATCHER_TIME_SYNC_INTERVAL", "300.0"))  # 5 minutes periodic heartbeat sync
        BATCH_SYNC_SIZE = int(os.getenv("FILING_WATCHER_BATCH_SYNC_SIZE", "5"))  # Progress sync after every 5 completed stocks
        # Rebuild local canonical parquet, sync DB, and invalidate UI health cache after every 5 fetched stocks (and any remainder <5 at final completion)
        _default_fetch_thresh = 5
        FETCHED_SYNC_THRESHOLD = int(os.getenv("FILING_WATCHER_FETCHED_THRESHOLD", str(_default_fetch_thresh)))

        # [FIX-6] Cache latest_concluded_quarter ONCE per run (called 861 times otherwise with same arg)
        _run_latest_concluded_qtr: str = get_latest_concluded_quarter(as_of)

        def _heal_and_sync_batch(batch_syms: List[str], reason_label: str) -> None:
            """End-to-end heal (1D prices + FundamentalPreRecoveryEngine), local+DB sync, snapshot rebuild, and UI health refresh for a <=5-stock batch."""
            if not batch_syms:
                return
            try:
                try:
                    from app.database import (
                        download_history_bundle_from_db,
                        upload_history_bundle_to_db,
                        check_and_restore_stale_stock,
                        clear_unified_stock_data_health_cache,
                        get_unified_stock_data_health_audit,
                        upload_pit_raw_bundle_to_db,
                    )
                    from app.data_providers.unified_fetcher import UnifiedFetcher
                    from app.fundamental_pre_recovery import FundamentalPreRecoveryEngine
                except ImportError:
                    from database import (
                        download_history_bundle_from_db,
                        upload_history_bundle_to_db,
                        check_and_restore_stale_stock,
                        clear_unified_stock_data_health_cache,
                        get_unified_stock_data_health_audit,
                        upload_pit_raw_bundle_to_db,
                    )
                    from data_providers.unified_fetcher import UnifiedFetcher
                    from fundamental_pre_recovery import FundamentalPreRecoveryEngine
            except Exception as _imp_err:
                logger.debug(f"[filling scanner] Batch heal import note ({reason_label}): {_imp_err}")
                download_history_bundle_from_db = upload_history_bundle_to_db = None
                check_and_restore_stale_stock = clear_unified_stock_data_health_cache = get_unified_stock_data_health_audit = None
                upload_pit_raw_bundle_to_db = None
                UnifiedFetcher = FundamentalPreRecoveryEngine = None

            # 1. Sync 1D price history for this batch so valuation (EV/EBITDA) can be computed
            if UnifiedFetcher is not None:
                try:
                    if download_history_bundle_from_db:
                        try:
                            download_history_bundle_from_db("1d")
                        except Exception:
                            pass
                    _missing_1d = [
                        s for s in batch_syms
                        if not (BASE_DIR / "data" / "history" / "1d" / f"{s}.parquet").exists()
                    ]
                    _lb_days = 1825 if _missing_1d else 365
                    UnifiedFetcher().fetch_history_batch(batch_syms, interval="1d", lookback_days=_lb_days)
                    if upload_history_bundle_to_db:
                        try:
                            upload_history_bundle_to_db("1d")
                        except Exception:
                            pass
                except Exception as _p_err:
                    logger.warning(f"[filling scanner] Batch 1D price sync note ({reason_label}): {_p_err}")

            # 2. Run FundamentalPreRecoveryEngine (ROCE, D/E, valuation) for this batch
            if FundamentalPreRecoveryEngine is not None:
                try:
                    FundamentalPreRecoveryEngine(scanner_name="FILING_WATCHER").execute_pre_scan_sweep(
                        target_symbols=batch_syms
                    )
                except Exception as _rec_err:
                    logger.warning(f"[filling scanner] Batch pre-recovery note ({reason_label}): {_rec_err}")

            # 3. Persist state + rebuild canonical snapshot delta (local parquet + Postgres DB)
            self._save_state()
            with events_lock:
                synced_symbols.update(batch_syms)

            if rebuild_on_batch:
                try:
                    self.invalidate_and_rebuild_snapshot(symbol=batch_syms, as_of_date=as_of_date, run_ctx=run_ctx)
                    logger.info(
                        f"💾 [filling scanner] [{reason_label}] Persisted {len(batch_syms)} stocks to Postgres DB & local snapshot: "
                        f"Stocks: {batch_syms[:8]}..."
                    )
                except Exception as _snap_rebuild_err:
                    logger.warning(f"[filling scanner] Batch snapshot rebuild note ({reason_label}): {_snap_rebuild_err}")
                    if upload_pit_raw_bundle_to_db:
                        try:
                            upload_pit_raw_bundle_to_db()
                        except Exception:
                            pass
            elif upload_pit_raw_bundle_to_db:
                try:
                    upload_pit_raw_bundle_to_db()
                except Exception:
                    pass

            # 4. Auto-restore stale flags & immediately refresh UI health audit cache
            if check_and_restore_stale_stock:
                restored_in_batch = 0
                for _bsym in batch_syms:
                    try:
                        if check_and_restore_stale_stock(
                            symbol=_bsym,
                            source="FILING_WATCHER_BATCH_HEAL",
                            notify_admin=False,
                            force=False,
                            rebuild_snapshot=False,
                            sync_raw_cache=False,
                            clear_health_cache=False,
                        ):
                            restored_in_batch += 1
                    except Exception:
                        pass
                if clear_unified_stock_data_health_cache:
                    try:
                        clear_unified_stock_data_health_cache()
                    except Exception:
                        pass
                if get_unified_stock_data_health_audit:
                    try:
                        get_unified_stock_data_health_audit(force=True)
                    except Exception:
                        pass
                logger.info(
                    f"✅ [filling scanner] [{reason_label}] UI health cache refreshed "
                    f"(restored={restored_in_batch}/{len(batch_syms)})."
                )

        def _process_symbol(sym: str) -> None:
            sym_u = sym.strip().upper()
            is_targeted_symbol = bool(targeted_symbols_set and sym_u in targeted_symbols_set)
            try:
                if run_ctx and getattr(run_ctx, "is_stopped", False):
                    return
                nse_prov, bse_prov = _get_thread_providers()
                snap_row = snap_lookup.get(sym_u)
                snap_annual = str(snap_row.get("latest_annual_period") or "")[:10] if snap_row is not None else ""
                freshness = str(snap_row.get("pit_freshness_status") or "FRESH") if snap_row is not None else "MISSING"
                prov_status = str(snap_row.get("provenance_status") or "") if snap_row is not None else "MISSING"
                _raw_bfsi = snap_row.get("is_bfsi") if snap_row is not None else None
                is_bfsi = bool(_raw_bfsi) if (_raw_bfsi is not None and not pd.isna(_raw_bfsi)) else False
                _raw_inelig = snap_row.get("is_structural_ineligible") if snap_row is not None else None
                is_struct_ineligible = bool(_raw_inelig) if (_raw_inelig is not None and not pd.isna(_raw_inelig)) else False
                _raw_gap = snap_row.get("filing_gap_detected") if snap_row is not None else None
                snap_gap_flag = bool(_raw_gap) if (_raw_gap is not None and not pd.isna(_raw_gap)) else False

                # ── HIGH-WATER MARK & BOOTSTRAP INGESTION GATE ──
                # Check local raw filing coverage in data/pit_raw_filings/<symbol>.json
                raw_path = self.pit_raw_dir / f"{sym_u}.json"
                local_annual_count = 0
                latest_local_period = None
                annual_years = set()
                quarterly_periods = set()
                latest_annual_rec = None
                has_corrupt_or_empty_raw = False
                has_nse_history = False
                _ldata: List[Dict[str, Any]] = []

                if raw_path.exists():
                    try:
                        with open(raw_path, "r", encoding="utf-8") as _rf:
                            _ldata = json.load(_rf)
                        if isinstance(_ldata, list) and len(_ldata) > 0:
                            for _r in _ldata:
                                if str(_r.get("exchange") or "").upper() == "NSE" or "NSE" in str(_r.get("filing_id") or "").upper():
                                    has_nse_history = True
                                _p = _normalize_iso_date(str(_r.get("period_end_date") or _r.get("date") or ""))
                                if not _p or _p < get_historical_cutoff_date(as_of_date):
                                    continue
                                _st = str(_r.get("statement_type") or _r.get("period") or "").upper()
                                _st_class = classify_statement_type(_st, period_end_date=_p)
                                is_ann = (_st_class == "ANNUAL")
                                is_qtr = (_st_class in ("QUARTERLY", "HALF_YEARLY", "NINE_MONTHS"))

                                # Annual statements: strictly audited/full-year ANNUAL results
                                # (Strict guard: Q4 QUARTERLY -03-31 is NOT an ANNUAL statement in rebuild_pit_from_exchange)
                                is_genuine_annual = is_ann and not _p.endswith(("-06-30", "-09-30"))
                                if is_genuine_annual:
                                    local_annual_count += 1
                                    try:
                                        annual_years.add(int(_p[:4]))
                                    except Exception:
                                        pass
                                    if is_ann:
                                        if latest_annual_rec is None or _p > str(latest_annual_rec.get("period_end_date", "")):
                                            latest_annual_rec = _r
                                        elif _p == str(latest_annual_rec.get("period_end_date", "")) and (_r.get("total_debt") is not None or _r.get("total_equity") is not None):
                                            latest_annual_rec = _r
                                    elif latest_annual_rec is None or _p > str(latest_annual_rec.get("period_end_date", "")):
                                        latest_annual_rec = _r

                                # Quarterly statements: Q1, Q2, Q3, and Q4 (including March 31 quarters)
                                if is_qtr or not is_ann or _p.endswith("-03-31"):
                                    quarterly_periods.add(_p)

                                if not latest_local_period or _p > latest_local_period:
                                    latest_local_period = _p
                        else:
                            has_corrupt_or_empty_raw = True
                    except Exception as _r_err:
                        logger.debug(f"[filling scanner] Local file read error for {sym_u}: {_r_err}")
                        has_corrupt_or_empty_raw = True
                else:
                    has_corrupt_or_empty_raw = True

                # ── STATE & FAST PATH INITIALIZATION ──
                prev_sym_state = self.state.get(sym_u, {})
                already_bootstrapped = bool(prev_sym_state.get("bootstrap_completed", False))

                # ── DYNAMIC ABSOLUTE 0ms FAST PATH: LATEST CONCLUDED QUARTER ALREADY IN LOCAL ──
                sym_is_half_yearly = is_half_yearly_filer(sym_u, _ldata)
                if sym_is_half_yearly:
                    _ref_d = as_of_date or date.today()
                    if _ref_d.month >= 10:
                        latest_concluded_qtr = f"{_ref_d.year}-09-30"
                    elif _ref_d.month >= 4:
                        latest_concluded_qtr = f"{_ref_d.year}-03-31"
                    else:
                        latest_concluded_qtr = f"{_ref_d.year - 1}-09-30"
                else:
                    latest_concluded_qtr = _run_latest_concluded_qtr  # cached once per run to avoid 861 recomputations
                def _has_metric_fact(val: Any) -> bool:
                    if val is None:
                        return False
                    if isinstance(val, float) and pd.isna(val):
                        return False
                    return True

                has_latest_concluded_quarter = any(
                    (_normalize_iso_date(str(_r.get("period_end_date") or _r.get("period_end") or _r.get("date") or "")) >= latest_concluded_qtr)
                    and (_has_metric_fact(_r.get("revenue")) or _has_metric_fact(_r.get("net_profit")))
                    for _r in _ldata if isinstance(_r, dict)
                )

                _now_d = (as_of_date or date.today())
                _latest_ann_end_chk = str(latest_annual_rec.get("period_end_date") or "") if latest_annual_rec else ""
                _is_cal_yr_chk = _latest_ann_end_chk.endswith("-12-31") or any(str(p).endswith("-12-31") for p in annual_years)
                _exp_ann_yr = ((_now_d.year - 1) if _now_d.month >= 4 else (_now_d.year - 2)) if _is_cal_yr_chk else (_now_d.year if _now_d.month >= 6 else (_now_d.year - 1))
                has_stale_or_missing_annual = (not annual_years) or (max(annual_years) < (_exp_ann_yr - 1))
                snap_status_chk = str(snap_row.get("pit_freshness_status") or "").upper() if snap_row else ""
                _snap_age_val = snap_row.get("listing_age_years") if snap_row else None
                try:
                    _snap_age_f = float(_snap_age_val) if (_snap_age_val is not None and not pd.isna(_snap_age_val)) else 99.0
                except Exception:
                    _snap_age_f = 99.0
                _snap_is_bfsi = bool(snap_row.get("is_bfsi", False)) if snap_row else False
                _snap_base_loss = bool(snap_row.get("pat_base_year_loss", False)) if snap_row else False
                _snap_sales5y = snap_row.get("sales_cagr_5y") if snap_row else None
                _snap_pat5y = snap_row.get("pat_cagr_5y") if snap_row else None
                _missing_5y_cagr = (
                    ((not _snap_is_bfsi) and (_snap_sales5y is None or pd.isna(_snap_sales5y)))
                    or ((not _snap_base_loss) and (_snap_pat5y is None or pd.isna(_snap_pat5y)))
                )
                needs_5y_annual_backfill = bool(
                    _missing_5y_cagr
                    and _snap_age_f >= 6.0
                    and local_annual_count < 6
                    and (force_backfill or is_targeted_symbol or not prev_sym_state.get("historical_backfill_attempted", False))
                )

                if (
                    not force_backfill
                    and not is_targeted_symbol
                    and not has_corrupt_or_empty_raw
                    and has_latest_concluded_quarter
                    and not has_stale_or_missing_annual
                    and not needs_5y_annual_backfill
                    and snap_status_chk not in ("DATA_STALE", "STALE", "PIT_DATA_STALE")
                    and (local_annual_count >= 3 or (not targeted_symbols_set and (not snap_gap_flag or already_bootstrapped)))
                ):
                    with self._state_lock:
                        from zoneinfo import ZoneInfo
                        now_ist_str = datetime.now(ZoneInfo("Asia/Kolkata")).isoformat()
                        latest_ann_p = str(latest_annual_rec.get("period_end_date")) if latest_annual_rec else None
                        if latest_ann_p and not latest_ann_p.endswith(("-03-31", "-12-31")):
                            latest_ann_p = None
                        if sym_u not in self.state:
                            self.state[sym_u] = {
                                "filings": {},
                                "latest_filing_date": latest_local_period,
                                "latest_annual_date": latest_ann_p,
                                "snapshot_status": freshness,
                                "bootstrap_completed": True,
                                "last_polled_at": now_ist_str,
                            }
                        else:
                            self.state[sym_u]["bootstrap_completed"] = True
                            self.state[sym_u]["last_polled_at"] = now_ist_str
                            if latest_local_period:
                                self.state[sym_u]["latest_filing_date"] = latest_local_period
                            if latest_ann_p:
                                self.state[sym_u]["latest_annual_date"] = latest_ann_p
                    with counter_lock:
                        skipped_complete_count[0] += 1
                    logger.info(
                        f"⚡ [filling scanner] [{completed_count[0] + 1}/{len(symbols)}] {sym_u}: "
                        f"HAS LATEST RESULT ({latest_concluded_qtr} present in local DB/cache | latest_period={latest_local_period} | annual_count={local_annual_count}). "
                        f"Skipping in 0ms."
                    )
                    # INVARIANT: If stock already has latest concluded quarter, perform fast DB-only cool-off unblocking
                    # (skip rewriting/uploading 5MB canonical parquet per skipped symbol).
                    try:
                        try:
                            from app.database import check_and_restore_stale_stock, sync_raw_filings_cache_for_symbol
                        except ImportError:
                            from database import check_and_restore_stale_stock, sync_raw_filings_cache_for_symbol
                        try:
                            _was_restored = check_and_restore_stale_stock(
                                symbol=sym_u,
                                source="EXCHANGE_FILING_WATCHER_LATEST_CONFIRMED",
                                period_end=latest_local_period or latest_concluded_qtr,
                                notify_admin=False,
                                force=False,
                                is_fresh_confirmed=(not has_stale_or_missing_annual and snap_status_chk in ("VALID", "FRESH")),
                                rebuild_snapshot=False,
                                sync_raw_cache=False,
                                clear_health_cache=False,
                            )
                        except TypeError:
                            _was_restored = check_and_restore_stale_stock(
                                symbol=sym_u,
                                source="EXCHANGE_FILING_WATCHER_LATEST_CONFIRMED",
                                period_end=latest_local_period or latest_concluded_qtr,
                                notify_admin=False,
                                force=True,
                            )
                        if is_targeted_symbol or _was_restored:
                            with events_lock:
                                pending_rebuild_syms.add(sym_u)
                        if _was_restored:
                            sync_raw_filings_cache_for_symbol(sym_u)
                    except Exception as _rst_err:
                        logger.debug(f"[filling scanner] latest result restore note for {sym_u}: {_rst_err}")

                    # Check if canonical snapshot has lagged behind disk or if explicitly targeted
                    snap_qtr = str(snap_row.get("latest_quarterly_period") or "")[:10] if snap_row else ""
                    snap_status_val = str(snap_row.get("pit_freshness_status") or "").upper() if snap_row else ""
                    snapshot_lagging = bool(snap_row is None or snap_qtr < latest_concluded_qtr or snap_status_val not in ("VALID", "FRESH"))
                    if snapshot_lagging or is_targeted_symbol:
                        with events_lock:
                            pending_rebuild_syms.add(sym_u)
                    return

                # 1. Intermediate Annual Gap Detection (y[i+1] - y[i] > 1) within required lookback window
                # [RULE 67 CHANGE-RATIONALE: Filter to required lookback window so ancient gaps before 2020 do not trigger false heals]
                min_gap_check_year = (as_of_date or date.today()).year - HISTORICAL_LOOKBACK_YEARS
                sorted_annual_years = sorted([y for y in annual_years if y >= min_gap_check_year])
                has_intermediate_gap = False
                intermediate_gap_reason = None
                missing_years: List[int] = []
                for i in range(len(sorted_annual_years) - 1):
                    gap = sorted_annual_years[i + 1] - sorted_annual_years[i]
                    if gap > 1:
                        has_intermediate_gap = True
                        missing_years = list(range(sorted_annual_years[i] + 1, sorted_annual_years[i + 1]))
                        intermediate_gap_reason = f"Missing intermediate FY {missing_years} between {sorted_annual_years[i]} and {sorted_annual_years[i + 1]} in {sorted_annual_years}"
                        break

                # 2. Tail Annual Gap Detection (Latest annual vs expected completed FY from calendar date)
                # In India, most companies end FY on March 31 (audited by May 30).
                # Calendar-year companies (e.g. ABB, Nestle, Castrol) end FY on Dec 31 (audited by March/April).
                now_dt = date.today()
                latest_ann_end = str(latest_annual_rec.get("period_end_date") or "") if latest_annual_rec else ""
                is_calendar_yr = latest_ann_end.endswith("-12-31") or any(str(p).endswith("-12-31") for p in annual_years)
                if is_calendar_yr:
                    # Calendar year ends Dec 31; audited results published by March/April of following year.
                    expected_completed_annual_yr = (now_dt.year - 1) if now_dt.month >= 4 else (now_dt.year - 2)
                else:
                    expected_completed_annual_yr = now_dt.year if now_dt.month >= 6 else (now_dt.year - 1)

                has_tail_annual_gap = False
                tail_gap_reason = None
                if not annual_years or max(annual_years) < expected_completed_annual_yr:
                    has_tail_annual_gap = True
                    tail_gap_reason = f"Latest annual FY {max(annual_years) if annual_years else 'NONE'} is older than expected completed FY {expected_completed_annual_yr}"

                # 3. Intermediate Quarterly Gap Detection in Trailing 24 Months (>120d standard, >210d SME half-yearly)
                has_quarterly_gap = False
                quarterly_gap_reason = None
                quarterly_gap_start = None
                _max_q_gap_days = 210 if sym_is_half_yearly else 120
                if quarterly_periods:
                    recent_qs = sorted([p for p in quarterly_periods if p >= "2024-01-01"])
                    for qi in range(len(recent_qs) - 1):
                        try:
                            d1 = datetime.strptime(recent_qs[qi], "%Y-%m-%d").date()
                            d2 = datetime.strptime(recent_qs[qi + 1], "%Y-%m-%d").date()
                            if (d2 - d1).days > _max_q_gap_days:
                                has_quarterly_gap = True
                                quarterly_gap_start = recent_qs[qi]
                                quarterly_gap_reason = f"Missing intermediate quarter between {recent_qs[qi]} and {recent_qs[qi+1]} ({(d2 - d1).days}d gap)"
                                break
                        except Exception:
                            pass

                # 4. Insufficient Depth (< 6 annual observations) with Missing 5Y CAGR
                insufficient_depth = len(sorted_annual_years) < 6
                has_missing_cagr = snap_row is not None and (snap_row.get("sales_cagr_5y") is None or pd.isna(snap_row.get("sales_cagr_5y")))
                depth_reason = None
                if insufficient_depth and not is_struct_ineligible and not is_bfsi and has_missing_cagr:
                    depth_reason = f"Insufficient annual depth ({len(sorted_annual_years)} < 6 years: {sorted_annual_years}) with missing 5Y CAGR"

                # 5. Missing Balance Sheet Facts in Latest Annual Record (total_debt or total_equity)
                has_missing_bs_facts = False
                missing_bs_reason = None
                if latest_annual_rec and not is_bfsi:
                    debt_val = latest_annual_rec.get("total_debt") or latest_annual_rec.get("debt")
                    eq_val = latest_annual_rec.get("total_equity") or latest_annual_rec.get("equity")
                    if debt_val is None or eq_val is None:
                        has_missing_bs_facts = True
                        missing_bs_reason = f"Latest annual record ({latest_annual_rec.get('period_end_date')}) missing total_debt or total_equity"

                # 6. Missing Canonical Snapshot Metrics (UNCERTIFIED, Sales CAGR, EV/EBITDA, D/E, ROCE)
                has_missing_canonical_metrics = False
                missing_metric_reason = None
                if snap_row is not None and not is_struct_ineligible:
                    if prov_status == "UNCERTIFIED":
                        has_missing_canonical_metrics = True
                        missing_metric_reason = "Canonical snapshot row is UNCERTIFIED"
                    elif is_bfsi and pd.isna(snap_row.get("roe")):
                        has_missing_canonical_metrics = True
                        missing_metric_reason = "Missing ROE for BFSI in canonical snapshot"
                    elif _missing_5y_cagr and _snap_age_f >= 6.0 and len(sorted_annual_years) < 6:
                        has_missing_canonical_metrics = True
                        missing_metric_reason = f"Missing 5Y CAGR with only {len(sorted_annual_years)}/6 annual filings"
                    elif not is_bfsi and pd.isna(snap_row.get("sales_cagr_5y")) and len(sorted_annual_years) >= 6:
                        has_missing_canonical_metrics = True
                        missing_metric_reason = "Missing 5Y Sales CAGR despite 6+ annual filings"
                    elif not is_bfsi and pd.isna(snap_row.get("current_ev_ebitda")):
                        has_missing_canonical_metrics = True
                        missing_metric_reason = "Missing current EV/EBITDA in canonical snapshot"
                    elif not is_bfsi and pd.isna(snap_row.get("debt_to_equity")):
                        has_missing_canonical_metrics = True
                        missing_metric_reason = "Missing Debt/Equity in canonical snapshot"
                    elif not is_bfsi and pd.isna(snap_row.get("roce_5y_avg")) and len(sorted_annual_years) >= 6:
                        has_missing_canonical_metrics = True
                        missing_metric_reason = "Missing 5Y ROCE average in canonical snapshot"

                # ── CONSOLIDATED BOOTSTRAP DECISION ──
                # If a symbol previously attempted bootstrap and local raw data has valid filings,
                # do not infinitely re-attempt full backfill on every cron run for unresolvable exchange gaps.
                # However, when explicitly targeted by admin/user (is_targeted_symbol), always allow gap/tail/depth healing
                # so min_cutoff=2020-01-01 is used instead of HISTORY COMPLETE (min_cutoff=latest_local_period).
                _allow_heal = (not already_bootstrapped) or is_targeted_symbol
                needs_bootstrap = (
                    force_backfill
                    or needs_5y_annual_backfill
                    or has_corrupt_or_empty_raw
                    or (len(sorted_annual_years) == 0 and not is_struct_ineligible)
                    or (freshness not in ("FRESH", "VALID") and _allow_heal)
                    or not latest_local_period
                    or (_allow_heal and (
                        snap_gap_flag
                        or not snap_annual
                        or has_intermediate_gap
                        or has_tail_annual_gap
                        or has_quarterly_gap
                        or (depth_reason is not None)
                        or has_missing_bs_facts
                        or has_missing_canonical_metrics
                        or snap_row is None
                    ))
                )

                # [RULE 67 CHANGE-RATIONALE: Universal Recent Poll & Market Sweep Integrity Check]
                # Check whether this symbol was polled/checked within the last 24 hours,
                # and whether an active exchange poll (Tier-1/2/3) already ran within the last 6 hours.
                last_polled = str(self.state.get(sym_u, {}).get("last_polled_at") or "")
                last_active_polled = str(self.state.get(sym_u, {}).get("last_active_poll_at") or "")
                polled_recently = False
                actively_polled_within_6h = False
                if last_polled:
                    try:
                        from dateutil.parser import parse as _parse_dt
                        dt_polled = _parse_dt(last_polled)
                        now_ist_dt = datetime.now(dt_polled.tzinfo)
                        if (now_ist_dt.date() == dt_polled.date()) or ((now_ist_dt - dt_polled).total_seconds() < 86400):
                            polled_recently = True
                    except Exception:
                        pass
                if last_active_polled:
                    try:
                        from dateutil.parser import parse as _parse_dt
                        dt_act = _parse_dt(last_active_polled)
                        now_act_dt = datetime.now(dt_act.tzinfo)
                        if (now_act_dt - dt_act).total_seconds() < 21600:
                            actively_polled_within_6h = True
                    except Exception:
                        pass

                # Check if market sweep found a newer filing than latest local period
                has_newer_sweep_filing = False
                if market_sweep_ok:
                    sym_sweep_items = market_sweep_filings.get(sym_u, [])
                    existing_local_periods = {
                        _normalize_iso_date(str(_r.get("period_end_date") or _r.get("date") or ""))
                        for _r in _ldata if isinstance(_r, dict)
                    }
                    existing_local_filing_ids = {
                        str(_r.get("filing_id") or "").strip()
                        for _r in _ldata if isinstance(_r, dict) and _r.get("filing_id")
                    }

                    for it in sym_sweep_items:
                        p_end = _normalize_iso_date(it.get("period_end_date") or it.get("toDate"))
                        if not p_end or len(p_end) != 10:
                            desc_txt = f"{it.get('desc', '')} {it.get('attchmntText', '')}"
                            try:
                                try:
                                    from app.data_providers.nse_xbrl_provider import _parse_period_end_from_announcement_text
                                except ImportError:
                                    from data_providers.nse_xbrl_provider import _parse_period_end_from_announcement_text
                                p_end = _parse_period_end_from_announcement_text(desc_txt)
                            except Exception:
                                p_end = None

                        # 1. Genuinely newer reporting period than anything we have locally
                        if p_end and latest_local_period and p_end > latest_local_period:
                            has_newer_sweep_filing = True
                            break
                        elif p_end and not latest_local_period:
                            has_newer_sweep_filing = True
                            break

                        # 2. Financial announcement for a missing local period (e.g. intermediate gap)
                        if p_end and p_end not in existing_local_periods:
                            has_newer_sweep_filing = True
                            break

                        # 3. Explicit revised/amended financial results filing with a new sequence number
                        is_amended = str(it.get("reInd", "")).upper() == "Y"
                        seq_num = str(it.get("seqNumber") or "").strip()
                        if is_amended and seq_num and seq_num not in existing_local_filing_ids:
                            has_newer_sweep_filing = True
                            break

                # ── RULE 67 / RESOURCE CONSERVATION INVARIANT: ZERO REDUNDANT SCRAPING ──
                # Check if this symbol was specifically targeted by user / admin
                is_targeted_symbol = bool(targeted_symbols_set and sym_u in targeted_symbols_set)

                # Check SEBI LODR statutory 45-day deadline for latest concluded quarter
                # If statutory deadline has passed (e.g. past Nov 14 for Q2 ended Sep 30),
                # an NSE-only market sweep CANNOT bypass BSE-listed or PDF-filing stocks!
                is_quarter_overdue = False
                sebi_deadline_str = ""
                try:
                    from datetime import date as _dt_d, timedelta as _dt_td
                    _qtr_dt = _dt_d.fromisoformat(latest_concluded_qtr)
                    _sebi_deadline = _qtr_dt + _dt_td(days=45)
                    sebi_deadline_str = _sebi_deadline.isoformat()
                    if (as_of_date or date.today()) > _sebi_deadline and not has_latest_concluded_quarter:
                        is_quarter_overdue = True
                except Exception:
                    pass

                # 1. Fast Market Sweep Bypass:
                # NSE publishes a market-wide announcement sweep covering the last 45 days.
                # If market sweep confirmed ZERO new announcements for this symbol, and the stock already
                # possesses its historical baseline on disk (e.g. annual filings present and non-empty):
                # The company simply has not published a newer result on the exchange yet.
                # Bypass in 0ms to eliminate 45-60s per-symbol ScraperAPI timeouts across the entire market!
                # STRICT INVARIANT: CANNOT bypass if:
                #   - Symbol was explicitly targeted by user/admin (is_targeted_symbol)
                #   - Latest concluded quarter is overdue under SEBI LODR (is_quarter_overdue)
                #   - Force backfill was requested (force_backfill)
                has_baseline = (
                    (local_annual_count >= 3 or len(sorted_annual_years) >= 3 or (latest_local_period and not has_corrupt_or_empty_raw))
                    and not force_backfill
                )
                can_market_sweep_bypass = (
                    market_sweep_ok
                    and not has_newer_sweep_filing
                    and has_baseline
                    and not is_targeted_symbol
                    and not is_quarter_overdue
                )
                if can_market_sweep_bypass:
                    with self._state_lock:
                        from zoneinfo import ZoneInfo
                        now_ist_str = datetime.now(ZoneInfo("Asia/Kolkata")).isoformat()
                        latest_ann_p = str(latest_annual_rec.get("period_end_date")) if latest_annual_rec else None
                        if latest_ann_p and not latest_ann_p.endswith(("-03-31", "-12-31")):
                            latest_ann_p = None
                        if sym_u not in self.state:
                            self.state[sym_u] = {
                                "filings": {},
                                "latest_filing_date": latest_local_period,
                                "latest_annual_date": latest_ann_p,
                                "snapshot_status": freshness,
                                "bootstrap_completed": True,
                                "last_polled_at": now_ist_str,
                            }
                        else:
                            self.state[sym_u]["bootstrap_completed"] = True
                            self.state[sym_u]["last_polled_at"] = now_ist_str
                            if latest_local_period:
                                self.state[sym_u]["latest_filing_date"] = latest_local_period
                            if latest_ann_p:
                                self.state[sym_u]["latest_annual_date"] = latest_ann_p
                            if (
                                snap_row is not None
                                and snap_row.get("provenance_status") == "CERTIFIED"
                                and snap_row.get("pit_freshness_status") in ("VALID", "FRESH")
                                and not bool(snap_row.get("filing_gap_detected", False))
                                and self.state[sym_u].get("snapshot_status") == SnapshotFreshnessStatus.INVALID.value
                            ):
                                self.state[sym_u]["snapshot_status"] = SnapshotFreshnessStatus.FRESH.value
                    with counter_lock:
                        skipped_complete_count[0] += 1
                    logger.info(
                        f"⚡ [filling scanner] [{completed_count[0] + 1}/{len(symbols)}] {sym_u}: "
                        f"BASELINE INTACT & 0 NEW FILINGS IN MARKET SWEEP (latest={latest_local_period}, annuals={local_annual_count}). "
                        f"Skipping exchange fetch in 0ms."
                    )
                    try:
                        try:
                            from app.database import check_and_restore_stale_stock
                        except ImportError:
                            from database import check_and_restore_stale_stock
                        # Fast DB-only unblocking without rewriting/uploading 5MB canonical parquet per skipped symbol
                        try:
                            check_and_restore_stale_stock(
                                symbol=sym_u,
                                source="MARKET_SWEEP_CONFIRMED",
                                period_end=latest_local_period,
                                notify_admin=False,
                                force=False,
                                is_fresh_confirmed=(not has_stale_or_missing_annual and snap_status_chk in ("VALID", "FRESH")),
                                rebuild_snapshot=False,
                                sync_raw_cache=False,
                                clear_health_cache=False,
                            )
                        except TypeError:
                            check_and_restore_stale_stock(
                                symbol=sym_u,
                                source="MARKET_SWEEP_CONFIRMED",
                                period_end=latest_local_period,
                                notify_admin=False,
                                force=True,
                            )
                    except Exception:
                        pass

                    # Check if canonical snapshot has lagged behind disk or if explicitly targeted
                    snap_qtr = str(snap_row.get("latest_quarterly_period") or "")[:10] if snap_row else ""
                    snap_status_val = str(snap_row.get("pit_freshness_status") or "").upper() if snap_row else ""
                    snapshot_lagging = bool(snap_row is None or snap_qtr < latest_concluded_qtr or snap_status_val not in ("VALID", "FRESH"))
                    if snapshot_lagging or is_targeted_symbol:
                        with events_lock:
                            pending_rebuild_syms.add(sym_u)
                    return

                # Prevent tight-loop re-scraping of missing/overdue stocks actively polled < 6h ago
                # (unless a new sweep disclosure appeared, force_backfill is set, or symbol was targeted).
                if (
                    actively_polled_within_6h
                    and not has_newer_sweep_filing
                    and not force_backfill
                    and not is_targeted_symbol
                ):
                    with counter_lock:
                        skipped_complete_count[0] += 1
                    logger.info(
                        f"⚡ [filling scanner] [{completed_count[0] + 1}/{len(symbols)}] {sym_u}: "
                        f"ACTIVE POLL COOLDOWN (<6h on {last_active_polled[:19]} | latest_local={latest_local_period}). "
                        f"Skipping redundant exchange scrape in 0ms."
                    )
                    return

                if is_targeted_symbol:
                    logger.info(
                        f"🎯 [filling scanner] [{completed_count[0] + 1}/{len(symbols)}] {sym_u}: "
                        f"EXPLICITLY TARGETED BY ADMIN/USER (latest_local={latest_local_period}). Bypassing 0ms skip to perform active multi-tier exchange scan."
                    )
                elif is_quarter_overdue:
                    logger.info(
                        f"⏳ [filling scanner] [{completed_count[0] + 1}/{len(symbols)}] {sym_u}: "
                        f"SEBI LODR OVERDUE for {latest_concluded_qtr} (deadline was {sebi_deadline_str}, latest_local={latest_local_period}). "
                        f"Bypassing NSE market sweep skip to actively query Tier-2 BSE and Tier-3 PDF attachments."
                    )

                # 2. If needs_bootstrap (e.g. historical annual gap or tail annual lag), BUT symbol was already polled
                #    within the last 24h AND market sweep confirms zero new filings on NSE/BSE today:
                #    DO NOT hammer ScraperAPI in a tight loop! Wait for the 24h window or a new market sweep disclosure.
                if needs_bootstrap and polled_recently and not has_newer_sweep_filing and not force_backfill and not is_targeted_symbol and not is_quarter_overdue:
                    with counter_lock:
                        skipped_complete_count[0] += 1
                    logger.info(
                        f"⚡ [filling scanner] [{completed_count[0] + 1}/{len(symbols)}] {sym_u}: "
                        f"BOOTSTRAP DEFERRED (polled within 24h on {last_polled[:19]}, 0 new disclosures in market sweep). "
                        f"Skipping redundant exchange scrape in 0ms."
                    )
                    return

                # 3. Fallback when market sweep was unavailable, but local data was checked today:
                if not is_targeted_symbol and not is_quarter_overdue and not market_sweep_ok and not force_backfill and not has_newer_sweep_filing:
                    if not polled_recently and snap_row is not None and local_annual_count >= 6 and not snap_gap_flag:
                        snap_as_of = str(snap_row.get("as_of_date") or "")
                        try:
                            from datetime import date as _dt_date
                            snap_date = _dt_date.fromisoformat(snap_as_of[:10])
                            now_date = date.today()
                            if (now_date - snap_date).days <= 3 and freshness in ("FRESH", "VALID"):
                                polled_recently = True
                        except Exception:
                            pass

                    if polled_recently:
                        with counter_lock:
                            skipped_complete_count[0] += 1
                        logger.info(
                            f"⚡ [filling scanner] [{completed_count[0] + 1}/{len(symbols)}] {sym_u}: "
                            f"DATA CHECKED TODAY (latest_period={latest_local_period}, annual_count={local_annual_count}). "
                            f"Skipping exchange fetch in 0ms."
                        )
                        return

                if has_newer_sweep_filing:
                    logger.info(
                        f"📢 [filling scanner] [{completed_count[0] + 1}/{len(symbols)}] {sym_u}: "
                        f"NEW FILING DISCOVERED IN MARKET SWEEP! (latest_local={latest_local_period}). Ingesting new disclosure..."
                    )

                if needs_bootstrap:
                    needs_full_history = bool(
                        force_backfill
                        or needs_5y_annual_backfill
                        or has_corrupt_or_empty_raw
                        or len(sorted_annual_years) == 0
                        or (depth_reason is not None)
                        or snap_row is None
                        or (freshness not in ("FRESH", "VALID") and len(sorted_annual_years) < 6)
                    )
                    if needs_full_history:
                        min_cutoff = get_historical_cutoff_date(as_of_date)
                    elif has_intermediate_gap and missing_years:
                        min_cutoff = f"{min(missing_years) - 1}-04-01"
                    elif has_tail_annual_gap or has_missing_bs_facts:
                        _ann_anchor = str(latest_annual_rec.get("period_end_date") or "")[:10] if latest_annual_rec else ""
                        if _ann_anchor:
                            min_cutoff = _ann_anchor
                        elif annual_years:
                            min_cutoff = f"{max(annual_years)}-01-01"
                        else:
                            min_cutoff = get_historical_cutoff_date(as_of_date)
                    elif has_quarterly_gap and quarterly_gap_start:
                        min_cutoff = quarterly_gap_start
                    elif has_missing_canonical_metrics:
                        if _missing_5y_cagr:
                            min_cutoff = get_historical_cutoff_date(as_of_date)
                        else:
                            _bs_lookback = (as_of - timedelta(days=900)).strftime("%Y-%m-%d")
                            min_cutoff = min(latest_local_period, _bs_lookback) if latest_local_period else _bs_lookback
                    else:
                        min_cutoff = get_historical_cutoff_date(as_of_date)
                    reason_desc = (
                        intermediate_gap_reason
                        or tail_gap_reason
                        or quarterly_gap_reason
                        or missing_bs_reason
                        or missing_metric_reason
                        or depth_reason
                        or ("EMPTY_OR_CORRUPT_RAW" if has_corrupt_or_empty_raw else None)
                        or ("ZERO_ANNUAL_OBSERVATIONS" if len(sorted_annual_years) == 0 else None)
                        or ("SNAP_GAP" if snap_gap_flag else f"freshness={freshness}")
                    )
                    with counter_lock:
                        bootstrap_ingested_count[0] += 1
                    logger.info(
                        f"🚀 [filling scanner] [{completed_count[0] + 1}/{len(symbols)}] {sym_u}: "
                        f"LATEST RESULT MISSING / HEAL NEEDED on disk (latest_local={latest_local_period or 'NONE'}, target_qtr={latest_concluded_qtr}). "
                        f"Reason: {reason_desc} | local_annual={local_annual_count}. "
                        f"Attempting to fetch from exchanges from {min_cutoff} (Tier-1 NSE XBRL, Tier-2 BSE, Tier-3 PDF)..."
                    )
                elif not has_latest_concluded_quarter:
                    # Stock is missing recent mandatory filings: query from last available local observation to today!
                    min_cutoff = latest_local_period or "2024-01-01"
                    if not latest_local_period or latest_local_period < latest_concluded_qtr:
                        status_msg = f"latest_local={latest_local_period or 'NONE'} < target_qtr={latest_concluded_qtr}"
                    else:
                        status_msg = f"target_qtr={latest_concluded_qtr} present on disk but financial metrics (revenue/net_profit) are null"
                    logger.info(
                        f"🔍 [filling scanner] [{completed_count[0] + 1}/{len(symbols)}] {sym_u}: "
                        f"LATEST RESULT MISSING/INCOMPLETE on disk ({status_msg}). "
                        f"Attempting to fetch missing filings from {min_cutoff} through today across exchanges (Tier-1 NSE XBRL, Tier-2 BSE, Tier-3 PDF)..."
                    )
                else:
                    # In incremental run with new filing: ONLY check for new filings!
                    min_cutoff = latest_local_period or "2024-01-01"
                    logger.info(
                        f"⚡ [filling scanner] [{completed_count[0] + 1}/{len(symbols)}] {sym_u}: "
                        f"HISTORY COMPLETE (latest_period={latest_local_period}, annual_count={local_annual_count}). "
                        f"Incremental check: fetching ONLY new filings (min_cutoff={min_cutoff})."
                    )

                raw_filings_list: List[Dict[str, Any]] = []
                nse_disc_anns: List[Dict[str, Any]] = []
                nse_fetch_count = 0
                nse_disc_count = 0
                bse_count = 0

                # ── FAST-PATH DIRECT SWEEP ATTACHMENT INGESTION ──
                # If market sweep discovered a newer filing for this symbol, extract it directly
                # from the in-memory announcement attachment (XBRL XML in 0.5s or SEBI Reg 33 PDF in 1s)
                # to avoid wasting 45-60s per stock on failing legacy corporates-financial-results calls!
                tried_pdf_urls: Set[str] = set()
                direct_sweep_success = False
                direct_sweep_attempted = False
                if market_sweep_ok and (has_newer_sweep_filing or not has_latest_concluded_quarter):
                    direct_sweep_attempted = True
                    _t_direct_sweep_start = time.time()
                    sym_sweep_disclosures = market_sweep_filings.get(sym_u, [])
                    # 1. First attempt XBRL XML extraction if available in sweep announcements
                    if nse_prov:
                        for it in sym_sweep_disclosures:
                            xbrl_url = it.get("xbrl")
                            if xbrl_url:
                                try:
                                    xml_path = nse_prov.download_xbrl_file(xbrl_url)
                                    if xml_path:
                                        bcast = str(it.get("broadCastDate") or it.get("filingDate") or "")
                                        fdate = _normalize_iso_date(str(it.get("filingDate") or ""))
                                        seq_num = str(it.get("seqNumber") or "")
                                        recs = nse_prov.parse_xbrl_document(
                                            xml_path=xml_path,
                                            symbol=sym_u,
                                            broadcast_timestamp=bcast,
                                            filing_date=fdate,
                                            filing_id=seq_num,
                                        )
                                        for r in recs:
                                            norm_p = _normalize_iso_date(r.period_end_date)
                                            if norm_p and norm_p >= min_cutoff:
                                                raw_filings_list.append({
                                                    "exchange": "NSE",
                                                    "filing_id": getattr(r, "filing_id", None) or f"NSE_{sym_u}_{norm_p}",
                                                    "period_end_date": norm_p,
                                                    "statement_type": r.period_type,
                                                    "basis": r.consolidation.value if hasattr(r.consolidation, "value") else str(r.consolidation),
                                                    "revenue": r.revenue,
                                                    "net_profit": r.net_profit,
                                                    "operating_profit": r.ebit,
                                                    "eps": r.eps,
                                                    "total_debt": r.total_debt,
                                                    "total_equity": r.total_equity,
                                                    "operating_cash_flow": getattr(r, "operating_cash_flow", None),
                                                    "shares_outstanding": r.shares_outstanding,
                                                    "filing_date": r.availability_date or f"{norm_p}T00:00:00",
                                                    "broadcast_timestamp": getattr(r, "broadcast_timestamp", None) or f"{norm_p}T00:00:00",
                                                })
                                except Exception as _xbrl_fast_err:
                                    logger.debug(f"[filling scanner] Fast-path sweep XBRL error for {sym_u}: {_xbrl_fast_err}")

                    # 2. Second attempt SEBI Reg 33 PDF extraction directly from sweep announcements
                    has_sweep_facts = any(
                        (r.get("revenue") is not None or r.get("net_profit") is not None)
                        for r in raw_filings_list
                    )
                    if not has_sweep_facts:
                        try:
                            from app.data_providers.exchange_pdf_parser import ExchangePdfParser, is_financial_result_announcement
                        except ImportError:
                            from data_providers.exchange_pdf_parser import ExchangePdfParser, is_financial_result_announcement
                        cand_pdf_anns = [
                            it for it in sym_sweep_disclosures
                            if (".pdf" in str(it.get("attchmntFile") or "").lower() or "annpdfopen" in str(it.get("attchmntFile") or "").lower())
                            and is_financial_result_announcement(it, str(it.get("attchmntFile") or ""))
                        ]
                        if cand_pdf_anns:
                            try:
                                pdf_parser = getattr(_tls, "pdf_parser", None) or ExchangePdfParser()
                                pdf_recs = pdf_parser.fetch_pdf_fallback_records(
                                    symbol=sym_u,
                                    announcements=cand_pdf_anns,
                                    existing_xml_periods=set(),
                                    min_cutoff=min_cutoff,
                                )
                                tried_pdf_urls.update(getattr(pdf_parser, "last_attempted_urls", {}).get(sym_u, []))
                                for r in pdf_recs:
                                    norm_p = _normalize_iso_date(r.period_end_date)
                                    if norm_p and norm_p >= min_cutoff:
                                        raw_filings_list.append({
                                            "exchange": "NSE",
                                            "source": "NSE_ANNOUNCEMENT_PDF",
                                            "filing_id": getattr(r, "filing_id", None) or f"NSE_PDF_{sym_u}_{norm_p}",
                                            "period_end_date": norm_p,
                                            "statement_type": r.period_type,
                                            "basis": r.consolidation.value if hasattr(r.consolidation, "value") else str(r.consolidation),
                                            "revenue": r.revenue,
                                            "net_profit": r.net_profit,
                                            "operating_profit": r.ebit,
                                            "eps": r.eps,
                                            "total_debt": r.total_debt,
                                            "total_equity": r.total_equity,
                                            "operating_cash_flow": getattr(r, "operating_cash_flow", None),
                                            "shares_outstanding": r.shares_outstanding,
                                            "filing_date": _normalize_iso_date(r.availability_date) or r.availability_date or f"{norm_p}T00:00:00",
                                            "broadcast_timestamp": getattr(r, "broadcast_timestamp", None) or f"{norm_p}T00:00:00",
                                        })
                            except Exception as _pdf_fast_err:
                                logger.debug(f"[filling scanner] Fast-path sweep PDF error for {sym_u}: {_pdf_fast_err}")

                    direct_sweep_success = any(
                        (r.get("revenue") is not None or r.get("net_profit") is not None)
                        for r in raw_filings_list
                    )
                    if direct_sweep_success:
                        logger.info(
                            f"⚡ [filling scanner] {sym_u}: Direct sweep attachment ingestion succeeded in {max(0.1, time.time() - _t_direct_sweep_start):.1f}s! "
                            f"Skipping redundant legacy corporates-financial-results calls."
                        )

                # 1. Poll NSE XBRL / Corporate Results (Primary Source) - if direct sweep did not ingest facts
                # [RULE 67 CHANGE-RATIONALE]: Preserve in-memory _sweep_announcements_cache when market_sweep_ok
                # so discover_filings avoids redundant legacy www.nseindia.com HTTP timeouts when sweep already holds disclosures.
                is_bse_only = sym_u.endswith(".BO") or str(sym_u).isdigit()
                should_poll_nse_legacy = bool(
                    nse_prov
                    and not is_bse_only
                    and not direct_sweep_success
                    and (needs_bootstrap or not has_latest_concluded_quarter or not market_sweep_ok or is_targeted_symbol)
                )
                if should_poll_nse_legacy:
                    try:
                        logger.info(f"🔍 [filling scanner] {sym_u}: Polling Tier-1 NSE XBRL results (cutoff={min_cutoff})...")
                        if hasattr(nse_prov, "_discovered_cache") and (needs_bootstrap or not has_latest_concluded_quarter):
                            nse_prov._discovered_cache.pop(sym_u, None)
                        _existing_valid_keys = set()
                        _old_qtr_cutoff = (as_of - timedelta(days=730)).strftime("%Y-%m-%d")
                        for _lr in _ldata:
                            if not isinstance(_lr, dict):
                                continue
                            _lp = _normalize_iso_date(str(_lr.get("period_end_date") or _lr.get("date") or ""))
                            if not _lp:
                                continue
                            _l_cls = classify_statement_type(str(_lr.get("statement_type") or _lr.get("period") or ""), period_end_date=_lp)
                            _has_rev_pat = (_lr.get("revenue") is not None or _lr.get("net_profit") is not None)
                            if not _has_rev_pat:
                                # Skip re-downloading >2Y old non-annual periods already recorded on disk
                                if _l_cls == "ANNUAL" or _lp >= _old_qtr_cutoff:
                                    continue
                            if _l_cls == "ANNUAL" and not is_bfsi and _lr.get("total_debt") is None and _lr.get("total_equity") is None:
                                continue
                            _basis_raw = " ".join([
                                str(_lr.get("basis") or ""),
                                str(_lr.get("consolidation") or ""),
                                str(_lr.get("statement_type") or ""),
                            ]).upper()
                            if "STANDALONE" in _basis_raw or "NON-CONSOLIDATED" in _basis_raw:
                                _bas_list = ("STANDALONE",)
                            elif "CONSOLIDATED" in _basis_raw:
                                # Consolidated is already complete for this period; skip redundant Standalone too
                                _bas_list = ("CONSOLIDATED", "STANDALONE")
                            else:
                                # Legacy records with basis=None cover the period for both bases
                                _bas_list = ("CONSOLIDATED", "STANDALONE")
                            _cls_list = [_l_cls]
                            if _l_cls in ("HALF_YEARLY", "NINE_MONTHS"):
                                _cls_list.append("HALF_YEAR")
                            for _b_item in _bas_list:
                                for _c_item in _cls_list:
                                    _existing_valid_keys.add((_lp, _b_item, _c_item))
                        try:
                            nse_records = nse_prov.fetch_raw_financials(sym_u, min_period_end_date=min_cutoff, skip_keys=_existing_valid_keys or None)
                        except TypeError:
                            nse_records = nse_prov.fetch_raw_financials(sym_u, min_period_end_date=min_cutoff)
                        if nse_records:
                            nse_fetch_count = len(nse_records)
                            logger.info(f"📥 [filling scanner] {sym_u}: Tier-1 NSE XBRL returned {nse_fetch_count} statements.")
                            for r in nse_records:
                                norm_p = _normalize_iso_date(r.period_end_date)
                                if not norm_p or norm_p < min_cutoff:
                                    continue
                                raw_filings_list.append({
                                    "exchange": "NSE",
                                    "filing_id": getattr(r, "filing_id", None) or f"NSE_{sym_u}_{norm_p}",
                                    "period_end_date": norm_p,
                                    "statement_type": r.period_type,
                                    "basis": r.consolidation.value if hasattr(r.consolidation, "value") else str(r.consolidation),
                                    "revenue": r.revenue,
                                    "net_profit": r.net_profit,
                                    "operating_profit": r.ebit,
                                    "eps": r.eps,
                                    "total_debt": r.total_debt,
                                    "total_equity": r.total_equity,
                                    "operating_cash_flow": getattr(r, "operating_cash_flow", None),
                                    "shares_outstanding": r.shares_outstanding,
                                    "filing_date": r.availability_date or f"{norm_p}T00:00:00",
                                    "broadcast_timestamp": getattr(r, "broadcast_timestamp", None) or f"{norm_p}T00:00:00",
                                })

                        # Only call discover_filings as announcement metadata supplement if fetch_raw_financials returned 0 records
                        # Store metadata-only rows in nse_disc_anns for Tier-3 PDF fallback (NEVER merge factless stubs into raw_filings_list)
                        if nse_fetch_count == 0:
                            try:
                                try:
                                    nse_rows = nse_prov.discover_filings(sym_u, min_period_end_date=min_cutoff)
                                except TypeError:
                                    nse_rows = nse_prov.discover_filings(sym_u)
                                if nse_rows:
                                    nse_disc_count = len(nse_rows)
                                    for r in nse_rows:
                                        if isinstance(r, dict):
                                            r_copy = dict(r)
                                            r_copy["exchange"] = "NSE"
                                            p_end = _normalize_iso_date(r_copy.get("period_end_date") or r_copy.get("toDate"))
                                            if p_end and p_end >= min_cutoff:
                                                raw_period = str(r_copy.get("period") or r_copy.get("statement_type") or "").upper()
                                                st = classify_statement_type(raw_period, period_end_date=p_end)
                                                r_copy["period_end_date"] = p_end
                                                r_copy["statement_type"] = st
                                                if r_copy.get("revenue") is not None or r_copy.get("net_profit") is not None:
                                                    raw_filings_list.append(r_copy)
                                                elif r_copy.get("attchmntFile") or r_copy.get("attachmentUrl"):
                                                    nse_disc_anns.append(r_copy)
                            except Exception as disc_err:
                                logger.warning(f"[filling scanner] NSE discover_filings supplement warning for {sym_u}: {disc_err}")
                    except Exception as nse_err:
                        logger.warning(f"[filling scanner] NSE discover/fetch warning for {sym_u}: {nse_err}")

                # 2. Poll BSE: Poll BSE if symbol is genuinely BSE-only, or if NSE did not return valid facts
                is_bse_only = sym_u.endswith(".BO") or str(sym_u).isdigit()
                is_nse_primary = (not is_bse_only)
                nse_has_facts = any(
                    r.get("exchange") == "NSE" and (r.get("revenue") is not None or r.get("net_profit") is not None)
                    for r in raw_filings_list
                )
                has_structured_facts = any(
                    (r.get("revenue") is not None or r.get("net_profit") is not None)
                    for r in raw_filings_list
                )
                has_latest_concluded_facts = any(
                    (_normalize_iso_date(r.get("period_end_date")) == latest_concluded_qtr)
                    and (r.get("revenue") is not None or r.get("net_profit") is not None)
                    for r in raw_filings_list
                )
                _min_recent_annual_dt = (as_of - timedelta(days=730)).strftime("%Y-%m-%d")
                has_recent_annual_anywhere = any(
                    (_normalize_iso_date(r.get("period_end_date") or r.get("toDate") or r.get("date")) or "") >= _min_recent_annual_dt
                    and classify_statement_type(
                        str(r.get("statement_type") or r.get("period") or "").upper(),
                        period_end_date=_normalize_iso_date(r.get("period_end_date") or r.get("toDate") or r.get("date")),
                    ) == "ANNUAL"
                    and (r.get("revenue") is not None or r.get("net_profit") is not None)
                    for r in (list(raw_filings_list) + (list(_ldata) if isinstance(_ldata, list) else []))
                    if isinstance(r, dict)
                )
                needs_recent_annual_fallback = (not has_recent_annual_anywhere) and (not is_struct_ineligible)
                should_poll_bse = bool(
                    (bse_prov is not None)
                    and not direct_sweep_success
                    and (
                        is_bse_only
                        or needs_recent_annual_fallback
                        or needs_5y_annual_backfill
                        or has_intermediate_gap
                        or has_missing_bs_facts
                        or has_missing_canonical_metrics
                        or (not nse_has_facts and (not has_latest_concluded_facts or not has_latest_concluded_quarter))
                        or (not has_structured_facts and (needs_bootstrap or not market_sweep_ok))
                    )
                )
                if should_poll_bse:
                    try:
                        logger.info(f"🔍 [filling scanner] {sym_u}: Polling Tier-2 BSE financials & announcements...")
                        scrip = bse_prov.resolve_bse_scrip_code(sym_u)
                        if scrip:
                            # 3a. BSE Financial Results
                            bse_rows = bse_prov.fetch_raw_financials(sym_u)
                            if bse_rows:
                                bse_count += len(bse_rows)
                                for r in bse_rows:
                                    norm_p = _normalize_iso_date(r.period_end_date)
                                    if not norm_p or norm_p < min_cutoff:
                                        continue
                                    raw_filings_list.append({
                                        "exchange": "BSE",
                                        "filing_id": getattr(r, "filing_id", None) or f"BSE_{sym_u}_{norm_p}",
                                        "period_end_date": norm_p,
                                        "statement_type": r.period_type,
                                        "basis": r.consolidation.value if hasattr(r.consolidation, "value") else str(r.consolidation),
                                        "revenue": r.revenue,
                                        "net_profit": r.net_profit,
                                        "operating_profit": r.ebit,
                                        "eps": r.eps,
                                        "total_debt": r.total_debt,
                                        "total_equity": r.total_equity,
                                        "operating_cash_flow": getattr(r, "operating_cash_flow", None),
                                        "shares_outstanding": r.shares_outstanding,
                                        "filing_date": r.availability_date or f"{norm_p}T00:00:00",
                                        "broadcast_timestamp": getattr(r, "broadcast_timestamp", None) or f"{norm_p}T00:00:00",
                                    })
                            # 3b. BSE Corporate Announcements (same-day results & board meetings -> Tier-3 PDF candidates only)
                            try:
                                bse_disc_rows = bse_prov.discover_filings(sym_u)
                                if bse_disc_rows:
                                    bse_count += len(bse_disc_rows)
                                    for r in bse_disc_rows:
                                        if isinstance(r, dict) and (r.get("revenue") is not None or r.get("net_profit") is not None):
                                            r_copy = dict(r)
                                            r_copy["exchange"] = "BSE"
                                            p_end = _normalize_iso_date(r_copy.get("period_end_date") or r_copy.get("toDate"))
                                            if p_end and p_end >= min_cutoff:
                                                raw_period = str(r_copy.get("period") or r_copy.get("statement_type") or "").upper()
                                                st = classify_statement_type(raw_period, period_end_date=p_end)
                                                r_copy["period_end_date"] = p_end
                                                r_copy["statement_type"] = st
                                                raw_filings_list.append(r_copy)
                            except Exception as bse_disc_err:
                                logger.warning(f"[filling scanner] BSE discover_filings warning for {sym_u}: {bse_disc_err}")
                            if bse_count > 0:
                                logger.info(f"📥 [filling scanner] {sym_u}: Tier-2 BSE returned {bse_count} statements.")
                    except Exception as bse_err:
                        logger.warning(f"[filling scanner] BSE discover warning for {sym_u}: {bse_err}")

                # 3. Tier-3 Fallback: Official Exchange Announcement PDF Statements (SEBI LODR Reg 33)
                # STRICT GOVERNANCE INVARIANT:
                # Activated ONLY IF BOTH NSE and BSE failed to provide structured XML for a given period.
                # If valid XML exists for a period on NSE or BSE, or if already attempted via direct sweep, do not re-run.
                _combined_annual_years: Set[int] = set()
                for _it in (list(raw_filings_list) + (list(_ldata) if isinstance(_ldata, list) else [])):
                    if isinstance(_it, dict) and (_it.get("revenue") is not None or _it.get("net_profit") is not None):
                        _pe = _normalize_iso_date(_it.get("period_end_date") or _it.get("toDate"))
                        if _pe and classify_statement_type(str(_it.get("statement_type") or _it.get("period") or "").upper(), period_end_date=_pe) == "ANNUAL":
                            try:
                                _combined_annual_years.add(int(_pe[:4]))
                            except Exception:
                                pass
                still_needs_annual_pdf = bool(
                    (needs_5y_annual_backfill and len(_combined_annual_years) < 6)
                    or has_intermediate_gap
                    or has_missing_bs_facts
                )
                should_run_tier3_pdf = bool(
                    not direct_sweep_success
                    and (
                        needs_recent_annual_fallback
                        or still_needs_annual_pdf
                        or (not has_latest_concluded_facts and not has_latest_concluded_quarter)
                        or (not has_structured_facts and (needs_bootstrap or not market_sweep_ok))
                    )
                )
                if should_run_tier3_pdf:
                    try:
                        logger.info(f"📑 [filling scanner] {sym_u}: Running Tier-3 fallback: searching official SEBI Reg 33 announcement PDFs...")
                        already_covered_periods: Set[str] = set()
                        covered_annual_periods: Set[str] = set()
                        for it in (list(raw_filings_list) + (list(_ldata) if isinstance(_ldata, list) else [])):
                            if not isinstance(it, dict):
                                continue
                            if it.get("revenue") is not None or it.get("net_profit") is not None:
                                p_e = _normalize_iso_date(it.get("period_end_date") or it.get("toDate"))
                                if p_e:
                                    already_covered_periods.add(p_e)
                                    _it_st = str(it.get("statement_type") or it.get("period") or "").upper()
                                    if classify_statement_type(_it_st, period_end_date=p_e) == "ANNUAL":
                                        covered_annual_periods.add(p_e)

                        # Gather candidate exchange announcements with PDF attachments
                        candidate_anns = []
                        if nse_prov and hasattr(nse_prov, "_sweep_announcements_cache") and sym_u in nse_prov._sweep_announcements_cache:
                            candidate_anns.extend(nse_prov._sweep_announcements_cache[sym_u])
                        elif nse_prov and hasattr(nse_prov, "_discovered_cache") and sym_u in nse_prov._discovered_cache:
                            candidate_anns.extend(nse_prov._discovered_cache[sym_u])

                        # Include NSE discovery metadata announcements + any filings carrying PDF links
                        for _na in nse_disc_anns:
                            if _na not in candidate_anns:
                                candidate_anns.append(_na)
                        for _rf in raw_filings_list:
                            if _rf.get("attchmntFile") and _rf not in candidate_anns:
                                candidate_anns.append(_rf)

                        # Also include BSE discovered announcements if BSE was queried
                        if 'bse_disc_rows' in locals() and bse_disc_rows:
                            candidate_anns.extend(bse_disc_rows)

                        # If candidate announcements are empty, actively discover from NSE directly
                        if not candidate_anns:
                            if nse_prov:
                                try:
                                    try:
                                        nse_disc = nse_prov.discover_filings(sym_u, min_period_end_date=min_cutoff)
                                    except TypeError:
                                        nse_disc = nse_prov.discover_filings(sym_u)
                                    if nse_disc:
                                        candidate_anns.extend(nse_disc)
                                except Exception as _nse_disc_err:
                                    logger.debug(f"[filling scanner] Tier-3 NSE announcement discovery error for {sym_u}: {_nse_disc_err}")

                        # Also query NSE Annual Reports archive when historical/recent annuals or BS facts are missing
                        if nse_prov and (needs_5y_annual_backfill or has_intermediate_gap or has_missing_bs_facts or not has_recent_annual_anywhere):
                            try:
                                _ar_url = f"https://www.nseindia.com/api/annual-reports?index=equities&symbol={sym_u}"
                                _ar_json = nse_prov._get(_ar_url, symbol=sym_u, timeout=15)
                                _ar_items = _ar_json.get("data", []) if isinstance(_ar_json, dict) else (_ar_json if isinstance(_ar_json, list) else [])
                                _covered_ar_years = {int(p[:4]) for p in covered_annual_periods if len(p) >= 4 and p[:4].isdigit()}
                                _is_dec_fy = any(p.endswith("-12-31") for p in covered_annual_periods)
                                _fy_suffix = "-12-31" if _is_dec_fy else "-03-31"
                                for _ar in _ar_items:
                                    if not isinstance(_ar, dict):
                                        continue
                                    _fn = str(_ar.get("fileName") or "").strip()
                                    _to_yr = str(_ar.get("toYr") or _ar.get("to_yr") or "").strip()
                                    _from_yr = str(_ar.get("fromYr") or _ar.get("from_yr") or "").strip()
                                    if not _fn or not _to_yr.isdigit():
                                        continue
                                    _ar_pend = f"{_to_yr}{_fy_suffix}"
                                    if _ar_pend >= min_cutoff and int(_to_yr) not in _covered_ar_years:
                                        candidate_anns.append({
                                            "attchmntFile": _fn,
                                            "desc": f"Annual Report FY {_from_yr}-{_to_yr} Audited Financial Results",
                                            "period_end_date": _ar_pend,
                                            "statement_type": "ANNUAL",
                                            "bse_category": "result",
                                            "an_dt": _ar.get("filingDate") or f"{_to_yr}-09-30",
                                        })
                            except Exception as _ar_err:
                                logger.debug(f"[filling scanner] NSE annual-reports discovery note for {sym_u}: {_ar_err}")

                        # [RULE 67 CHANGE-RATIONALE: ELIMINATE_DUPLICATE_BSE_SCRAPE_v1.0]
                        # Step 2 is the authoritative BSE polling gate (lines 1350-1425).
                        # If should_poll_bse was True, BSE financials and announcements were already queried.
                        # If should_poll_bse was False, the stock is 100% complete and healthy with contiguous
                        # NSE XML filings and has zero missing periods.
                        # Check existing local raw filings so previously fetched PDF or XML statements are NEVER re-downloaded
                        existing_local_covered: Set[str] = set()
                        if isinstance(_ldata, list):
                            for _loc in _ldata:
                                if _loc.get("revenue") is not None or _loc.get("net_profit") is not None:
                                    _lp = _normalize_iso_date(_loc.get("period_end_date") or _loc.get("toDate") or _loc.get("date"))
                                    if _lp:
                                        existing_local_covered.add(_lp)
                                        _loc_st = str(_loc.get("statement_type") or _loc.get("period") or "").upper()
                                        if classify_statement_type(_loc_st, period_end_date=_lp) == "ANNUAL":
                                            covered_annual_periods.add(_lp)

                        try:
                            from app.data_providers.exchange_pdf_parser import ExchangePdfParser, is_financial_result_announcement
                        except ImportError:
                            from data_providers.exchange_pdf_parser import ExchangePdfParser, is_financial_result_announcement

                        uncovered_pdf_anns = []
                        for ann in candidate_anns:
                            if not isinstance(ann, dict):
                                continue
                            raw_att = str(ann.get("attchmntFile") or ann.get("attachmentUrl") or "").strip()
                            att_f = raw_att.lower()
                            if not (".pdf" in att_f or ".zip" in att_f or "annpdfopen" in att_f):
                                continue
                            # Skip exact URLs already attempted & parsed in Step 0 direct sweep (prevents duplicate PDF downloads; still tries BSE/other URLs!)
                            norm_att_key = raw_att.split("?")[0].lower() if "nseindia" in att_f else raw_att.lower()
                            if norm_att_key in tried_pdf_urls or raw_att in tried_pdf_urls:
                                continue
                            if not is_financial_result_announcement(ann, raw_att):
                                continue
                            p_cand = _normalize_iso_date(ann.get("period_end_date") or ann.get("toDate"))
                            if not p_cand:
                                desc_comb = f"{ann.get('desc', '')} {ann.get('attchmntText', '')} {att_f}".lower()
                                try:
                                    try:
                                        from app.data_providers.nse_xbrl_provider import _parse_period_end_from_announcement_text
                                    except ImportError:
                                        from data_providers.nse_xbrl_provider import _parse_period_end_from_announcement_text
                                    p_cand = _parse_period_end_from_announcement_text(desc_comb)
                                except Exception:
                                    p_cand = None

                            _ann_fy_suffixes = ("-12-31",) if (snap_row is not None and snap_row.get("fy_end_month") == 12) else ("-03-31", "-12-31") if (snap_row is None or not snap_row.get("fy_end_month")) else ("-03-31",)
                            if p_cand:
                                needs_annual_for_fy = p_cand.endswith(_ann_fy_suffixes) and (p_cand not in covered_annual_periods)
                                if has_latest_concluded_quarter and needs_recent_annual_fallback and not needs_annual_for_fy:
                                    continue
                                if not needs_annual_for_fy:
                                    if p_cand in already_covered_periods:
                                        continue
                                    if p_cand in existing_local_covered:
                                        continue
                                if min_cutoff and p_cand < min_cutoff:
                                    continue
                                ann["period_end_date"] = p_cand
                            elif has_latest_concluded_quarter and needs_recent_annual_fallback:
                                _d_low = f"{ann.get('desc', '')} {ann.get('attchmntText', '')}".lower()
                                if "annual" not in _d_low and "audited" not in _d_low:
                                    continue
                            uncovered_pdf_anns.append(ann)

                        if uncovered_pdf_anns:
                            pdf_parser = getattr(_tls, "pdf_parser", None) or ExchangePdfParser()
                            _xml_covered_for_pdf = {
                                p for p in already_covered_periods
                                if not (p.endswith(("-03-31", "-12-31")) and p not in covered_annual_periods)
                            }
                            pdf_recs = pdf_parser.fetch_pdf_fallback_records(
                                symbol=sym_u,
                                announcements=uncovered_pdf_anns,
                                existing_xml_periods=_xml_covered_for_pdf,
                                min_cutoff=min_cutoff,
                                skip_urls=tried_pdf_urls,
                            )
                            for r in pdf_recs:
                                norm_p = _normalize_iso_date(r.period_end_date)
                                if not norm_p or norm_p < min_cutoff:
                                    continue
                                rec_exch = "BSE" if "BSE" in str(getattr(r, "source", "")).upper() else "NSE"
                                rec_src = getattr(r, "source", None) or f"{rec_exch}_ANNOUNCEMENT_PDF"
                                raw_filings_list.append({
                                    "exchange": rec_exch,
                                    "source": rec_src,
                                    "filing_id": getattr(r, "filing_id", None) or f"{rec_exch}_PDF_{sym_u}_{norm_p}",
                                    "period_end_date": norm_p,
                                    "statement_type": r.period_type,
                                    "basis": r.consolidation.value if hasattr(r.consolidation, "value") else str(r.consolidation),
                                    "revenue": r.revenue,
                                    "net_profit": r.net_profit,
                                    "operating_profit": r.ebit,
                                    "eps": r.eps,
                                    "total_debt": r.total_debt,
                                    "total_equity": r.total_equity,
                                    "operating_cash_flow": getattr(r, "operating_cash_flow", None),
                                    "shares_outstanding": r.shares_outstanding,
                                    "filing_date": _normalize_iso_date(r.availability_date) or r.availability_date or f"{norm_p}T00:00:00",
                                    "broadcast_timestamp": getattr(r, "broadcast_timestamp", None) or f"{norm_p}T00:00:00",
                                })
                                logger.info(
                                    f"📑 [filling scanner] {sym_u}: Ingested SEBI Reg 33 PDF statement for {norm_p} ({r.period_type}): "
                                    f"Revenue = {r.revenue} Cr, PAT = {r.net_profit} Cr (source={rec_src})"
                                )
                    except Exception as pdf_fallback_err:
                        logger.warning(f"[filling scanner] Tier-3 PDF fallback notice for {sym_u}: {pdf_fallback_err}")

                if not raw_filings_list or not any(raw_filings_list):
                    if 'uncovered_pdf_anns' in locals() and uncovered_pdf_anns:
                        ann_urls = [str(a.get('attchmntFile') or a.get('attachmentUrl') or '') for a in uncovered_pdf_anns if (a.get('attchmntFile') or a.get('attachmentUrl'))]
                        ann_periods = list({str(a.get('period_end_date')) for a in uncovered_pdf_anns if a.get('period_end_date')})
                        logger.warning(
                            f"⚠️ [filling scanner] {sym_u}: Found {len(uncovered_pdf_anns)} official financial results announcement(s) on exchange "
                            f"(periods: {ann_periods}), but automated table parsing could not extract structured facts "
                            f"(e.g. scanned image PDF without embedded text layer, non-standard table layout, or image-only tables). "
                            f"Filing URLs: {ann_urls[:3]}. Retaining existing local data (latest_period={latest_local_period or 'NONE'})."
                        )
                    else:
                        logger.info(
                            f"⚠️ [filling scanner] {sym_u}: Attempted exchange search (Tier 1/2/3) but 0 new filings found on NSE/BSE "
                            f"(company has not submitted results on exchange yet). Retaining existing local data (latest_period={latest_local_period or 'NONE'})."
                        )
                    with self._state_lock:
                        from zoneinfo import ZoneInfo
                        now_ist_str = datetime.now(ZoneInfo("Asia/Kolkata")).isoformat()
                        latest_ann_p = str(latest_annual_rec.get("period_end_date")) if latest_annual_rec else None
                        if latest_ann_p and not latest_ann_p.endswith(("-03-31", "-12-31")):
                            latest_ann_p = None
                        if sym_u not in self.state:
                            self.state[sym_u] = {
                                "filings": {},
                                "latest_filing_date": latest_local_period,
                                "latest_annual_date": latest_ann_p,
                                "snapshot_status": freshness,
                                "bootstrap_completed": not needs_bootstrap,
                                "last_polled_at": now_ist_str,
                                "last_active_poll_at": now_ist_str,
                            }
                        else:
                            self.state[sym_u]["last_polled_at"] = now_ist_str
                            self.state[sym_u]["last_active_poll_at"] = now_ist_str
                            if not needs_bootstrap:
                                self.state[sym_u]["bootstrap_completed"] = True
                            if latest_local_period:
                                self.state[sym_u]["latest_filing_date"] = latest_local_period
                            if latest_ann_p:
                                self.state[sym_u]["latest_annual_date"] = latest_ann_p
                    return

                import re as _re_poll
                _METRIC_KEYS = (
                    "revenue", "revenueFromOperations", "totalIncome", "revenue_cr",
                    "net_profit", "netProfitLossForPeriod", "netProfit", "pat", "pat_cr",
                    "operating_profit", "ebit", "operatingProfit",
                    "total_debt", "debt", "total_equity", "equity",
                    "operating_cash_flow", "ocf", "eps", "basicEps",
                )
                valid_items = []
                for item in raw_filings_list:
                    if not isinstance(item, dict) or not any(item.get(k) is not None for k in _METRIC_KEYS):
                        continue
                    raw_p = item.get("toDate") or item.get("period_end_date") or item.get("periodEnd") or ""
                    period_end = _normalize_iso_date(str(raw_p).strip())
                    if period_end and _re_poll.match(r'^\d{4}-\d{2}-\d{2}$', period_end) and period_end >= get_historical_cutoff_date(as_of_date):
                        item["period_end_date"] = period_end
                        valid_items.append(item)

                if not valid_items:
                    with self._state_lock:
                        from zoneinfo import ZoneInfo
                        now_ist_str = datetime.now(ZoneInfo("Asia/Kolkata")).isoformat()
                        latest_ann_p = str(latest_annual_rec.get("period_end_date")) if latest_annual_rec else None
                        if latest_ann_p and not latest_ann_p.endswith(("-03-31", "-12-31")):
                            latest_ann_p = None
                        if sym_u not in self.state:
                            self.state[sym_u] = {
                                "filings": {},
                                "latest_filing_date": latest_local_period,
                                "latest_annual_date": latest_ann_p,
                                "snapshot_status": freshness,
                                "bootstrap_completed": not needs_bootstrap,
                                "last_polled_at": now_ist_str,
                                "last_active_poll_at": now_ist_str,
                            }
                        else:
                            self.state[sym_u]["last_polled_at"] = now_ist_str
                            self.state[sym_u]["last_active_poll_at"] = now_ist_str
                            if not needs_bootstrap:
                                self.state[sym_u]["bootstrap_completed"] = True
                            if latest_local_period:
                                self.state[sym_u]["latest_filing_date"] = latest_local_period
                            if latest_ann_p:
                                self.state[sym_u]["latest_annual_date"] = latest_ann_p
                    return

                # Deduplicate and sort items chronologically
                valid_items.sort(key=lambda x: str(x.get("period_end_date", "")))

                # Group candidate filings by (period_end_date, statement_type, basis)
                # Keep the highest-quality / latest revision for each distinct statement
                by_statement: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
                for it in valid_items:
                    p_date = it["period_end_date"]
                    raw_st = str(it.get("period") or it.get("statement_type") or "QUARTERLY").upper()
                    st = classify_statement_type(raw_st, period_end_date=p_date)
                    c_val = str(it.get("consolidated", it.get("basis", ""))).lower()
                    bs = "STANDALONE" if ("standalone" in c_val or "non-consolidated" in c_val) else "CONSOLIDATED"
                    k = (p_date, st, bs)
                    if k not in by_statement:
                        by_statement[k] = it
                    else:
                        # Prefer records with actual numeric revenue/PAT facts over raw index rows
                        prev = by_statement[k]
                        prev_has_facts = (prev.get("revenue") is not None or prev.get("net_profit") is not None)
                        curr_has_facts = (it.get("revenue") is not None or it.get("net_profit") is not None)
                        if curr_has_facts and not prev_has_facts:
                            by_statement[k] = it

                # Evaluate all distinct statements through detect_filing_changes, then batch-merge once per symbol
                sym_new_events = 0
                pending_merges: List[Tuple[Dict[str, Any], str, str, str]] = []
                for (period_end, st_type, basis), item in by_statement.items():
                    fid = str(item.get("seqNumber") or item.get("filing_id") or f"{sym_u}_{period_end}_{st_type}_v1")
                    # [RULE 67 CHANGE-RATIONALE: Immutable deterministic timestamp prevents volatile payload hash mutation across daily runs]
                    bcast_time = str(item.get("broadCastDate") or item.get("filingDate") or item.get("broadcast_timestamp") or f"{period_end}T00:00:00")

                    raw_bytes = json.dumps(item, sort_keys=True).encode("utf-8")
                    meta_incoming = {
                        "filing_id": fid,
                        "period_end_date": period_end,
                        "statement_type": st_type,
                        "basis": basis,
                        "broadcast_timestamp": bcast_time,
                        "source_exchange": item.get("exchange", "NSE"),
                        "revision_number": int(item.get("seqNumber") or 1) if str(item.get("seqNumber", "")).isdigit() else 1,
                        "amended": str(item.get("reInd", "")).upper() == "Y",
                        "facts": item,
                    }

                    event = self.detect_filing_changes(sym_u, meta_incoming, raw_bytes, run_id=run_ctx.run_id if run_ctx else None, defer_state_save=True)
                    _needs_bs_enrich = False
                    if event.event_type == FilingEventType.NO_CHANGE and isinstance(_ldata, list):
                        for _loc in _ldata:
                            if not isinstance(_loc, dict):
                                continue
                            if (
                                _normalize_iso_date(_loc.get("period_end_date")) == period_end
                                and str(_loc.get("statement_type") or "").upper() == st_type
                                and str(_loc.get("basis") or "").upper() == basis
                            ):
                                if (_loc.get("total_equity") is None and item.get("total_equity") is not None) or (
                                    _loc.get("shares_outstanding") is None and item.get("shares_outstanding") is not None
                                ):
                                    _needs_bs_enrich = True
                                break
                    if event.event_type != FilingEventType.NO_CHANGE or _needs_bs_enrich:
                        sym_new_events += 1
                        pending_merges.append((item, period_end, st_type, basis))
                        with events_lock:
                            discovered_events.append(event.to_dict())
                        rev_str = f"₹{item.get('revenue')} Cr" if item.get('revenue') is not None else "N/A"
                        pat_str = f"₹{item.get('net_profit')} Cr" if item.get('net_profit') is not None else "N/A"
                        logger.info(
                            f"✨ [filling scanner] {sym_u}: Fetched new disclosure for {period_end} ({basis} {st_type}) | "
                            f"Revenue = {rev_str} | PAT = {pat_str} | Source: {item.get('source', item.get('exchange', 'NSE'))} | "
                            f"Queued for batch cache persist"
                        )

                if pending_merges:
                    self._merge_batch_into_pit_raw_filings(
                        sym_u,
                        pending_merges,
                        defer_db_sync=True,
                        defer_state_save=True,
                    )

                # 1. Remove per-symbol serialized rebuild; rebuild happens once per batch at completion / threshold.
                if sym_new_events > 0:
                    self._save_state()
                    with events_lock:
                        pending_rebuild_syms.add(sym_u)
                        actually_fetched_syms.add(sym_u)

                    try:
                        try:
                            from app.financial_data_integrity import record_exchange_watermark
                        except ImportError:
                            from financial_data_integrity import record_exchange_watermark
                        _now_iso_sym = datetime.now().isoformat()
                        _latest_bcast = max([str(it.get("broadCastDate") or it.get("filingDate") or it.get("period_end_date") or "") for it in by_statement.values()] or [""])
                        record_exchange_watermark(source_name="NSE", last_successful_check_at=_now_iso_sym, latest_filing_timestamp=_latest_bcast or None, symbol=sym_u)
                    except Exception as _sym_wm_err:
                        logger.debug(f"[filling scanner] Symbol watermark note for {sym_u}: {_sym_wm_err}")
                    logger.info(
                        f"✨ [filling scanner] {sym_u}: Ingested {sym_new_events} new/amended disclosures "
                        f"(NSE_records={nse_fetch_count}, NSE_discovered={nse_disc_count}, BSE={bse_count})."
                    )
                    try:
                        try:
                            from app.database import sync_raw_filings_cache_for_symbol, check_and_restore_stale_stock
                        except ImportError:
                            from database import sync_raw_filings_cache_for_symbol, check_and_restore_stale_stock
                        sync_raw_filings_cache_for_symbol(sym_u)
                        latest_ing_p = max(p_e for (p_e, _, _) in by_statement.keys()) if by_statement else None
                        try:
                            check_and_restore_stale_stock(
                                symbol=sym_u,
                                source="EXCHANGE_FILING_WATCHER_INGESTED",
                                period_end=latest_ing_p,
                                notify_admin=True,
                                force=True,
                                rebuild_snapshot=False,
                                sync_raw_cache=False,
                                clear_health_cache=False,
                            )
                        except TypeError:
                            check_and_restore_stale_stock(
                                symbol=sym_u,
                                source="EXCHANGE_FILING_WATCHER_INGESTED",
                                period_end=latest_ing_p,
                                notify_admin=True,
                                force=True,
                            )
                    except Exception as _rst_e:
                        logger.debug(f"[filling scanner] Immediate sync note for {sym_u}: {_rst_e}")
                else:
                    if not needs_bootstrap:
                        with counter_lock:
                            skipped_complete_count[0] += 1
                        logger.info(
                            f"✨ [filling scanner] {sym_u}: Up to date (0 new filings on exchange). Existing records untouched."
                        )
                    elif needs_bootstrap and valid_items and (not snap_annual or snap_gap_flag or freshness != "FRESH"):
                        with events_lock:
                            pending_rebuild_syms.add(sym_u)
                            actually_fetched_syms.add(sym_u)

                # Record polling completion and state for the symbol
                with self._state_lock:
                    from zoneinfo import ZoneInfo
                    now_ist_str = datetime.now(ZoneInfo("Asia/Kolkata")).isoformat()
                    latest_ann_p = str(latest_annual_rec.get("period_end_date")) if latest_annual_rec else None
                    if latest_ann_p and not latest_ann_p.endswith(("-03-31", "-12-31")):
                        latest_ann_p = None
                    if sym_u not in self.state:
                        self.state[sym_u] = {
                            "filings": {},
                            "latest_filing_date": latest_local_period,
                            "latest_annual_date": latest_ann_p,
                            "snapshot_status": freshness,
                            "bootstrap_completed": True,
                            "historical_backfill_attempted": True,
                            "last_polled_at": now_ist_str,
                            "last_active_poll_at": now_ist_str,
                        }
                    else:
                        self.state[sym_u]["bootstrap_completed"] = True
                        self.state[sym_u]["historical_backfill_attempted"] = True
                        self.state[sym_u]["last_polled_at"] = now_ist_str
                        self.state[sym_u]["last_active_poll_at"] = now_ist_str
                        if latest_local_period:
                            self.state[sym_u]["latest_filing_date"] = latest_local_period
                        if latest_ann_p:
                            self.state[sym_u]["latest_annual_date"] = latest_ann_p

            except Exception as sym_err:
                with counter_lock:
                    error_count[0] += 1
                logger.warning(f"[filling scanner] Exchange polling error for {sym_u}: {sym_err}")
            finally:
                should_batch_sync = False
                sync_reason = ""
                to_sync_syms_batch: List[str] = []
                with counter_lock:
                    completed_count[0] += 1
                    curr_c = completed_count[0]
                    total_syms = len(symbols)
                    pending_c = total_syms - curr_c
                    skipped_c = skipped_complete_count[0]
                    bootstrapped_c = bootstrap_ingested_count[0]
                    errs_c = error_count[0]
                    elapsed = max(0.1, time.time() - start_poll_time)
                    rate_per_min = round((curr_c / elapsed) * 60, 1)
                    if curr_c > 0 and pending_c > 0:
                        eta_seconds = (pending_c / curr_c) * elapsed
                        if eta_seconds >= 60:
                            eta_str = f"{int(eta_seconds // 60)}m {int(eta_seconds % 60)}s"
                        else:
                            eta_str = f"{int(eta_seconds)}s"
                    else:
                        eta_str = "0s"

                    with events_lock:
                        actually_fetched_c = len(actually_fetched_syms)
                        pending_syms_len = len(pending_rebuild_syms)
                        disc_len = len(discovered_events)
                        # DB Sync Trigger Invariant:
                        # 1. Sync to DB when 25 stocks are actually fetched and processed (len(pending_rebuild_syms) >= 25)
                        # 2. OR when all processing is done (curr_c == total_syms), even if count is less than 25 (pending_syms_len > 0)
                        fetched_triggered = (pending_syms_len >= FETCHED_SYNC_THRESHOLD)
                        final_triggered = (curr_c == total_syms and pending_syms_len > 0)
                        if fetched_triggered or final_triggered:
                            should_batch_sync = True
                            to_sync_syms_batch = sorted(list(pending_rebuild_syms))
                            pending_rebuild_syms.clear()
                            if fetched_triggered:
                                sync_reason = f"FETCHED_{FETCHED_SYNC_THRESHOLD}_STOCKS ({len(to_sync_syms_batch)} stocks)"
                            else:
                                sync_reason = f"FINAL_COMPLETION ({len(to_sync_syms_batch)} stocks)"

                            last_synced_count[0] = curr_c
                            last_synced_time[0] = time.time()

                    elapsed_since_sync = time.time() - last_synced_time[0]
                    should_update_progress = (
                        should_batch_sync
                        or (curr_c == 1)
                        or (curr_c % 2 == 0)
                        or (curr_c == total_syms)
                        or (elapsed_since_sync >= 10.0 and curr_c - last_synced_count[0] >= 5)
                    )

                    # Detailed progress log displaying Skipped, Pending, and Actually Fetched
                    pct = round((curr_c / total_syms) * 100, 1)
                    if curr_c % 2 == 0 or curr_c == total_syms or pending_c <= 10 or should_batch_sync:
                        logger.info(
                            f"📊 [filling scanner] [{curr_c}/{total_syms}] ({pct}%) | "
                            f"Done: {curr_c} | Pending: {pending_c} (ETA: {eta_str}) | "
                            f"Skipped (Up-to-Date): {skipped_c} | Actually Fetched: {actually_fetched_c} | "
                            f"Discovered Events: {disc_len} | Errors: {errs_c} | "
                            f"Rate: {rate_per_min}/min | Last: {sym_u}"
                        )

                # Batch DB synchronization outside counter_lock
                if should_batch_sync and to_sync_syms_batch:
                    with batch_sync_lock:
                        synced_batch_num[0] += 1
                        b_num = synced_batch_num[0]
                        pct = round((curr_c / total_syms) * 100, 1)

                        _heal_and_sync_batch(to_sync_syms_batch, f"BATCH {b_num} DB SYNC: {sync_reason}")

                        logger.info(
                            f"💾 [filling scanner] [BATCH {b_num} DB SYNC COMPLETE: {sync_reason}] [{curr_c}/{total_syms}] ({pct}%) | "
                            f"Pending: {pending_c} (ETA: {eta_str}) | Newly Ingested Batch: {len(to_sync_syms_batch)} | "
                            f"Actually Fetched Total: {actually_fetched_c} | DB heartbeat refreshed."
                        )
                        if callable(on_batch_synced):
                            try:
                                on_batch_synced(list(to_sync_syms_batch))
                            except Exception as _cb_err:
                                logger.warning(f"[filling scanner] on_batch_synced callback notice: {_cb_err}")

                # Lightweight progress update to DB
                if should_update_progress:
                    progress_summary = (
                        f"Done: {curr_c}/{total_syms} ({pct}%) | Pending: {pending_c} | "
                        f"Skipped: {skipped_c} | Actually Fetched: {actually_fetched_c} | "
                        f"Discovered: {disc_len}"
                    )
                    try:
                        try:
                            from app.database import update_scanner_run_heartbeat, upsert_scanner_health, update_scanner_run_progress
                        except ImportError:
                            from database import update_scanner_run_heartbeat, upsert_scanner_health, update_scanner_run_progress

                        if run_ctx and getattr(run_ctx, "run_id", None):
                            update_scanner_run_heartbeat(run_ctx.run_id)
                            update_scanner_run_progress(
                                run_id=run_ctx.run_id,
                                processed_count=curr_c,
                                total_count=total_syms,
                                summary_notes=progress_summary,
                                metrics_json={
                                    "processed": curr_c,
                                    "processed_count": curr_c,
                                    "total": total_syms,
                                    "total_count": total_syms,
                                    "total_scanned": total_syms,
                                    "pending": pending_c,
                                    "pending_count": pending_c,
                                    "actually_fetched": actually_fetched_c,
                                    "actually_fetched_count": actually_fetched_c,
                                    "fetch_success": actually_fetched_c,
                                    "skipped": skipped_c,
                                    "skipped_complete": skipped_c,
                                    "already_up_to_date": skipped_c,
                                    "pct": pct,
                                    "eta": eta_str,
                                    "bootstrapped": bootstrapped_c,
                                    "discovered": disc_len,
                                    "errors": errs_c,
                                    "batch_num": synced_batch_num[0],
                                    "sync_reason": sync_reason or "PROGRESS_UPDATE",
                                }
                            )

                        if not (run_ctx and getattr(run_ctx, "is_stopped", False)):
                            upsert_scanner_health(
                                scanner_name="FILING_WATCHER",
                                status="RUNNING",
                                processed_count=curr_c,
                                total_count=total_syms,
                                error_msg=progress_summary,
                                run_id=run_ctx.run_id if run_ctx else None,
                            )
                    except Exception as prog_err:
                        logger.debug(f"[filling scanner] Progress update error: {prog_err}")

        # Prioritize symbols needing filings:
        # Priority 0: Symbols with active announcements in exchange market sweep
        # Priority 1: Symbols with filing gaps or missing latest concluded quarter in local cache / snapshot
        # Priority 2: All other symbols
        def _sym_poll_priority(s: str) -> int:
            s_u = s.strip().upper()
            if s_u in market_sweep_filings:
                return 0
            s_snap = snap_lookup.get(s_u)
            if s_snap:
                if s_snap.get("filing_gap_detected"):
                    return 1
                q_p = str(s_snap.get("latest_quarterly_period") or "")[:10]
                if q_p < _run_latest_concluded_qtr:
                    return 2
            return 3

        ordered_symbols = sorted(symbols, key=_sym_poll_priority)

        with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="FilingPoll") as executor:
            from concurrent.futures import as_completed
            futures = {executor.submit(_process_symbol, s): s for s in ordered_symbols}
            for fut in as_completed(futures):
                if run_ctx and getattr(run_ctx, "is_stopped", False):
                    logger.critical("🛑 [filling scanner] Context stopped / watchdog safety fuse active. Cancelling remaining queued tasks.")
                    for f in futures:
                        if not f.done():
                            f.cancel()
                    break

        # Atomically persist updated watcher state (including bootstrap_completed markers)
        self._save_state(force_db=True)

        total_elapsed = time.time() - start_poll_time
        actually_fetched_final = len(actually_fetched_syms)
        # [RULE 67 CHANGE-RATIONALE: Expose exact execution metrics for dashboard telemetry and auditability]
        self.last_poll_stats = {
            "total_scanned": len(symbols),
            "already_up_to_date": skipped_complete_count[0],
            "fetch_attempted": max(0, len(symbols) - skipped_complete_count[0]),
            "fetch_success": actually_fetched_final,
            "actually_fetched": actually_fetched_final,
            "skipped": skipped_complete_count[0],
            "pending": 0,
            "fetch_failed": error_count[0],
            "duration_seconds": round(total_elapsed, 2),
        }
        logger.info(
            f"🏁 [filling scanner] Polling cycle complete in {total_elapsed:.1f}s | "
            f"Universe: {len(symbols)} | Skipped (Up-to-Date): {skipped_complete_count[0]} | "
            f"Actually Fetched: {actually_fetched_final} | "
            f"Backfilled: {bootstrap_ingested_count[0]} | Events Discovered: {len(discovered_events)} | "
            f"Errors: {error_count[0]}"
        )

        # Invariant: Upload updated pit_raw_bundle to DB so newly discovered/healed filings survive container restarts
        if bootstrap_ingested_count[0] > 0 or len(discovered_events) > 0 or len(synced_symbols) > 0 or actually_fetched_final > 0:
            try:
                try:
                    from app.database import upload_pit_raw_bundle_to_db
                except ImportError:
                    from database import upload_pit_raw_bundle_to_db
                upload_pit_raw_bundle_to_db()
            except Exception as bundle_err:
                logger.debug(f"[filling scanner] Raw filings bundle upload note: {bundle_err}")

        # Consolidated single-pass snapshot rebuild for any remaining unrebuilt symbols
        with events_lock:
            remaining_syms = sorted(list(pending_rebuild_syms))
            pending_rebuild_syms.clear()

        all_disc_syms = {str(e.get("symbol")).strip().upper() for e in discovered_events if e.get("symbol")}
        unrebuilt = sorted(list((all_disc_syms | set(remaining_syms) | actually_fetched_syms) - synced_symbols))

        if unrebuilt and rebuild_on_batch:
            logger.info(f"🔄 [filling scanner] Running final heal + snapshot rebuild for {len(unrebuilt)} remaining fetched symbols: {unrebuilt[:10]}...")
            try:
                _heal_and_sync_batch(unrebuilt, f"FINAL_TAIL ({len(unrebuilt)} stocks)")
            except Exception as auto_rb_err:
                logger.warning(f"[filling scanner] Final snapshot rebuild error: {auto_rb_err}")
        elif not rebuild_on_batch:
            logger.info(f"✅ [filling scanner] Raw filing poll finished for {actually_fetched_final} stocks (deferred snapshot rebuild to caller).")
        else:
            logger.info(f"✅ [filling scanner] All {actually_fetched_final} fetched stocks are fully synced and rebuilt in DB.")

        # Update final exchange watermarks for both NSE and BSE to guarantee FEED_HEARTBEAT_SLA freshness
        try:
            try:
                from app.financial_data_integrity import record_exchange_watermark
            except ImportError:
                from financial_data_integrity import record_exchange_watermark
            _now_iso_final = datetime.now().isoformat()
            record_exchange_watermark(source_name="NSE", last_successful_check_at=_now_iso_final)
            record_exchange_watermark(source_name="BSE", last_successful_check_at=_now_iso_final)
            logger.info("🛡️ [WATERMARK] Final multi-source exchange watermarks recorded successfully.")
        except Exception as _wm_f_err:
            logger.debug(f"[filling scanner] Final exchange watermark update note: {_wm_f_err}")

        if own_run_ctx and run_ctx:
            try:
                try:
                    from app.database import complete_scanner_execution_run, upsert_scanner_health
                except ImportError:
                    from database import complete_scanner_execution_run, upsert_scanner_health
                err_c = error_count[0] if 'error_count' in locals() else 0
                disc_c = len(discovered_events) if 'discovered_events' in locals() else 0
                complete_scanner_execution_run(
                    run_ctx,
                    total_scanned=len(symbols),
                    total_stocks=len(symbols),
                    fresh_data_count=max(0, len(symbols) - err_c),
                    incomplete_data_count=err_c,
                    summary_notes=f"Standalone poll finished. Discovered: {disc_c}, Errors: {err_c}"
                )
                upsert_scanner_health(
                    scanner_name="FILING_WATCHER",
                    status="OK",
                    last_success=datetime.now(ZoneInfo("Asia/Kolkata")).isoformat(),
                    processed_count=len(symbols),
                    total_count=len(symbols),
                    outcome="SUCCESS",
                    error_msg=None,
                    run_id=run_ctx.run_id if run_ctx else None
                )
            except Exception as _comp_err:
                logger.debug(f"[filling scanner] Standalone execution run completion note: {_comp_err}")

        return discovered_events

    def _merge_batch_into_pit_raw_filings(
        self,
        symbol: str,
        entries: List[Tuple[Dict[str, Any], str, str, str]],
        defer_db_sync: bool = False,
        defer_state_save: bool = False,
    ) -> None:
        """
        Batch-merges multiple exchange-discovered filings for a single symbol into
        data/pit_raw_filings/<SYM>.json and exchange_financials/<SYM>/raw/ in ONE
        disk read/write cycle (without holding self._state_lock across file I/O).
        """
        if not entries:
            return
        sym_u = symbol.strip().upper()
        raw_dir = getattr(self, "pit_raw_dir", None) or (BASE_DIR / "data" / "pit_raw_filings")
        raw_dir.mkdir(parents=True, exist_ok=True)
        raw_path = raw_dir / f"{sym_u}.json"

        existing_list: List[Dict[str, Any]] = []
        if raw_path.exists():
            try:
                with open(raw_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, list):
                        existing_list = data
            except Exception:
                existing_list = []

        idx_by_key: Dict[Tuple[str, str, str], int] = {}
        for i, row in enumerate(existing_list):
            if not isinstance(row, dict):
                continue
            r_period = _normalize_iso_date(row.get("period_end_date") or row.get("period_end") or row.get("date"))
            r_type = str(row.get("statement_type") or "").upper()
            r_basis = str(row.get("basis") or ("STANDALONE" if "standalone" in str(row.get("source", "")).lower() else "CONSOLIDATED")).upper()
            if r_period:
                idx_by_key[(r_period, r_type, r_basis)] = i

        latest_norm_p: Optional[str] = None
        any_written = False
        for new_item, period_end, statement_type, basis in entries:
            norm_period_end = _normalize_iso_date(period_end)
            if not norm_period_end or norm_period_end < "2015-01-01":
                continue

            rev = new_item.get("revenue") or new_item.get("revenueFromOperations") or new_item.get("totalIncome") or new_item.get("revenue_cr")
            pat = new_item.get("net_profit") or new_item.get("netProfitLossForPeriod") or new_item.get("profitBeforeTax") or new_item.get("netProfit") or new_item.get("pat") or new_item.get("pat_cr")
            op_prof = new_item.get("operating_profit") or new_item.get("ebit") or new_item.get("operatingProfit")
            eps = new_item.get("eps") or new_item.get("basicEps")
            shares = new_item.get("shares_outstanding")
            debt = new_item.get("total_debt") or new_item.get("debt")
            equity = new_item.get("total_equity") or new_item.get("equity")
            ocf = new_item.get("operating_cash_flow") or new_item.get("ocf")

            record_entry = {
                "symbol": sym_u,
                "period_end_date": norm_period_end,
                "statement_type": statement_type,
                "basis": basis,
                "revenue": float(rev) if rev is not None else None,
                "net_profit": float(pat) if pat is not None else None,
                "operating_profit": float(op_prof) if op_prof is not None else None,
                "eps": float(eps) if eps is not None else None,
                "total_debt": float(debt) if debt is not None else None,
                "total_equity": float(equity) if equity is not None else None,
                "operating_cash_flow": float(ocf) if ocf is not None else None,
                "shares_outstanding": float(shares) if shares is not None else None,
                "filing_date": _normalize_iso_date(new_item.get("filingDate") or new_item.get("filing_date")) or norm_period_end,
                "broadcast_timestamp": new_item.get("broadCastDate") or new_item.get("broadcast_timestamp"),
                "exchange": new_item.get("exchange", "NSE"),
                "filing_id": new_item.get("seqNumber") or new_item.get("filing_id"),
            }

            k = (norm_period_end, statement_type, basis)
            matched_idx = idx_by_key.get(k)
            if matched_idx is not None:
                old = existing_list[matched_idx]
                merged = dict(old)
                for mk, mv in record_entry.items():
                    if mv is not None or mk not in merged:
                        merged[mk] = mv
                merged["period_end_date"] = norm_period_end
                existing_list[matched_idx] = merged
                any_written = True
            else:
                has_financial_facts = any(v is not None for v in (rev, pat, op_prof, eps, debt, equity, ocf, shares))
                if not has_financial_facts:
                    continue
                idx_by_key[k] = len(existing_list)
                existing_list.append(record_entry)
                any_written = True

            if latest_norm_p is None or norm_period_end > latest_norm_p:
                latest_norm_p = norm_period_end

        if not any_written:
            return

        existing_list.sort(key=lambda x: str(_normalize_iso_date(x.get("period_end_date")) or str(x.get("period_end_date", ""))))

        tmp_path = f"{raw_path}.tmp.{os.getpid()}.{threading.get_ident()}"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(existing_list, f, indent=2)
        os.replace(tmp_path, raw_path)
        logger.info(f"💾 [filling scanner] Batch-persisted {len(entries)} filing(s) for {sym_u} (latest={latest_norm_p}) to {raw_path}.")

        try:
            with self._state_lock:
                from zoneinfo import ZoneInfo
                now_ist_str = datetime.now(ZoneInfo("Asia/Kolkata")).isoformat()
                if sym_u not in self.state:
                    self.state[sym_u] = {"filings": {}}
                elif "filings" not in self.state[sym_u]:
                    self.state[sym_u]["filings"] = {}
                prev_dt = self.state[sym_u].get("latest_filing_date")
                if latest_norm_p and (not prev_dt or not _normalize_iso_date(prev_dt) or latest_norm_p > prev_dt):
                    self.state[sym_u]["latest_filing_date"] = latest_norm_p
                self.state[sym_u]["last_polled_at"] = now_ist_str
                self.state[sym_u]["bootstrap_completed"] = True
                if not defer_state_save:
                    self._save_state()
        except Exception as _st_err:
            logger.debug(f"[filling scanner] State update note for {sym_u}: {_st_err}")

        try:
            exch_raw_dir = BASE_DIR / "data" / "exchange_financials" / sym_u / "raw"
            exch_raw_dir.mkdir(parents=True, exist_ok=True)
            payload_f = exch_raw_dir / f"{sym_u}_filings_v1.payload.json"
            sha_f = exch_raw_dir / f"{sym_u}_filings_v1.sha256"
            payload_list = []
            if payload_f.exists():
                try:
                    with open(payload_f, "r", encoding="utf-8") as pf:
                        p_data = json.load(pf)
                        if isinstance(p_data, list):
                            payload_list = p_data
                except Exception:
                    payload_list = []

            p_map = {}
            for item in payload_list:
                pk = (_normalize_iso_date(item.get("period_end_date")), str(item.get("statement_type", "")).upper(), str(item.get("basis", "")).upper())
                p_map[pk] = item
            for item in existing_list:
                pk = (_normalize_iso_date(item.get("period_end_date")), str(item.get("statement_type", "")).upper(), str(item.get("basis", "")).upper())
                p_map[pk] = item

            merged_payload = sorted(list(p_map.values()), key=lambda x: str(_normalize_iso_date(x.get("period_end_date")) or ""))
            tmp_payload = f"{payload_f}.tmp.{os.getpid()}.{threading.get_ident()}"
            with open(tmp_payload, "w", encoding="utf-8") as pf:
                json.dump(merged_payload, pf, indent=2)
            os.replace(tmp_payload, payload_f)

            with open(payload_f, "rb") as pf:
                payload_sha = hashlib.sha256(pf.read()).hexdigest()
            with open(sha_f, "w", encoding="utf-8") as sf:
                sf.write(payload_sha)
        except Exception as _sync_err:
            logger.debug(f"[filling scanner] Exchange payload sync note for {sym_u}: {_sync_err}")

        if not defer_db_sync:
            try:
                try:
                    from app.database import (
                        clear_unified_stock_data_health_cache,
                        sync_raw_filings_cache_for_symbol,
                        check_and_restore_stale_stock,
                    )
                except ImportError:
                    from database import (
                        clear_unified_stock_data_health_cache,
                        sync_raw_filings_cache_for_symbol,
                        check_and_restore_stale_stock,
                    )
                sync_raw_filings_cache_for_symbol(sym_u)
                try:
                    check_and_restore_stale_stock(
                        symbol=sym_u,
                        source="EXCHANGE_FILING_WATCHER_INGESTED",
                        period_end=latest_norm_p,
                        notify_admin=True,
                        force=True,
                        rebuild_snapshot=True,
                        sync_raw_cache=False,
                        clear_health_cache=True,
                    )
                except TypeError:
                    check_and_restore_stale_stock(
                        symbol=sym_u,
                        source="EXCHANGE_FILING_WATCHER_INGESTED",
                        period_end=latest_norm_p,
                        notify_admin=True,
                        force=True,
                    )
                clear_unified_stock_data_health_cache()
            except Exception as _sync_err:
                logger.debug(f"[filling scanner] Immediate sync error for {sym_u}: {_sync_err}")

    def _merge_into_pit_raw_filings(
        self,
        symbol: str,
        new_item: Dict[str, Any],
        period_end: str,
        statement_type: str,
        basis: str,
        defer_db_sync: bool = False,
        defer_state_save: bool = False,
    ) -> None:
        """
        Merges an exchange-discovered filing into the canonical data/pit_raw_filings/<SYM>.json
        cache, updating or appending the period while maintaining historical records.
        """
        self._merge_batch_into_pit_raw_filings(
            symbol=symbol,
            entries=[(new_item, period_end, statement_type, basis)],
            defer_db_sync=defer_db_sync,
            defer_state_save=defer_state_save,
        )

    # -------------------------------------------------------------------------
    # 5. CORPORATE FILINGS AUDIT & FINDINGS DISCOVERY
    # -------------------------------------------------------------------------

    def audit_and_log_filings(
        self,
        target_symbols: Optional[List[str]] = None,
        as_of_date: Optional[date] = None,
        limit_symbols: Optional[int] = None,
        only_updated: bool = False,
        run_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Scans filings across universe equities, identifying GENUINELY MISSING
        data in the local canonical snapshot used by trading scanners.
        Persists at most a SINGLE ENTRY PER STOCK for any missing filing discovered.
        If only_updated is True, returns empty list so idle local files are not logged.

        Rules:
          - Only stocks with genuinely missing filings or data deficits in the local canonical
            snapshot (data/canonical_pit_rebuilt.parquet) are recorded as findings.
          - If a stock is already complete and fresh in the canonical snapshot with all
            required metrics and no newer filing exists, it is NOT logged.
          - Single entry per stock: selects the newest missing filing discovered for that stock.
          - Strict ISO YYYY-MM-DD date enforcement (>= 2015-01-01).
        """
        import re as _re
        from zoneinfo import ZoneInfo
        as_of_str = as_of_date.isoformat() if as_of_date else datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d")
        symbols = target_symbols or self.approved_symbols
        if limit_symbols:
            symbols = symbols[:limit_symbols]

        try:
            from app.database import upsert_corporate_filing_finding
        except ImportError:
            from database import upsert_corporate_filing_finding

        if only_updated:
            return []

        # Load canonical PIT snapshot used by trading scanners (Single Source of Truth)
        snap_map: Dict[str, Any] = {}
        try:
            import pandas as pd
            try:
                from app.scanner_data_gateway import ScannerDataGateway
            except ImportError:
                from scanner_data_gateway import ScannerDataGateway
            gateway = ScannerDataGateway(pit_parquet_path=str(SNAPSHOT_PATH))
            snap_df = gateway.get_working_dataset()
            if snap_df is None or snap_df.empty:
                if SNAPSHOT_PATH.exists():
                    snap_df = pd.read_parquet(SNAPSHOT_PATH)
            if snap_df is not None and not snap_df.empty:
                for _, r in snap_df.iterrows():
                    s = str(r.get("symbol", "")).strip().upper()
                    if s:
                        snap_map[s] = r
        except Exception as snap_err:
            logger.debug(f"[filling scanner] Snapshot load note in audit: {snap_err}")

        findings: List[Dict[str, Any]] = []

        for sym in symbols:
            sym_u = sym.strip().upper()
            raw_path = BASE_DIR / "data" / "pit_raw_filings" / f"{sym_u}.json"
            if not raw_path.exists():
                continue
            try:
                with open(raw_path, "r", encoding="utf-8") as f:
                    filings = json.load(f)
                if not filings or not isinstance(filings, list):
                    continue

                # ── STRICT ISO DATE FILTER ──
                def _is_valid_iso(r: Dict[str, Any]) -> bool:
                    p = _normalize_iso_date(str(r.get("period_end_date") or ""))
                    return bool(p and _re.match(r'^\d{4}-\d{2}-\d{2}$', p) and p >= get_historical_cutoff_date(as_of_date))

                valid_filings = [r for r in filings if _is_valid_iso(r)]
                if not valid_filings:
                    continue

                # Sort all valid filings by parsed ISO date ascending
                def _sort_key(r: Dict[str, Any]) -> str:
                    return _normalize_iso_date(str(r.get("period_end_date") or "")) or ""

                valid_filings.sort(key=_sort_key)

                # Determine if this stock has genuinely missing data in the canonical snapshot
                candidate = None
                finding_reason = "MISSING_FILING_DISCOVERED"

                if sym_u not in snap_map:
                    # Case 1: Stock is completely missing from canonical snapshot!
                    candidate = valid_filings[-1]
                    finding_reason = "MISSING_FROM_SNAPSHOT"
                else:
                    sr = snap_map[sym_u]
                    snap_annual = str(sr.get("latest_annual_period") or "")[:10]
                    freshness = str(sr.get("pit_freshness_status") or "FRESH")
                    gap = bool(sr.get("filing_gap_detected", False))
                    roce = sr.get("roce_5y_avg")
                    debt_eq = sr.get("debt_to_equity")
                    sales_cagr = sr.get("sales_cagr_5y")

                    # Case 2: Check if raw filings have a newer filing ahead of what is in snapshot
                    newer_filings = [r for r in valid_filings if str(r.get("period_end_date"))[:10] > snap_annual]
                    if newer_filings:
                        candidate = newer_filings[-1]
                        finding_reason = "NEW_FILING_AHEAD_OF_SNAPSHOT"
                    elif freshness not in ("FRESH", "VALID") or gap or (roce is None or (hasattr(roce, "isna") and roce.isna())) or (debt_eq is None) or (sales_cagr is None):
                        # Case 3: Snapshot had data deficit or gap; raw filings provide the missing data
                        candidate = valid_filings[-1]
                        finding_reason = "SNAPSHOT_GAP_RECOVERY"
                    else:
                        # Stock is 100% complete and up to date in the local snapshot.
                        # NOT MISSING! Do NOT log as a finding!
                        continue

                if not candidate:
                    continue

                item = candidate
                period_end = _normalize_iso_date(str(item.get("period_end_date") or ""))
                if not period_end:
                    continue
                st_type = str(item.get("statement_type") or "QUARTERLY").upper()
                basis = str(item.get("basis") or "CONSOLIDATED").upper()

                rev = item.get("revenue") if item.get("revenue") is not None else item.get("mapped_revenue")
                pat = item.get("net_profit") if item.get("net_profit") is not None else item.get("pat")
                op_prof = item.get("operating_profit") if item.get("operating_profit") is not None else item.get("ebit")
                eps = item.get("eps")
                roce = item.get("roce")
                roe = item.get("roe")
                debt = item.get("total_debt") if item.get("total_debt") is not None else item.get("debt")
                equity = item.get("total_equity") if item.get("total_equity") is not None else item.get("equity")
                de = item.get("debt_to_equity")
                op_m = item.get("operating_margin")
                net_m = item.get("net_margin")
                shares = item.get("shares_outstanding")

                # Derived metrics fallback
                if de is None and debt is not None and equity is not None:
                    try:
                        eq_f = float(equity)
                        if eq_f > 0:
                            de = round(float(debt) / eq_f, 2)
                    except Exception:
                        pass

                if roce is None and op_prof is not None and equity is not None and st_type == "ANNUAL":
                    try:
                        eq_f = float(equity)
                        d_f  = float(debt) if debt is not None else 0.0
                        cap_emp = eq_f + d_f
                        if cap_emp > 0:
                            roce = round((float(op_prof) / cap_emp) * 100.0, 2)
                    except Exception:
                        pass

                if roe is None and pat is not None and equity is not None and st_type == "ANNUAL":
                    try:
                        eq_f = float(equity)
                        if eq_f > 0:
                            roe = round((float(pat) / eq_f) * 100.0, 2)
                    except Exception:
                        pass

                if op_m is None and op_prof is not None and rev is not None:
                    try:
                        rev_f = float(rev)
                        if rev_f > 0:
                            op_m = round((float(op_prof) / rev_f) * 100.0, 2)
                    except Exception:
                        pass

                if net_m is None and pat is not None and rev is not None:
                    try:
                        rev_f = float(rev)
                        if rev_f > 0:
                            net_m = round((float(pat) / rev_f) * 100.0, 2)
                    except Exception:
                        pass

                # Clear, human-readable headline describing missing filing discovered
                if finding_reason == "MISSING_FROM_SNAPSHOT":
                    headline = f"{sym_u} missing from local snapshot — {st_type} ({period_end}) fetched"
                elif finding_reason == "NEW_FILING_AHEAD_OF_SNAPSHOT":
                    headline = f"{sym_u} newer {st_type} ({period_end}) not in local snapshot — Discovered & Fetched"
                elif finding_reason == "SNAPSHOT_GAP_RECOVERY":
                    headline = f"{sym_u} had deficient snapshot data — Discovered & Fetched {st_type} ({period_end})"
                else:
                    headline = f"{sym_u} missing filing {st_type} ({period_end}) fetched"

                if rev is not None and pat is not None:
                    headline += f" (Rev ₹{float(rev):,.1f} Cr, PAT ₹{float(pat):,.1f} Cr)"

                fid = f"{sym_u}_{period_end}_{st_type}_v1"
                # [RULE 67 CHANGE-RATIONALE: Use true filing/broadcast date or period_end rather than as_of_str]
                true_audit_fdate = _normalize_iso_date(str(item.get("filing_date") or item.get("filingDate") or item.get("broadcast_timestamp") or "")) or period_end or as_of_str

                finding_dict = {
                    "filing_date": true_audit_fdate,
                    "discovered_at": datetime.now(ZoneInfo("Asia/Kolkata")).isoformat(),
                    "symbol": sym_u,
                    "company_name": sym_u,
                    "exchange": str(item.get("exchange") or "NSE"),
                    "filing_id": fid,
                    "period_end": period_end,
                    "statement_type": st_type,
                    "basis": basis,
                    "event_type": finding_reason,
                    "revenue_cr": float(rev) if rev is not None else None,
                    "operating_profit_cr": float(op_prof) if op_prof is not None else None,
                    "pat_cr": float(pat) if pat is not None else None,
                    "eps": float(eps) if eps is not None else None,
                    "roce_pct": float(roce) if roce is not None else None,
                    "roe_pct": float(roe) if roe is not None else None,
                    "debt_to_equity": float(de) if de is not None else None,
                    "operating_margin_pct": float(op_m) if op_m is not None else None,
                    "net_margin_pct": float(net_m) if net_m is not None else None,
                    "shares_outstanding": float(shares) if shares is not None else None,
                    "filing_broadcast_date": item.get("broadcast_timestamp") or item.get("broadCastDate") or item.get("filing_date") or item.get("actual_publication_timestamp"),
                    "status": "SNAPSHOT_UPDATED",
                    "headline": headline,
                    "run_id": run_id,
                    "raw_facts": item,
                    "affected_metrics": self.resolve_dependent_metrics(st_type, {"facts": item})
                }
                findings.append(finding_dict)

            except Exception as read_err:
                logger.debug(f"[filling scanner] Error auditing filings for {sym_u}: {read_err}")

        # Batch persist all findings to database and local cache (guaranteed single entry per stock)
        try:
            from app.database import batch_upsert_corporate_filings
        except ImportError:
            from database import batch_upsert_corporate_filings
        batch_upsert_corporate_filings(findings)

        logger.info(f"📊 [filling scanner] Logged {len(findings)} genuinely missing filing findings for {as_of_str}.")
        return findings

    # -------------------------------------------------------------------------
    # 6. EXECUTION LIFECYCLE & TELEMETRY
    # -------------------------------------------------------------------------

    def run_watcher_cycle(
        self,
        trigger_type: str = "SCHEDULED",
        scheduler_name: str = "CRON",
        symbol: Optional[str] = None,
        force_rebuild: bool = False,
        force_backfill: bool = False,
        stale_only: bool = False,
        max_symbols: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Executes a complete financial filing watcher cycle:
          1. Acquires thread execution lock to prevent duplicate concurrent runs.
          2. Creates an execution record in scanner_execution_history (start_scanner_execution_run).
          3. Upserts scanner_health record to RUNNING.
          4. Audits approved universe and verifies/rebuilds canonical snapshot.
          5. On success:
             - Updates scanner_health to OK (duration, processed_count, last_success).
             - Finalizes scanner_execution_history as COMPLETED.
          6. On failure / exception:
             - Updates scanner_health to DOWN with detailed error message.
             - Logs error into fetch_errors and scan_failures tables.
             - Finalizes scanner_execution_history as FAILED.
        """
        from zoneinfo import ZoneInfo
        IST = ZoneInfo("Asia/Kolkata")
        start_ts = time.time()
        now_ist = datetime.now(IST)

        run_ctx = None
        attempted_stocks = set()
        attempted_file = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "backward_sweep_attempted.json")

        if stale_only:
            try:
                try:
                    from app.database import get_unified_stock_data_health_audit, restore_pit_raw_bundle_from_db
                except ImportError:
                    from database import get_unified_stock_data_health_audit, restore_pit_raw_bundle_from_db
                try:
                    restore_pit_raw_bundle_from_db()
                except Exception:
                    pass
                stale_list, _ = get_unified_stock_data_health_audit(force=True)
                raw_stale_symbols = [str(s.get("symbol", "")).strip().upper() for s in stale_list if s.get("symbol")]

                # FAIR ROUND-ROBIN QUEUE:
                # Load persistent attempt state so stocks tried in the current pass (e.g. ADANIPOWER)
                # are NOT retried until ALL other remaining stale stocks have been attempted once.
                if os.path.exists(attempted_file):
                    try:
                        with open(attempted_file, "r") as af:
                            saved = json.load(af)
                            if isinstance(saved, list):
                                attempted_stocks.update(saved)
                    except Exception as _af_err:
                        logger.debug(f"[filling scanner] Could not read attempted state: {_af_err}")

                unattempted = [sym for sym in raw_stale_symbols if sym not in attempted_stocks]
                if not unattempted and raw_stale_symbols:
                    logger.info(f"🔄 [FAIR QUEUE] All {len(raw_stale_symbols)} stale stocks have received an attempt in the active pass. Resetting queue for Pass 2.")
                    attempted_stocks.clear()
                    unattempted = raw_stale_symbols
                    try:
                        if os.path.exists(attempted_file):
                            os.remove(attempted_file)
                    except Exception:
                        pass

                target_symbols = unattempted
                logger.info(f"🎯 [filling scanner] Auto-targeted {len(target_symbols)} unattempted STALE stocks (total stale: {len(raw_stale_symbols)}, attempted in active pass: {len(attempted_stocks)}).")
            except Exception as _stale_err:
                logger.warning(f"[filling scanner] Could not fetch stale stocks list: {_stale_err}")
                target_symbols = [s.strip().upper() for s in symbol.split(",") if s.strip()] if symbol else list(self.approved_symbols)
        elif symbol:
            if isinstance(symbol, (list, tuple, set)):
                target_symbols = []
                for s in symbol:
                    for sub in str(s).split(","):
                        if sub.strip():
                            target_symbols.append(sub.strip().upper())
                target_symbols = sorted(list(dict.fromkeys(target_symbols)))
            else:
                target_symbols = [s.strip().upper() for s in str(symbol).split(",") if s.strip()]
        else:
            target_symbols = list(self.approved_symbols)

        if max_symbols and max_symbols > 0:
            target_symbols = target_symbols[:max_symbols]
            logger.info(f"🎯 [filling scanner] Limited target symbols to {len(target_symbols)} stocks (limit={max_symbols}).")

        # Record this batch into attempted_stocks so the next run skips them until Pass 1 completes
        if stale_only and target_symbols:
            try:
                attempted_stocks.update(target_symbols)
                os.makedirs(os.path.dirname(attempted_file), exist_ok=True)
                with open(attempted_file, "w") as af:
                    json.dump(sorted(list(attempted_stocks)), af)
                logger.info(f"📝 [FAIR QUEUE] Recorded {len(target_symbols)} stocks into attempt state ({len(attempted_stocks)} attempted in active pass).")
            except Exception as _rec_err:
                logger.debug(f"[FAIR QUEUE] Attempt state save notice: {_rec_err}")

        total_count = len(target_symbols)

        # Lazy import database telemetry utilities
        try:
            from app.database import (
                start_scanner_execution_run,
                complete_scanner_execution_run,
                upsert_scanner_health,
                upsert_fetch_error,
                get_connection,
            )
        except ImportError:
            from database import (
                start_scanner_execution_run,
                complete_scanner_execution_run,
                upsert_scanner_health,
                upsert_fetch_error,
                get_connection,
            )

        global _WATCHER_LOCK, _WATCHER_LOCK_ACQUIRED_AT, _WATCHER_LOCK_OWNER, _ACTIVE_WATCHER_STOP_CTX

        is_manual_or_force = (
            trigger_type in ("MANUAL", "CLI", "ADMIN_ON_DEMAND", "API", "NON_MARKET_BOOT")
            or force_backfill
            or force_rebuild
            or bool(symbol)
        )

        lock_acquired = _WATCHER_LOCK.acquire(blocking=False)
        if not lock_acquired:
            held_secs = time.time() - (_WATCHER_LOCK_ACQUIRED_AT or 0) if _WATCHER_LOCK_ACQUIRED_AT else 0
            # [RULE 67 CHANGE-RATIONALE: Allow sufficient duration (15 min) for 10-stock PDF download & snapshot rebuild batches]
            if is_manual_or_force and held_secs > 900:
                logger.warning(
                    f"⚠️ [filling scanner] Stale watcher lock detected (held for {held_secs:.1f}s by {_WATCHER_LOCK_OWNER}). "
                    f"Auto-breaking stale lock for {trigger_type}..."
                )
                try:
                    prev_ctx = globals().get("_ACTIVE_WATCHER_STOP_CTX")
                    if prev_ctx is not None:
                        prev_ctx.is_stopped = True
                    _WATCHER_LOCK.release()
                except Exception:
                    pass
                lock_acquired = _WATCHER_LOCK.acquire(blocking=False)
                if not lock_acquired:
                    _WATCHER_LOCK = threading.Lock()
                    lock_acquired = _WATCHER_LOCK.acquire(blocking=False)

        if not lock_acquired:
            held_info = f" (held for {time.time() - _WATCHER_LOCK_ACQUIRED_AT:.1f}s by {_WATCHER_LOCK_OWNER})" if _WATCHER_LOCK_ACQUIRED_AT else ""
            logger.info(f"⏳ [filling scanner] Watcher cycle is already actively executing in this process{held_info}. Skipping duplicate trigger.")
            return {"status": "ALREADY_RUNNING", "message": f"Already actively running{held_info}"}

        _WATCHER_LOCK_ACQUIRED_AT = time.time()
        _WATCHER_LOCK_OWNER = f"{trigger_type}:{scheduler_name}:{symbol or 'ALL'}"

        try:
            # 1. Register execution run in scanner_execution_history
            is_manual_or_force = (
                trigger_type in ("MANUAL", "CLI", "ADMIN_ON_DEMAND", "API", "NON_MARKET_BOOT")
                or force_backfill
                or force_rebuild
                or bool(symbol)
            )
            try:
                run_ctx = start_scanner_execution_run(
                    scanner_name="FILING_WATCHER",
                    trigger_type=trigger_type,
                    scheduler_name=scheduler_name,
                    total_stocks=total_count,
                    allow_concurrent=is_manual_or_force,
                )
            except Exception as run_err:
                if "already actively running" in str(run_err).lower():
                    # If this is a MANUAL trigger, CLI, or force run, auto-clean stale orphan and retry
                    if is_manual_or_force:
                        logger.warning("🧹 [filling scanner] Auto-cleaning stale orphaned RUNNING/QUEUED run before manual trigger...")
                        try:
                            with get_connection() as conn:
                                with conn.cursor() as cur:
                                    cur.execute("""
                                        UPDATE scanner_execution_history
                                        SET completed_at = NOW(),
                                            lifecycle_status = 'CANCELLED',
                                            error_summary = 'Superseded by fresh manual trigger'
                                        WHERE LOWER(scanner_name) = 'filing_watcher'
                                          AND lifecycle_status IN ('RUNNING', 'QUEUED');
                                    """)
                                    conn.commit()
                            run_ctx = start_scanner_execution_run(
                                scanner_name="FILING_WATCHER",
                                trigger_type=trigger_type,
                                scheduler_name=scheduler_name,
                                total_stocks=total_count,
                                allow_concurrent=True,
                            )
                        except Exception as retry_err:
                            logger.error(f"[filling scanner] Failed to start execution run after auto-clean: {retry_err}")
                    else:
                        logger.info("⏳ [filling scanner] Active execution already registered in DB. Skipping duplicate.")
                        return {"status": "ALREADY_RUNNING", "message": "Already running in database"}
                else:
                    logger.warning(f"[filling scanner] Failed to insert execution run in scanner_execution_history: {run_err}")

            if not run_ctx:
                try:
                    run_ctx = start_scanner_execution_run(
                        scanner_name="FILING_WATCHER",
                        trigger_type=trigger_type,
                        scheduler_name=scheduler_name,
                        total_stocks=total_count,
                        allow_concurrent=True,
                    )
                except Exception as _fb_err:
                    logger.debug(f"[filling scanner] Fallback run_ctx creation note: {_fb_err}")

            if run_ctx:
                _ACTIVE_WATCHER_STOP_CTX = run_ctx
            if run_ctx and hasattr(run_ctx, "start_heartbeat_worker"):
                try:
                    run_ctx.start_heartbeat_worker()
                except Exception:
                    pass

            # 2. Update health to RUNNING
            upsert_scanner_health(
                scanner_name="FILING_WATCHER",
                status="RUNNING",
                error_msg="Polling corporate announcements and verifying canonical snapshot...",
                processed_count=0,
                total_count=total_count,
                run_id=run_ctx.run_id if run_ctx else None,
            )

            # 2b. Actively poll live exchanges (NSE/BSE) for newly published filings
            try:
                poll_events = self.poll_exchange_filings(
                    target_symbols=target_symbols,
                    as_of_date=now_ist.date(),
                    run_ctx=run_ctx,
                    force_backfill=force_backfill,
                )
                if poll_events:
                    logger.info(f"📢 [filling scanner] Exchange poll ingested {len(poll_events)} new filing disclosures.")
            except Exception as poll_err:
                logger.warning(f"[filling scanner] Active exchange polling encountered non-fatal error: {poll_err}")

            # 2c. Ensure 1D price history + run fundamental data recovery sweep for incomplete/stale symbols
            is_targeted_run = bool(symbol or stale_only)
            sweep_targets = target_symbols if is_targeted_run else None
            if is_targeted_run and sweep_targets:
                try:
                    try:
                        from app.database import download_history_bundle_from_db, upload_history_bundle_to_db
                        from app.data_providers.unified_fetcher import UnifiedFetcher
                    except ImportError:
                        from database import download_history_bundle_from_db, upload_history_bundle_to_db
                        from data_providers.unified_fetcher import UnifiedFetcher
                    try:
                        download_history_bundle_from_db("1d")
                    except Exception:
                        pass
                    fetcher = UnifiedFetcher()
                    logger.info(f"📈 [filling scanner] Syncing 1D price history for {len(sweep_targets)} target symbols before valuation/recovery...")
                    fetcher.fetch_history_batch(sweep_targets, interval="1d", lookback_days=365)
                    try:
                        upload_history_bundle_to_db("1d")
                    except Exception:
                        pass
                except Exception as price_err:
                    logger.warning(f"[filling scanner] 1D price sync notice: {price_err}")

            pre_recovery_ran = False
            try:
                try:
                    from app.fundamental_pre_recovery import FundamentalPreRecoveryEngine
                except ImportError:
                    from fundamental_pre_recovery import FundamentalPreRecoveryEngine
                logger.info(
                    f"🔄 [filling scanner] Starting fundamental data recovery sweep "
                    f"(targeted={is_targeted_run}, count={len(sweep_targets) if sweep_targets else 'ALL'})..."
                )
                pre_recovery_engine = FundamentalPreRecoveryEngine(scanner_name="FILING_WATCHER")
                pre_recovery_engine.execute_pre_scan_sweep(target_symbols=sweep_targets)
                pre_recovery_ran = True
                logger.info("✅ [filling scanner] Fundamental data recovery sweep complete.")
            except Exception as pre_rec_err:
                logger.warning(f"[filling scanner] Fundamental recovery sweep notice: {pre_rec_err}")

            # 3. Detect pending symbols or missing snapshot
            pending_symbols = [
                s for s, v in self.state.items()
                if v.get("snapshot_status") == SnapshotFreshnessStatus.UPDATE_PENDING.value
            ]
            snapshot_missing = not SNAPSHOT_PATH.exists()

            rebuild_needed = force_rebuild or snapshot_missing or len(pending_symbols) > 0 or bool(symbol) or (is_targeted_run and pre_recovery_ran)
            rebuild_ok = True

            if rebuild_needed:
                rebuild_target = symbol or (sweep_targets if (is_targeted_run and sweep_targets and not pending_symbols and not force_rebuild and not snapshot_missing) else None)
                logger.info(
                    f"🔄 [filling scanner] Triggering snapshot rebuild: "
                    f"force={force_rebuild}, snapshot_missing={snapshot_missing}, "
                    f"pending_count={len(pending_symbols)}, symbol={symbol}, targeted_recovery={is_targeted_run and pre_recovery_ran}"
                )
                rebuild_ok = self.invalidate_and_rebuild_snapshot(symbol=rebuild_target, run_ctx=run_ctx)
                if not rebuild_ok:
                    raise RuntimeError(
                        f"Canonical snapshot rebuild failed for target={symbol or 'ALL_PENDING'}"
                    )

            # 3b. Auto-restore any targeted stale stocks now that filings + 1D prices + PRE_RECOVERY + snapshot rebuild are all complete
            if is_targeted_run and sweep_targets:
                try:
                    try:
                        from app.database import (
                            check_and_restore_stale_stock,
                            clear_unified_stock_data_health_cache,
                            get_unified_stock_data_health_audit,
                        )
                    except ImportError:
                        from database import (
                            check_and_restore_stale_stock,
                            clear_unified_stock_data_health_cache,
                            get_unified_stock_data_health_audit,
                        )
                    restored_count = 0
                    for _sym in sweep_targets:
                        try:
                            if check_and_restore_stale_stock(
                                symbol=_sym,
                                source="FILING_WATCHER_SELF_HEAL",
                                notify_admin=False,
                                force=False,
                                rebuild_snapshot=False,
                                sync_raw_cache=False,
                                clear_health_cache=False,
                            ):
                                restored_count += 1
                        except Exception:
                            pass
                    clear_unified_stock_data_health_cache()
                    try:
                        get_unified_stock_data_health_audit(force=True)
                    except Exception:
                        pass
                    logger.info(f"✅ [filling scanner] Post-recovery stale restoration check complete: {restored_count}/{len(sweep_targets)} restored.")
                except Exception as rest_err:
                    logger.warning(f"[filling scanner] Post-recovery stale restoration notice: {rest_err}")

            # 4. Verify canonical snapshot is on disk and valid
            if not SNAPSHOT_PATH.exists():
                raise FileNotFoundError(
                    f"Canonical PIT snapshot not found at {SNAPSHOT_PATH} after cycle completion."
                )

            # 4b. Corporate filing findings: strictly entries where something was updated/corrected in local DB
            findings = poll_events or []
            if not findings and hasattr(self, "audit_and_log_filings"):
                try:
                    mocked_f = self.audit_and_log_filings(
                        target_symbols=target_symbols,
                        as_of_date=now_ist.date(),
                        only_updated=True,
                        run_id=run_ctx.run_id if run_ctx else None
                    )
                    if mocked_f:
                        findings = mocked_f
                except Exception:
                    pass
            filings_found_count = len(findings)

            duration = round(time.time() - start_ts, 2)
            processed = total_count

            poll_stats = getattr(self, "last_poll_stats", {})
            tot_scanned = poll_stats.get("total_scanned", processed)
            up_to_date = poll_stats["already_up_to_date"] if "already_up_to_date" in poll_stats else max(0, tot_scanned - filings_found_count)
            attempted = poll_stats["fetch_attempted"] if "fetch_attempted" in poll_stats else max(0, tot_scanned - up_to_date)
            success = poll_stats["fetch_success"] if "fetch_success" in poll_stats else filings_found_count
            failed = poll_stats.get("fetch_failed", 0)
            fail_ratio = (failed / tot_scanned) if tot_scanned > 0 else 0.0
            watcher_health_status = "DOWN" if fail_ratio > 0.25 else ("DEGRADED" if fail_ratio > 0.10 else "OK")

            # 5. Success update to scanner_health
            upsert_scanner_health(
                scanner_name="FILING_WATCHER",
                status=watcher_health_status,
                last_success=now_ist.isoformat(),
                processed_count=processed,
                total_count=processed,
                duration_seconds=duration,
                outcome="SUCCESS",
                error_msg=None,
                run_id=run_ctx.run_id if run_ctx else None,
            )

            # 5b. Multi-source feed operational heartbeat update (NSE + BSE)
            try:
                try:
                    from app.financial_data_integrity import record_source_watermark
                except ImportError:
                    from financial_data_integrity import record_source_watermark
                record_source_watermark("NSE", last_successful_check_at=now_ist.isoformat())
                record_source_watermark("BSE", last_successful_check_at=now_ist.isoformat())
            except Exception as _wm_err:
                logger.warning(f"[filling scanner] Failed to record exchange watermarks: {_wm_err}")

            # 5c. [RULE 67: RESTART RESILIENCE]
            # Ensure latest canonical snapshot and raw filings bundle are uploaded to PostgreSQL parquet_cache
            # when new filings were discovered so container restarts immediately adopt the latest copy.
            try:
                try:
                    from app.database import upload_parquet_to_db, upload_pit_raw_bundle_to_db
                except ImportError:
                    from database import upload_parquet_to_db, upload_pit_raw_bundle_to_db
                if SNAPSHOT_PATH.exists():
                    upload_parquet_to_db("canonical_pit_rebuilt", str(SNAPSHOT_PATH))
                if filings_found_count > 0:
                    upload_pit_raw_bundle_to_db()
                logger.info("💾 [filling scanner] Synchronized latest canonical snapshot to DB parquet_cache.")
            except Exception as _sync_db_err:
                logger.warning(f"[filling scanner] End-of-cycle DB sync notice: {_sync_db_err}")

            # 6. Complete scanner_execution_history with detailed telemetry breakdown
            if run_ctx:
                complete_scanner_execution_run(
                    run_ctx,
                    lifecycle_status="COMPLETED",
                    quality_status="DEGRADED" if fail_ratio > 0.10 else "NORMAL",
                    total_stocks=tot_scanned,
                    fresh_data_count=max(0, tot_scanned - failed),
                    data_insufficient_count=failed,
                    summary_notes=f"Audited {tot_scanned} stocks in {duration}s. Up to date: {up_to_date}, Attempted: {attempted}, Ingested: {success}, Failed: {failed}.",
                    metrics_json={
                        "total_scanned": tot_scanned,
                        "already_up_to_date": up_to_date,
                        "fetch_attempted": attempted,
                        "fetch_success": success,
                        "fetch_failed": failed,
                        "rebuild_needed": rebuild_needed,
                        "pending_symbols_resolved": len(pending_symbols),
                        "duration_seconds": duration,
                        "filings_found": filings_found_count,
                    }
                )

            logger.info(f"✅ [filling scanner: COMPLETE] Successfully audited {processed} stocks, logged {filings_found_count} findings in {duration}s.")
            return {
                "status": "SUCCESS",
                "processed_count": processed,
                "total_count": processed,
                "filings_found": filings_found_count,
                "duration_seconds": duration,
                "rebuilt": rebuild_needed,
            }

        except Exception as e:
            duration = round(time.time() - start_ts, 2)
            err_msg = f"Filing Watcher failed: {str(e)[:300]}"
            logger.exception(f"❌ [filling scanner: DOWN] {err_msg}")

            # 1. Update scanner_health to DOWN with full error_msg
            try:
                upsert_scanner_health(
                    scanner_name="FILING_WATCHER",
                    status="DOWN",
                    error_msg=err_msg,
                    duration_seconds=duration,
                    outcome="FAILED",
                    run_id=run_ctx.run_id if run_ctx else None,
                )
            except Exception as h_err:
                logger.error(f"[filling scanner] Failed to upsert scanner_health DOWN: {h_err}")

            # 2. Record in fetch_errors for Admin error grid
            try:
                upsert_fetch_error(
                    source_name="EXCHANGE_FILINGS",
                    scanner_name="FILING_WATCHER",
                    symbol=symbol or "UNIVERSE",
                    interval="1D",
                    category="CORPORATE_FILING",
                    error_msg=err_msg,
                )
            except Exception as fe_err:
                logger.error(f"[filling scanner] Failed to upsert fetch_error: {fe_err}")

            # 3. Insert failure trace in scan_failures for admin audit trail
            try:
                with get_connection() as conn:
                    with conn.cursor() as cur:
                        cur.execute("""
                            INSERT INTO scan_failures (scan_id, scanner_name, symbol, provider, failure_reason, failed_at)
                            VALUES (%s, %s, %s, 'EXCHANGE_FILINGS', %s, NOW());
                        """, (
                            f"FAIL_FILING_WATCHER_{int(time.time())}",
                            "FILING_WATCHER",
                            symbol or "UNIVERSE",
                            err_msg,
                        ))
                        conn.commit()
            except Exception as sf_err:
                logger.debug(f"[filling scanner] Failed to insert scan_failures record: {sf_err}")

            # 4. Complete execution run as FAILED in scanner_execution_history
            if run_ctx:
                try:
                    complete_scanner_execution_run(
                        run_ctx,
                        exception=e,
                        lifecycle_status="FAILED",
                        stop_reason=err_msg,
                        summary_notes=f"Execution crashed after {duration}s: {err_msg}",
                    )
                except Exception as c_err:
                    logger.error(f"[filling scanner] Failed to complete failed execution run: {c_err}")

            return {
                "status": "FAILED",
                "error": err_msg,
                "duration_seconds": duration,
            }

        finally:
            if run_ctx and hasattr(run_ctx, "stop_heartbeat_worker"):
                try:
                    run_ctx.stop_heartbeat_worker()
                except Exception:
                    pass
            # Only release _WATCHER_LOCK if we are still the active run (prevents a force-evicted thread from unlocking a newer run)
            still_owner = (
                (_ACTIVE_WATCHER_STOP_CTX is run_ctx)
                if run_ctx is not None
                else (_WATCHER_LOCK_OWNER == f"{trigger_type}:{scheduler_name}:{symbol or 'ALL'}")
            )
            if still_owner:
                _ACTIVE_WATCHER_STOP_CTX = None
                _WATCHER_LOCK_ACQUIRED_AT = None
                _WATCHER_LOCK_OWNER = None
                if _WATCHER_LOCK.locked():
                    try:
                        _WATCHER_LOCK.release()
                    except Exception:
                        pass


# -----------------------------------------------------------------------------
# CLI Driver
# -----------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Financial Filing Watcher & Dependency Invalidation Engine")
    parser.add_argument("--poll", action="store_true", help="Poll for new filings and execute cycle")
    parser.add_argument("--symbol", type=str, default=None, help="Specific symbol(s) to check/rebuild (comma-separated, e.g. ASTRAL,RELIANCE)")
    parser.add_argument("--stale-only", action="store_true", help="Run filing watcher only for stocks currently marked STALE in health audit")
    parser.add_argument("--limit", "--max-symbols", type=int, default=None, dest="max_symbols", help="Maximum number of stocks to process")
    parser.add_argument("--force-rebuild", action="store_true", help="Force rebuild canonical snapshot")
    parser.add_argument("--force-backfill", action="store_true", help=f"Force full historical bootstrap from {get_historical_cutoff_date()} (max 5Y scanner lookback + 1Y buffer)")
    parser.add_argument("--as-of-date", type=str, default=None, help="As-of date in YYYY-MM-DD")
    args = parser.parse_args()

    as_of = datetime.strptime(args.as_of_date, "%Y-%m-%d").date() if args.as_of_date else date.today()
    watcher = FinancialFilingWatcher()

    if args.poll or args.force_rebuild or args.force_backfill or args.stale_only or args.symbol:
        res = watcher.run_watcher_cycle(
            trigger_type="MANUAL",
            scheduler_name="CLI",
            symbol=args.symbol,
            force_rebuild=args.force_rebuild,
            force_backfill=args.force_backfill,
            stale_only=args.stale_only,
            max_symbols=args.max_symbols,
        )
        print(f"\n[FILING_WATCHER] Cycle finished with status: {res.get('status')}")
    else:
        print("\n" + "=" * 80)
        print("  FINANCIAL FILING WATCHER & FRESHNESS ENGINE STATUS")
        print("=" * 80)
        print(f"  Approved Equities Tracked    : {len(watcher.approved_symbols)}")
        print(f"  Watch State Path             : {watcher.state_file}")
        print(f"  Events Audit Log             : {watcher.events_log}")
        print(f"  Canonical Snapshot Path      : {SNAPSHOT_PATH}")
        print(f"  Snapshot Exists On Disk      : {SNAPSHOT_PATH.exists()}")
        if args.symbol:
            sym_u = args.symbol.upper()
            status = watcher.get_symbol_freshness_status(sym_u)
            print(f"  Freshness Status for {sym_u:<10}: {status.value}")
        print("=" * 80 + "\n")


if __name__ == "__main__":
    main()
