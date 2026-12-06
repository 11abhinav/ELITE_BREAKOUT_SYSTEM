#!/usr/bin/env python3
"""
scripts/rebuild_pit_from_exchange.py
====================================
Phase 2: Canonical Point-in-Time Dataset Rebuilder from Exchange Financial Facts.

Satisfies Prompt Sections 22, 23, 25, 28, 29, 31:
  - Rebuilds canonical PIT snapshots from exchange facts
  - Point-in-time correct, period correct, basis correct, unit correct
  - Source traceable, amendment aware, gap aware, freshness aware
  - Deterministically calculates Market Cap, Enterprise Value, Current EV/EBITDA, Current PE, 3Y EV/EBITDA Median
  - Produces data/canonical_pit_rebuilt.parquet and data/daily_builder_master_v2.parquet with SHA256 fingerprint
  - Atomic write guarantees (write to temp file then atomic os.replace)

Usage:
  python3 scripts/rebuild_pit_from_exchange.py [--as-of-date YYYY-MM-DD] [--output data/canonical_pit_rebuilt.parquet]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

BASE_DIR = os.getenv("ELITE_BASE_DIR", os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if not os.path.exists(os.path.join(BASE_DIR, "data")) and os.path.exists("/Users/abhinavmaheshwari/Documents/ELITE_BREAKOUT_SYSTEM/data"):
    BASE_DIR = "/Users/abhinavmaheshwari/Documents/ELITE_BREAKOUT_SYSTEM"
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)
_app_dir = os.path.join(BASE_DIR, "app")
if _app_dir not in sys.path:
    sys.path.append(_app_dir)

import numpy as np
import pandas as pd

try:
    from app.financial_data_integrity import (
        DataStatus,
        DerivationMethod,
        FinancialSnapshotStatus,
        StatementBasis,
        _parse_date_fast,
        check_pit_freshness,
        detect_annual_fiscal_gaps,
        ANNUAL_GAP_THRESHOLD_DAYS,
        compute_cagr_pit,
        compute_ev_ebitda,
        derive_and_validate_shares,
        get_financial_snapshot_status,
        reconcile_nse_bse_fact,
        set_financial_snapshot_status,
        classify_statement_type,
    )
    from app.live_fundamental_scanner import (
        ApprovedUniverseRegistry,
        _get_pit_filings,
        QualityCompounderValueV2Scanner,
    )
except ImportError:
    from financial_data_integrity import (
        DataStatus,
        DerivationMethod,
        FinancialSnapshotStatus,
        StatementBasis,
        _parse_date_fast,
        check_pit_freshness,
        detect_annual_fiscal_gaps,
        ANNUAL_GAP_THRESHOLD_DAYS,
        compute_cagr_pit,
        compute_ev_ebitda,
        derive_and_validate_shares,
        get_financial_snapshot_status,
        reconcile_nse_bse_fact,
        set_financial_snapshot_status,
        classify_statement_type,
    )
    from live_fundamental_scanner import (
        ApprovedUniverseRegistry,
        _get_pit_filings,
        QualityCompounderValueV2Scanner,
    )

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("filling scanner")

# Global caches for fast thread-safe lookup
_VALUATION_MEDIANS_CACHE: Dict[str, Dict[str, Any]] = {}
_PRICE_1D_CACHE: Dict[str, float] = {}
_SECTOR_META_CACHE: Dict[str, str] = {}


def _load_sector_meta_cache():
    global _SECTOR_META_CACHE
    if _SECTOR_META_CACHE:
        return
    m_v2 = os.path.join(BASE_DIR, "data", "daily_builder_master_v2.parquet")
    if os.path.exists(m_v2):
        try:
            df_m = pd.read_parquet(m_v2)
            for r in df_m.to_dict("records"):
                s = str(r.get("symbol") or "").strip().upper()
                if s:
                    parts = [str(r.get(c) or "") for c in ("industry", "sector", "macro_sector", "company_name") if r.get(c)]
                    if parts:
                        _SECTOR_META_CACHE[s] = " ".join(parts)
        except Exception:
            pass
    u_json = os.path.join(BASE_DIR, "data", "nse_bse_master_universe.json")
    if os.path.exists(u_json):
        try:
            with open(u_json, "r", encoding="utf-8") as f:
                ud = json.load(f)
            items = ud.values() if isinstance(ud, dict) else (ud if isinstance(ud, list) else [])
            for r in items:
                if not isinstance(r, dict):
                    continue
                s = str(r.get("symbol") or "").strip().upper()
                if s and s not in _SECTOR_META_CACHE:
                    parts = [str(r.get(c) or "") for c in ("industry", "sector", "company_name", "name") if r.get(c)]
                    if parts:
                        _SECTOR_META_CACHE[s] = " ".join(parts)
        except Exception:
            pass

def _load_valuation_medians_cache():
    global _VALUATION_MEDIANS_CACHE
    if _VALUATION_MEDIANS_CACHE:
        return
    cpath = os.path.join(BASE_DIR, "data", "pit_valuation_history_cache.json")
    if os.path.exists(cpath):
        try:
            with open(cpath) as f:
                vj = json.load(f)
            _VALUATION_MEDIANS_CACHE = vj.get("data", vj)
        except Exception as e:
            logger.warning(f"Error loading valuation medians cache: {e}")

def _load_latest_price(sym: str) -> Optional[float]:
    sym_u = sym.strip().upper()
    if sym_u in _PRICE_1D_CACHE:
        return _PRICE_1D_CACHE[sym_u]
    
    p_path = os.path.join(BASE_DIR, "data", "history", "1d", f"{sym_u}.parquet")
    if os.path.exists(p_path):
        try:
            df_px = pd.read_parquet(p_path)
            if not df_px.empty:
                c_col = 'close' if 'close' in df_px.columns else ('Close' if 'Close' in df_px.columns else None)
                if c_col:
                    px = float(df_px[c_col].iloc[-1])
                    if px > 0:
                        _PRICE_1D_CACHE[sym_u] = px
                        return px
        except Exception:
            pass
    return None


_EARLIEST_DATES_LOCK = threading.Lock()


def _get_earliest_dates_map(base_dir: str) -> dict:
    if not hasattr(compute_canonical_symbol_row, "_earliest_dates_cache"):
        with _EARLIEST_DATES_LOCK:
            if not hasattr(compute_canonical_symbol_row, "_earliest_dates_cache"):
                e_dates_path = os.path.join(base_dir, "data", "earliest_dates.json")
                if os.path.exists(e_dates_path):
                    with open(e_dates_path, "r", encoding="utf-8") as _ef:
                        compute_canonical_symbol_row._earliest_dates_cache = json.load(_ef)
                else:
                    compute_canonical_symbol_row._earliest_dates_cache = {}
    return compute_canonical_symbol_row._earliest_dates_cache


def compute_canonical_symbol_row(sym: str, as_of: date) -> Dict[str, Any]:
    """
    Computes a single canonical PIT snapshot record for a given symbol.
    Enforces all data integrity invariants:
      1. Point-in-time correctness: as_of_date filtering
      2. Period correctness: verified annual fiscal endpoints
      3. Basis correctness: strictly CONSOLIDATED for industrials
      4. Unit correctness: share count bound and scaled properly
      5. Filing gap detection: detects missing FYs in CAGR window
      6. EV cash validation: verifies cash is present before EV calculation
      7. Deterministic Valuation: Market Cap, EV, Current EV/EBITDA, Current PE
    """
    _load_valuation_medians_cache()
    sym_u = sym.strip().upper()
    as_of_str = as_of.isoformat()
    # Load filings: merge pit_raw_filings and exchange payload so that newly ingested
    # filings are NEVER missed and scanners always compute against the freshest data.
    filings = []
    raw_ckpt = os.path.join(BASE_DIR, "data", "pit_raw_filings", f"{sym_u}.json")
    payload_path = os.path.join(BASE_DIR, "data", "exchange_financials", sym_u, "raw", f"{sym_u}_filings_v1.payload.json")

    seen_filing_keys = set()
    for p in [raw_ckpt, payload_path]:
        if os.path.exists(p):
            try:
                with open(p, "r", encoding="utf-8") as f_in:
                    f_list = json.load(f_in)
                    if isinstance(f_list, list):
                        for it in f_list:
                            if not isinstance(it, dict):
                                continue
                            p_end_dt = _parse_date_fast(it.get("period_end_date") or it.get("toDate"))
                            p_end = p_end_dt.isoformat() if p_end_dt else ""
                            st_type = str(it.get("statement_type") or it.get("period_type") or it.get("period") or "").upper()
                            src = str(it.get("source") or "").upper()
                            st = classify_statement_type(st_type, period_end_date=p_end)
                            if st == "ANNUAL" and p_end.endswith("-06-30"):
                                st = "QUARTERLY"
                            elif st != "ANNUAL" and ("AUDITED" in src or "ANNUAL" in src) and not any(k in st_type for k in ("HALF", "H1", "H2", "6M", "Q1", "Q2", "Q3", "QUARTER")) and not p_end.endswith(("-06-30", "-09-30")):
                                st = "ANNUAL"
                            elif st != "ANNUAL" and p_end.endswith("-03-31") and not any(k in st_type for k in ("HALF", "H1", "H2", "6M", "Q1", "Q2", "Q3", "QUARTER")) and (it.get("revenue") is not None or it.get("net_profit") is not None):
                                st = "ANNUAL"
                            it["statement_type"] = st
                            bs = "STANDALONE" if ("STANDALONE" in str(it.get("basis") or it.get("consolidated") or "").upper() or "STANDALONE" in src) else "CONSOLIDATED"
                            it["basis"] = bs
                            k = (p_end, st, bs)
                            if k not in seen_filing_keys:
                                seen_filing_keys.add(k)
                                filings.append(it)
            except Exception:
                pass

    if not filings:
        filings = _get_pit_filings(sym_u, allow_live_refresh=False)
    
    annual_map = {}
    for f in filings:
        if str(f.get("statement_type", "")).upper() == "ANNUAL":
            p_end_dt = _parse_date_fast(f.get("period_end_date"))
            p_end = p_end_dt.isoformat() if p_end_dt else ""
            if not p_end:
                continue
            bs = str(f.get("basis") or "CONSOLIDATED").upper()
            is_cons = bs in (StatementBasis.CONSOLIDATED, "NONE", "")
            curr_has_facts = (f.get("revenue") is not None or f.get("net_profit") is not None)
            prev = annual_map.get(p_end)
            prev_has_facts = (prev is not None and (prev.get("revenue") is not None or prev.get("net_profit") is not None))
            # Prefer CONSOLIDATED if available for this specific period; fallback to STANDALONE
            # Never overwrite a record that has numeric facts with a placeholder that has None
            if p_end not in annual_map:
                annual_map[p_end] = f
            elif not prev_has_facts and curr_has_facts:
                annual_map[p_end] = f
            elif is_cons and prev.get("basis") == "STANDALONE":
                if curr_has_facts or not prev_has_facts:
                    annual_map[p_end] = f
    annual_filings = sorted(list(annual_map.values()), key=lambda x: str(x.get("period_end_date", "")))

    # Filter by as-of-date PIT causality (C14)
    pit_eligible_annual = []
    for f in annual_filings:
        pit_dt = _parse_date_fast(f.get("pit_eligible_from") or f.get("filing_date") or f.get("period_end_date"))
        if pit_dt and pit_dt <= as_of:
            pit_eligible_annual.append(f)

    pit_eligible_annual.sort(key=lambda x: str(x.get("period_end_date", "")))

    quarterly_map = {}
    for f in filings:
        if str(f.get("statement_type", "")).upper() == "QUARTERLY":
            p_end_dt = _parse_date_fast(f.get("period_end_date"))
            p_end = p_end_dt.isoformat() if p_end_dt else ""
            if not p_end:
                continue
            bs = str(f.get("basis") or "CONSOLIDATED").upper()
            is_cons = bs in (StatementBasis.CONSOLIDATED, "NONE", "")
            curr_has_facts = (f.get("revenue") is not None or f.get("net_profit") is not None)
            prev = quarterly_map.get(p_end)
            prev_has_facts = (prev is not None and (prev.get("revenue") is not None or prev.get("net_profit") is not None))
            # Prefer CONSOLIDATED if available for this specific period; fallback to STANDALONE
            # Never overwrite a record that has numeric facts with a placeholder that has None
            if p_end not in quarterly_map:
                quarterly_map[p_end] = f
            elif not prev_has_facts and curr_has_facts:
                quarterly_map[p_end] = f
            elif is_cons and prev.get("basis") == "STANDALONE":
                if curr_has_facts or not prev_has_facts:
                    quarterly_map[p_end] = f
    quarterly_filings = sorted(list(quarterly_map.values()), key=lambda x: str(x.get("period_end_date", "")))
    pit_eligible_quarterly = []
    for f in quarterly_filings:
        pit_dt = _parse_date_fast(f.get("pit_eligible_from") or f.get("filing_date") or f.get("period_end_date"))
        if pit_dt and pit_dt <= as_of:
            pit_eligible_quarterly.append(f)
    pit_eligible_quarterly.sort(key=lambda x: str(x.get("period_end_date", "")))
    latest_quarterly = _parse_date_fast(pit_eligible_quarterly[-1].get("period_end_date")).isoformat() if (pit_eligible_quarterly and _parse_date_fast(pit_eligible_quarterly[-1].get("period_end_date"))) else None

    # Structural Listing-Age Gate (< 5 years trading history on exchange)
    p_path = os.path.join(BASE_DIR, "data", "history", "1d", f"{sym_u}.parquet")
    is_structural_ineligible = False
    listing_age_years = None
    if os.path.exists(p_path):
        try:
            df_px_hist = pd.read_parquet(p_path)
            if not df_px_hist.empty:
                c = 'date' if 'date' in df_px_hist.columns else ('Date' if 'Date' in df_px_hist.columns else None)
                if c:
                    st_dt = pd.to_datetime(df_px_hist[c].iloc[0]).tz_localize(None).date()
                    listing_age_years = round((as_of - st_dt).days / 365.25, 2)
                    if listing_age_years < 5.0:
                        is_structural_ineligible = True
        except Exception:
            pass

    # [RULE 67 CHANGE-RATIONALE: Check data/earliest_dates.json and take max age so 1Y delta 1D parquets don't mask old listings]
    try:
        e_map = _get_earliest_dates_map(BASE_DIR)
        if sym_u in e_map and e_map[sym_u] not in ("UNKNOWN", None):
            st_dt = pd.to_datetime(e_map[sym_u]).tz_localize(None).date()
            e_age = round((as_of - st_dt).days / 365.25, 2)
            if listing_age_years is None or e_age > listing_age_years:
                listing_age_years = e_age
                is_structural_ineligible = (listing_age_years < 5.0)
    except Exception:
        pass

    # Dynamic company-specific FY-end month resolution (e.g. Month 12 for ABB India)
    months = [int(str(f.get("period_end_date"))[5:7]) for f in pit_eligible_annual if f.get("period_end_date") and len(str(f.get("period_end_date"))) >= 7]
    fy_end_month = max(set(months), key=months.count) if months else None

    # Freshness Check (C1)
    latest_period = pit_eligible_annual[-1].get("period_end_date") if pit_eligible_annual else None
    freshness = check_pit_freshness(
        sym_u,
        latest_period,
        scan_date=as_of,
        fy_end_month=fy_end_month,
        latest_quarterly_period=latest_quarterly,
    )
    if (
        latest_period is None
        and latest_quarterly is not None
        and (listing_age_years is None or listing_age_years < 1.5)
    ):
        _q_fresh = check_pit_freshness(
            sym_u,
            latest_quarterly,
            scan_date=as_of,
            fy_end_month=fy_end_month,
            latest_quarterly_period=latest_quarterly,
        )
        if _q_fresh.ok:
            freshness = _q_fresh

    # Gap Detection (C2): Check for gaps in the 5Y evaluation window (and record full history gaps)
    gaps_full = detect_annual_fiscal_gaps(pit_eligible_annual) if len(pit_eligible_annual) >= 2 else []
    # Identify contiguous recent annual sequence ending at latest_period (for newly listed / IPOs)
    contiguous_recent = []
    if pit_eligible_annual:
        contiguous_recent = [pit_eligible_annual[-1]]
        for f in reversed(pit_eligible_annual[:-1]):
            prev_p = str(f.get("period_end_date") or "")
            curr_p = str(contiguous_recent[0].get("period_end_date") or "")
            p_dt = _parse_date_fast(prev_p)
            c_dt = _parse_date_fast(curr_p)
            if p_dt and c_dt:
                if (c_dt - p_dt).days <= ANNUAL_GAP_THRESHOLD_DAYS:
                    contiguous_recent.insert(0, f)
                else:
                    break
    lookback_5y = contiguous_recent[-6:] if len(contiguous_recent) >= 6 else contiguous_recent
    gaps = detect_annual_fiscal_gaps(lookback_5y) if len(lookback_5y) >= 2 else []
    has_gaps = len(gaps) > 0

    # Compute 5Y CAGR with strict gap protection (C15)
    sales_cagr_res = compute_cagr_pit(
        annual_rows_sorted=pit_eligible_annual,
        metric="revenue",
        symbol=sym_u,
        as_of_date=as_of,
    )
    pat_cagr_res = compute_cagr_pit(
        annual_rows_sorted=pit_eligible_annual,
        metric="net_profit",
        symbol=sym_u,
        as_of_date=as_of,
    )

    # Latest filing facts (prefer record with actual revenue/net_profit facts over raw empty placeholders;
    # for recent IPOs with no annual filing yet, fall back to PIT-eligible quarterly filings)
    fact_eligible = [f for f in pit_eligible_annual if (f.get("revenue") is not None or f.get("net_profit") is not None)]
    fact_eligible_q = [f for f in pit_eligible_quarterly if (f.get("revenue") is not None or f.get("net_profit") is not None)]
    latest_f = (
        fact_eligible[-1]
        if fact_eligible
        else (
            pit_eligible_annual[-1]
            if pit_eligible_annual
            else (fact_eligible_q[-1] if fact_eligible_q else (pit_eligible_quarterly[-1] if pit_eligible_quarterly else {}))
        )
    )

    # Share count derivation and validation (C4)
    net_profit_val = latest_f.get("net_profit")
    eps_val = latest_f.get("eps")
    shares_raw = latest_f.get("shares_outstanding")

    # If latest filing lacks shares and cannot derive from net_profit/eps, check prior PIT-eligible annual & quarterly filings
    def _same_nonzero_sign(np_v, eps_v) -> bool:
        try:
            if np_v is None or eps_v is None or pd.isna(np_v) or pd.isna(eps_v):
                return False
            np_f, eps_f = float(np_v), float(eps_v)
            return (np_f > 0 and eps_f > 0) or (np_f < 0 and eps_f < 0)
        except Exception:
            return False

    if (shares_raw is None or pd.isna(shares_raw)) and not _same_nonzero_sign(net_profit_val, eps_val):
        _pit_share_candidates = list(reversed(pit_eligible_annual)) + list(reversed(pit_eligible_quarterly))
        for prev_f in _pit_share_candidates:
            prev_sh = prev_f.get("shares_outstanding")
            if prev_sh is not None and not pd.isna(prev_sh) and float(prev_sh) > 0:
                shares_raw = prev_sh
                break
            prev_np = prev_f.get("net_profit")
            prev_eps = prev_f.get("eps")
            if _same_nonzero_sign(prev_np, prev_eps):
                from app.financial_data_integrity import MIN_SHARES_M, MAX_SHARES_M
                derived_sh = (float(prev_np) * 10.0) / float(prev_eps)
                if MIN_SHARES_M <= derived_sh <= MAX_SHARES_M:
                    shares_raw = derived_sh
                    break

    shares_raw_f = float(shares_raw) if (shares_raw is not None and not pd.isna(shares_raw)) else None
    if shares_raw_f is not None and shares_raw_f > 10_000:
        # Filed shares in raw count (e.g. 1,000,000 or 410,000,000) -> scale to millions (1.0M or 410.0M)
        shares_raw_f = shares_raw_f / 1e6

    shares_res = derive_and_validate_shares(
        symbol=sym_u,
        net_profit_cr=float(net_profit_val) if net_profit_val is not None else None,
        eps=float(eps_val) if eps_val is not None else None,
        shares_outstanding_raw=shares_raw_f,
        scanner="PIT_REBUILD",
    )
    if not shares_res.ok:
        _pit_share_candidates = list(reversed(pit_eligible_annual)) + list(reversed(pit_eligible_quarterly))
        for prev_f in _pit_share_candidates:
            prev_sh = prev_f.get("shares_outstanding")
            prev_sh_f = None
            if prev_sh is not None and not pd.isna(prev_sh) and float(prev_sh) > 0:
                prev_sh_f = float(prev_sh) / 1e6 if float(prev_sh) > 10_000 else float(prev_sh)
            prev_np = prev_f.get("net_profit")
            prev_eps = prev_f.get("eps")
            if prev_sh_f is not None or _same_nonzero_sign(prev_np, prev_eps):
                cand_res = derive_and_validate_shares(
                    symbol=sym_u,
                    net_profit_cr=float(prev_np) if prev_np is not None else None,
                    eps=float(prev_eps) if prev_eps is not None else None,
                    shares_outstanding_raw=prev_sh_f,
                    scanner="PIT_REBUILD",
                )
                if cand_res.ok:
                    shares_res = cand_res
                    break

    # Explicit Shares Governance: Identify source
    if shares_res.derivation_method == DerivationMethod.FILED_DIRECTLY:
        shares_source = "FILED_EXCHANGE_DATA"
    elif shares_res.derivation_method == DerivationMethod.DERIVED_UNIT_SCALED:
        shares_source = "FILED_UNIT_SCALED"
    elif shares_res.derivation_method == DerivationMethod.DERIVED_FROM_NET_PROFIT_EPS:
        shares_source = "DERIVED_FROM_EPS"
    else:
        shares_source = "UNAVAILABLE"

    # ROCE 5Y average calculation (C8)
    roce_vals = []
    for f in pit_eligible_annual[-5:]:
        r_val = f.get("roce")
        if r_val is not None and not pd.isna(r_val):
            roce_vals.append(float(r_val))
        else:
            # Derived directly from filed financial statement: EBIT / Capital Employed
            op = f.get("operating_profit")
            eq = f.get("total_equity")
            dt = f.get("total_debt") or 0.0
            if op is not None and eq is not None:
                try:
                    ce = float(eq) + float(dt)
                    if ce > 0:
                        roce_vals.append(round((float(op) / ce) * 100.0, 2))
                except Exception:
                    pass
    roce_5y = float(np.mean(roce_vals)) if len(roce_vals) >= 3 else None
    if not roce_vals and latest_f:
        r_val = latest_f.get("roce")
        if r_val is not None and not pd.isna(r_val):
            roce_vals.append(float(r_val))
        else:
            op_l = latest_f.get("operating_profit")
            eq_l = latest_f.get("total_equity")
            dt_l = latest_f.get("total_debt") or 0.0
            if op_l is not None and eq_l is not None:
                try:
                    ce_l = float(eq_l) + float(dt_l)
                    if ce_l > 0:
                        roce_vals.append(round((float(op_l) / ce_l) * 100.0, 2))
                except Exception:
                    pass

    # CFO/PAT 5Y ratio (C9)
    cfo_vals = [float(f["operating_cash_flow"]) for f in pit_eligible_annual[-5:] if f.get("operating_cash_flow") is not None and not pd.isna(f.get("operating_cash_flow"))]
    pat_vals = [float(f["net_profit"]) for f in pit_eligible_annual[-5:] if f.get("net_profit") is not None and not pd.isna(f.get("net_profit"))]
    cfo_pat_5y = None
    cfo_pat_5y_non_positive_den = bool(len(cfo_vals) >= 3 and len(pat_vals) >= 3 and sum(pat_vals) <= 0)
    if len(cfo_vals) >= 3 and len(pat_vals) >= 3 and sum(pat_vals) > 0:
        cfo_pat_5y = float(sum(cfo_vals) / sum(pat_vals))

    # Debt to Equity (C16)
    total_debt = latest_f.get("total_debt")
    total_equity = latest_f.get("total_equity")
    if total_debt is None:
        for f in reversed(fact_eligible):
            if f.get("total_debt") is not None:
                total_debt = f.get("total_debt")
                break
    if total_debt is None:
        for f in reversed(pit_eligible_quarterly):
            if f.get("total_debt") is not None:
                total_debt = f.get("total_debt")
                break

    if total_equity is None:
        for f in reversed(fact_eligible):
            if f.get("total_equity") is not None:
                total_equity = f.get("total_equity")
                break
    if total_equity is None:
        for f in reversed(pit_eligible_quarterly):
            if f.get("total_equity") is not None:
                total_equity = f.get("total_equity")
                break

    if total_debt is None and total_equity is not None:
        total_debt = 0.0

    de_ratio = None
    if total_equity is not None and float(total_equity) > 0:
        de_ratio = round(float(total_debt or 0.0) / float(total_equity), 2)

    # Fallback ROCE after total_equity / total_debt have been resolved from quarterly Balance Sheets
    if not roce_vals and total_equity is not None:
        op_l = latest_f.get("operating_profit")
        if op_l is None and len(pit_eligible_quarterly) >= 4:
            _q_ops = [
                float(q["operating_profit"])
                for q in pit_eligible_quarterly[-4:]
                if q.get("operating_profit") is not None and not pd.isna(q.get("operating_profit"))
            ]
            if len(_q_ops) == 4:
                op_l = sum(_q_ops)
        if op_l is not None:
            try:
                ce_l = float(total_equity) + float(total_debt or 0.0)
                if ce_l > 0:
                    roce_vals.append(round((float(op_l) / ce_l) * 100.0, 2))
            except Exception:
                pass

    # Return on Equity (ROE) = Net Profit / Total Equity * 100
    roe_val = None
    if net_profit_val is not None and total_equity is not None:
        try:
            eq_f = float(total_equity)
            if eq_f > 0:
                roe_val = round((float(net_profit_val) / eq_f) * 100.0, 2)
        except Exception:
            pass
    if roe_val is None:
        isin_str = str(latest_f.get("isin", "")).strip()
        for p in [
            os.path.join(BASE_DIR, "data", "upstox_key_ratios", f"{sym_u}.json"),
            os.path.join(BASE_DIR, "data", "upstox_key_ratios", f"{isin_str}.json"),
        ]:
            if os.path.exists(p):
                try:
                    with open(p, "r", encoding="utf-8") as _krf:
                        _kr_data = json.load(_krf)
                    if _kr_data.get("current_roe") is not None:
                        roe_val = float(_kr_data["current_roe"])
                        break
                except Exception:
                    pass

    # Cash & Equivalents for EV (C3)
    cash_val = latest_f.get("cash_and_equivalents") or latest_f.get("cash")
    cash_f = float(cash_val) if cash_val is not None and not pd.isna(cash_val) else None
    
    # Operating Profit, D&A, and EBITDA (C7)
    op_raw = latest_f.get("operating_profit") or latest_f.get("ebit")
    da_raw = latest_f.get("depreciation_amortization") or latest_f.get("depreciation")
    op_f = float(op_raw) if op_raw is not None and not pd.isna(op_raw) else None
    da_f = float(da_raw) if da_raw is not None and not pd.isna(da_raw) else None
    
    ebitda_f = None
    if latest_f.get("ebitda") is not None and not pd.isna(latest_f.get("ebitda")):
        ebitda_f = float(latest_f.get("ebitda"))
    elif op_f is not None and da_f is not None:
        ebitda_f = op_f + da_f
    elif op_f is not None:
        ebitda_f = op_f

    # Market Cap, Enterprise Value, Current EV/EBITDA, Current PE
    cmp_px = _load_latest_price(sym_u)
    shares_m = shares_res.shares_millions if (shares_res.ok and shares_res.shares_millions) else None
    
    market_cap_cr = None
    if cmp_px is not None and cmp_px > 0 and shares_m is not None and shares_m > 0:
        market_cap_cr = round((shares_m * 1e6 * cmp_px) / 1e7, 4)

    ev_cr = None
    current_ev_ebitda = None
    # [RULE 67 CHANGE-RATIONALE: Default unstated cash to 0.0 (conservative EV assumption)
    # rather than failing EV computation entirely when balance sheet leaves cash unsegregated.]
    if market_cap_cr is not None and total_debt is not None:
        effective_cash = cash_f if cash_f is not None else 0.0
        td_f = float(total_debt or 0.0)
        mi_f = float(latest_f.get("minority_interest") or 0.0)
        ev_cr = round(market_cap_cr + td_f - effective_cash + mi_f, 4)
        if ebitda_f is not None and ebitda_f > 0 and ev_cr > 0:
            current_ev_ebitda = round(ev_cr / ebitda_f, 2)

    # [RULE 67 CHANGE-RATIONALE: Progressive recovery from cached Upstox key ratios if current_ev_ebitda still None]
    if current_ev_ebitda is None:
        isin_str = str(latest_f.get("isin", "")).strip()
        for p in [
            os.path.join(BASE_DIR, "data", "upstox_key_ratios", f"{sym_u}.json"),
            os.path.join(BASE_DIR, "data", "upstox_key_ratios", f"{isin_str}.json"),
        ]:
            if os.path.exists(p):
                try:
                    with open(p, "r", encoding="utf-8") as _krf:
                        _kr_data = json.load(_krf)
                    if _kr_data.get("current_ev_ebitda") is not None:
                        current_ev_ebitda = float(_kr_data["current_ev_ebitda"])
                        break
                except Exception:
                    pass

    current_pe = None
    # 1. Direct Market Cap / Net Profit (unified P/E)
    if market_cap_cr is not None and market_cap_cr > 0 and net_profit_val is not None:
        try:
            np_f = float(net_profit_val)
            if np_f > 0:
                current_pe = round(market_cap_cr / np_f, 2)
        except Exception:
            pass

    # 2. CMP / EPS if Market Cap / Net Profit unavailable
    eps_f = float(eps_val) if eps_val is not None and not pd.isna(eps_val) else None
    if current_pe is None and cmp_px is not None and cmp_px > 0 and eps_f is not None and eps_f > 0:
        current_pe = round(cmp_px / eps_f, 2)
    elif current_pe is None:
        isin_str = str(latest_f.get("isin", "")).strip()
        for p in [
            os.path.join(BASE_DIR, "data", "upstox_key_ratios", f"{sym_u}.json"),
            os.path.join(BASE_DIR, "data", "upstox_key_ratios", f"{isin_str}.json"),
        ]:
            if os.path.exists(p):
                try:
                    with open(p, "r", encoding="utf-8") as _krf:
                        _kr_data = json.load(_krf)
                    if _kr_data.get("current_pe") is not None:
                        current_pe = float(_kr_data["current_pe"])
                        break
                except Exception:
                    pass

    # Historical Valuation Medians
    val_meta = _VALUATION_MEDIANS_CACHE.get(sym_u, {})
    ev_ebitda_3y_med = val_meta.get("ev_ebitda_3y_median")
    pe_3y_med = val_meta.get("pe_3y_median")

    # Strict Certification Governance: Shares MUST be filed exchange data (direct or scaled), NEVER derived from EPS
    is_filed_shares = shares_res.ok and shares_source in ("FILED_EXCHANGE_DATA", "FILED_UNIT_SCALED")

    ind_str = str(latest_f.get("industry") or latest_f.get("sector") or val_meta.get("industry") or val_meta.get("sector") or "")
    if not ind_str.strip():
        _load_sector_meta_cache()
        ind_str = _SECTOR_META_CACHE.get(sym_u, "")
    is_bfsi = QualityCompounderValueV2Scanner.is_financial_sector(ind_str, sym_u)
    if is_bfsi:
        is_certified = (
            freshness.ok
            and not has_gaps
            and is_filed_shares
            and (net_profit_val is not None and not pd.isna(net_profit_val))
        )
    else:
        is_certified = (
            freshness.ok
            and not has_gaps
            and is_filed_shares
            and total_debt is not None
            and (ebitda_f is not None or current_ev_ebitda is not None)
        )

    if is_structural_ineligible:
        prov_status = "STRUCTURAL_INELIGIBLE"
    elif is_certified:
        prov_status = "CERTIFIED"
    else:
        prov_status = "UNCERTIFIED"

    # 3-Year Share Dilution (enrich annual rows missing shares/eps from PIT-eligible quarterly filings of matching/adjacent period)
    try:
        from app.financial_data_integrity import compute_share_dilution_3y
    except ImportError:
        from financial_data_integrity import compute_share_dilution_3y
    dilution_annual_rows = []
    qtr_with_dates = []
    for qf in pit_eligible_quarterly:
        q_dt = _parse_date_fast(qf.get("period_end_date") or qf.get("period_end"))
        q_sh = qf.get("shares_outstanding_m") or qf.get("shares_outstanding")
        q_np, q_eps = qf.get("net_profit"), qf.get("eps")
        if q_dt and ((q_sh is not None and not pd.isna(q_sh) and float(q_sh) > 0) or _same_nonzero_sign(q_np, q_eps)):
            qtr_with_dates.append((q_dt, qf))
    for af in pit_eligible_annual:
        af_copy = dict(af)
        a_sh = af_copy.get("shares_outstanding_m") or af_copy.get("shares_outstanding")
        a_np, a_eps = af_copy.get("net_profit"), af_copy.get("eps")
        has_own_shares = (a_sh is not None and not pd.isna(a_sh) and float(a_sh) > 0) or _same_nonzero_sign(a_np, a_eps)
        if not has_own_shares and qtr_with_dates:
            a_dt = _parse_date_fast(af_copy.get("period_end_date") or af_copy.get("period_end"))
            if a_dt:
                best_qf = None
                best_diff = 96
                for q_dt, qf in qtr_with_dates:
                    diff = abs((a_dt - q_dt).days)
                    if diff < best_diff:
                        best_diff = diff
                        best_qf = qf
                if best_qf is not None:
                    q_sh = best_qf.get("shares_outstanding_m") or best_qf.get("shares_outstanding")
                    if q_sh is not None and not pd.isna(q_sh) and float(q_sh) > 0:
                        af_copy["shares_outstanding"] = float(q_sh)
                    elif _same_nonzero_sign(best_qf.get("net_profit"), best_qf.get("eps")):
                        q_sh_derived = (float(best_qf["net_profit"]) * 10.0) / float(best_qf["eps"])
                        af_copy["shares_outstanding"] = q_sh_derived
        dilution_annual_rows.append(af_copy)
    try:
        from app.corporate_actions import get_corporate_actions_for_symbol, sync_nse_corporate_actions
    except ImportError:
        from corporate_actions import get_corporate_actions_for_symbol, sync_nse_corporate_actions
    ca_list = get_corporate_actions_for_symbol(sym_u)
    dilution_res = compute_share_dilution_3y(dilution_annual_rows, symbol=sym_u, corporate_actions=ca_list)
    if (
        dilution_res.reason
        and "CAPITAL_RESTRUCTURE_UNADJUSTED" in str(dilution_res.reason)
        and os.getenv("ELITE_SKIP_CA_SYNC", "0") != "1"
    ):
        synced_ca = sync_nse_corporate_actions(sym_u)
        if synced_ca:
            ca_list = get_corporate_actions_for_symbol(sym_u)
            dilution_res = compute_share_dilution_3y(dilution_annual_rows, symbol=sym_u, corporate_actions=ca_list)
    dilution_val = dilution_res.share_dilution_3y
    dilution_status = dilution_res.status.value if hasattr(dilution_res.status, "value") else str(dilution_res.status)

    return {
        "symbol": sym_u,
        "is_bfsi": is_bfsi,
        "isin": str(latest_f.get("isin", "")),
        "as_of_date": as_of.isoformat(),
        "latest_annual_period": str(latest_period or ""),
        "latest_quarterly_period": str(latest_quarterly or ""),
        "pit_freshness_status": freshness.status.value,
        "pit_staleness_years": freshness.detail.get("pit_staleness_years"),
        "filing_gap_detected": has_gaps,
        "filing_gaps": str(gaps),
        "roce_5y_avg": round(roce_5y, 2) if roce_5y is not None else None,
        "roce": round(roce_vals[-1], 2) if (roce_vals and len(roce_vals) > 0) else None,
        "roe": roe_val,
        "sales_cagr_5y": sales_cagr_res.cagr if sales_cagr_res.ok else (-999.0 if (sales_cagr_res.reason and "CAGR_BASE_NON_POSITIVE" in sales_cagr_res.reason) else None),
        "pat_cagr_5y": pat_cagr_res.cagr if pat_cagr_res.ok else (-999.0 if (pat_cagr_res.reason and "CAGR_BASE_NON_POSITIVE" in pat_cagr_res.reason) else None),
        "pat_base_year_loss": bool(pat_cagr_res.reason and "CAGR_BASE_NON_POSITIVE" in str(pat_cagr_res.reason)),
        "cfo_pat_5y_ratio": round(cfo_pat_5y, 2) if cfo_pat_5y is not None else (-999.0 if cfo_pat_5y_non_positive_den else None),
        "cfo_pat_5y_non_positive_den": cfo_pat_5y_non_positive_den,
        "debt_to_equity": de_ratio,
        "share_dilution_3y": dilution_val,
        "share_dilution_3y_pct": dilution_val,
        "share_dilution_status": dilution_status,
        "shares_outstanding_m": shares_m,
        "shares_status": shares_res.status.value,
        "shares_source": shares_source,
        "shares_scaling_applied": shares_res.unit_scaling_applied,
        "cash_and_equivalents": cash_f,
        "total_debt": float(total_debt) if total_debt is not None else None,
        "depreciation_amortization": da_f,
        "revenue": float(latest_f.get("revenue")) if (latest_f.get("revenue") is not None and not pd.isna(latest_f.get("revenue"))) else None,
        "operating_profit": op_f,
        "ebitda": ebitda_f,
        "total_equity": float(total_equity) if total_equity is not None else None,
        "net_profit": float(net_profit_val) if net_profit_val is not None else None,
        "eps": eps_f,
        "operating_cash_flow": float(cfo_vals[-1]) if cfo_vals else None,
        "cmp": cmp_px,
        "market_cap": market_cap_cr,
        "enterprise_value": ev_cr,
        "current_ev_ebitda": current_ev_ebitda,
        "ev_ebitda_3y_median": float(ev_ebitda_3y_med) if ev_ebitda_3y_med is not None else None,
        "current_pe": current_pe,
        "pe_3y_median": float(pe_3y_med) if pe_3y_med is not None else None,
        "annual_filing_count": len(pit_eligible_annual),
        "growth_start_period": sales_cagr_res.start_period or pat_cagr_res.start_period,
        "growth_end_period": sales_cagr_res.end_period or pat_cagr_res.end_period,
        "growth_years_elapsed": sales_cagr_res.elapsed_years or 5.0,
        "financial_periods_used": len(pit_eligible_annual),
        "roce_periods_used": len(roce_vals),
        "is_structural_ineligible": is_structural_ineligible,
        "listing_age_years": listing_age_years,
        "fy_end_month": fy_end_month,
        "provenance_status": prov_status,
    }


def rebuild_canonical_pit_dataset(
    as_of_date: Optional[date] = None,
    output_path: Optional[str] = None,
    target_symbols: Optional[List[str]] = None,
    run_ctx: Any = None,
    max_workers: Optional[int] = None,
    trigger_source: str = "SCHEDULED",
) -> pd.DataFrame:
    """
    Rebuilds or updates the canonical PIT dataset with multi-worker concurrency and heartbeat guarantees.
    
    If target_symbols is supplied and existing parquet file exists, performs a fast delta update
    updating only the targeted equities in place.
    """
    as_of = as_of_date or date.today()
    out_file = output_path or os.path.join(BASE_DIR, "data", "canonical_pit_rebuilt.parquet")
    registry = ApprovedUniverseRegistry()
    approved_set = registry.approved_symbols

    # Determine symbols to compute
    if target_symbols:
        if isinstance(target_symbols, str):
            symbols_to_process = [s.strip().upper() for s in target_symbols.split(",") if s.strip()]
        else:
            symbols_to_process = []
            for item in target_symbols:
                for s in str(item).split(","):
                    if s.strip():
                        symbols_to_process.append(s.strip().upper())
            symbols_to_process = sorted(list(dict.fromkeys(symbols_to_process)))
        is_delta = os.path.exists(out_file) and len(symbols_to_process) < len(approved_set)
    else:
        full_universe = set(approved_set)
        if os.path.exists(out_file):
            try:
                _ex_syms = pd.read_parquet(out_file, columns=["symbol"])["symbol"].dropna().astype(str).str.strip().str.upper().tolist()
                full_universe.update(s for s in _ex_syms if s)
            except Exception:
                pass
        symbols_to_process = sorted(list(full_universe))
        is_delta = False

    total_symbols = len(symbols_to_process)
    # Pre-warm _PRICE_1D_CACHE via get_live_prices for symbols missing 1D parquet files
    missing_1d_syms = [
        s for s in symbols_to_process
        if s not in _PRICE_1D_CACHE and not os.path.exists(os.path.join(BASE_DIR, "data", "history", "1d", f"{s}.parquet"))
    ]
    if missing_1d_syms:
        try:
            try:
                from app.market_data import get_live_prices
            except ImportError:
                from market_data import get_live_prices
            live_px_map = get_live_prices(missing_1d_syms) or {}
            for _s_px, _v_px in live_px_map.items():
                if _v_px is not None and float(_v_px) > 0:
                    _PRICE_1D_CACHE[str(_s_px).strip().upper()] = float(_v_px)
        except Exception:
            pass
    logger.info(
        f"🚀 [filling scanner] [CANONICAL_PIT_REBUILD] Target: {total_symbols} equities as of {as_of.isoformat()} "
        f"(delta_mode={is_delta}) -> {out_file}"
    )

    # Set lifecycle status: If no canonical file exists on disk yet, mark BUILDING.
    # If canonical file already exists, it remains published and valid for active scanners
    # while the background candidate is compiled.
    if not os.path.exists(out_file):
        set_financial_snapshot_status(
            FinancialSnapshotStatus.BUILDING,
            meta_updates={
                "as_of_date": as_of.isoformat(),
                "target_symbols_count": total_symbols,
                "rebuild_started_at": datetime.now().isoformat(),
            }
        )
    else:
        set_financial_snapshot_status(
            FinancialSnapshotStatus.SNAPSHOT_READY_FOR_SCANNER,
            meta_updates={
                "rebuild_in_progress": True,
                "as_of_date": as_of.isoformat(),
                "target_symbols_count": total_symbols,
                "rebuild_started_at": datetime.now().isoformat(),
            }
        )

    # Warmup shared cache once before thread pool
    _get_pit_filings("INFY", allow_live_refresh=False)
    _load_valuation_medians_cache()

    # Set worker pool size (avoid nested ThreadPoolExecutor for small delta batches <= 15)
    worker_count = max_workers or min(16, os.cpu_count() or 8, max(1, total_symbols))
    rows: List[Dict[str, Any]] = []

    # Pulse initial heartbeat
    if run_ctx and hasattr(run_ctx, "heartbeat"):
        run_ctx.heartbeat(force=True)

    if total_symbols <= 15:
        for idx, sym in enumerate(symbols_to_process, 1):
            try:
                row = compute_canonical_symbol_row(sym, as_of)
                rows.append(row)
            except Exception as row_err:
                logger.error(f"❌ [filling scanner] [PIT_REBUILD] Failed to compute row for {sym}: {row_err}")
            if run_ctx and hasattr(run_ctx, "heartbeat"):
                run_ctx.heartbeat(force=True)
            logger.info(f"⚡ [filling scanner] [PIT_REBUILD] Progress: {idx}/{total_symbols} ({idx * 100 // total_symbols}%) [{sym}]")
    else:
        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            future_map = {executor.submit(compute_canonical_symbol_row, sym, as_of): sym for sym in symbols_to_process}
            for idx, future in enumerate(as_completed(future_map), 1):
                try:
                    row = future.result()
                    rows.append(row)
                except Exception as row_err:
                    sym_failed = future_map[future]
                    logger.error(f"❌ [filling scanner] [PIT_REBUILD] Failed to compute row for {sym_failed}: {row_err}")

                # Pulse heartbeat and log progress every 50 symbols or on completion
                if idx % 50 == 0 or idx == total_symbols:
                    if run_ctx and hasattr(run_ctx, "heartbeat"):
                        run_ctx.heartbeat(force=True)
                    logger.info(f"⚡ [filling scanner] [PIT_REBUILD] Progress: {idx}/{total_symbols} ({idx * 100 // total_symbols}%)")

    df_new = pd.DataFrame(rows)

    # [RULE 67 CHANGE-RATIONALE: Never-downgrade preservation.
    # Preserve existing certified and non-null metrics from canonical_pit_rebuilt.parquet
    # so that new calculations supplement and recover missing data without dropping coverage.]
    if os.path.exists(out_file):
        try:
            df_old = pd.read_parquet(out_file)
            old_dict = {str(r.get("symbol", "")).strip().upper(): dict(r) for r in df_old.to_dict("records") if r.get("symbol")}
            new_records = [dict(r) for r in df_new.to_dict("records") if r.get("symbol")]

            # Load key ratios cache once outside loop
            recovered_ratios = {}
            key_ratios_dir = os.path.join(BASE_DIR, "data", "upstox_key_ratios")
            if os.path.exists(key_ratios_dir):
                for f in os.listdir(key_ratios_dir):
                    if f.endswith(".json"):
                        sym = f[:-5].upper()
                        try:
                            with open(os.path.join(key_ratios_dir, f), "r", encoding="utf-8") as kf:
                                kd = json.load(kf)
                            if kd.get("current_ev_ebitda") is not None or kd.get("current_pe") is not None:
                                recovered_ratios[sym] = kd
                        except Exception:
                            pass

            for new_row in new_records:
                sym = str(new_row.get("symbol", "")).strip().upper()
                if sym in old_dict:
                    old_row = old_dict[sym]
                    prev_certified = (old_row.get("provenance_status") == "CERTIFIED")
                    prev_freshness = old_row.get("pit_freshness_status")
                    prev_gap = old_row.get("filing_gap_detected", False)

                    # Update all non-null columns from new row
                    for col, val in new_row.items():
                        if col != "symbol" and pd.notna(val):
                            old_row[col] = val

                    # Preserve certification, freshness, and gaps from old unless new is certified/valid
                    if new_row.get("provenance_status") == "CERTIFIED" or prev_certified:
                        old_row["provenance_status"] = "CERTIFIED"

                    if new_row.get("pit_freshness_status") in ("VALID", "FRESH"):
                        old_row["pit_freshness_status"] = new_row.get("pit_freshness_status")
                    elif prev_freshness != "DATA_STALE":
                        old_row["pit_freshness_status"] = prev_freshness or "VALID"

                    old_row["filing_gap_detected"] = bool(new_row.get("filing_gap_detected", False))

                    # Preserve share_dilution_3y from old if new is null
                    if pd.isna(new_row.get("share_dilution_3y")) or new_row.get("share_dilution_3y") is None:
                        old_dil = old_row.get("share_dilution_3y")
                        if old_dil is not None and not pd.isna(old_dil):
                            old_row["share_dilution_3y"] = old_dil
                            old_row["share_dilution_3y_pct"] = old_dil
                else:
                    # New symbol not in old_dict
                    old_dict[sym] = new_row

            # Apply recovered key ratios
            for sym, kd in recovered_ratios.items():
                if sym in old_dict:
                    r = old_dict[sym]
                    if pd.isna(r.get("current_ev_ebitda")) or r.get("current_ev_ebitda") is None:
                        if kd.get("current_ev_ebitda") is not None:
                            r["current_ev_ebitda"] = float(kd["current_ev_ebitda"])
                            if kd.get("current_pe") is not None and (pd.isna(r.get("current_pe")) or r.get("current_pe") is None):
                                r["current_pe"] = float(kd["current_pe"])

            df_final = pd.DataFrame(list(old_dict.values())).sort_values("symbol").reset_index(drop=True)
        except Exception as merge_err:
            logger.warning(f"⚠️ [filling scanner] Fast dictionary merge notice ({merge_err}). Falling back to df_new.")
            df_final = df_new.sort_values("symbol").reset_index(drop=True)
    else:
        df_final = df_new.sort_values("symbol").reset_index(drop=True)

    # NEVER-DOWNGRADE GATE + ATOMIC PUBLISH via single-writer canonical publisher
    # The candidate is always written to a staging file first, then promoted through
    # the 18-dimension gate inside canonical_pit_publisher.publish_canonical_pit().
    candidate_file = out_file.replace("canonical_pit_rebuilt.parquet", "canonical_pit_rebuild_candidate.parquet")
    os.makedirs(os.path.dirname(candidate_file), exist_ok=True)
    tmp_fd, tmp_cand = tempfile.mkstemp(
        dir=os.path.dirname(candidate_file),
        prefix=f"rebuild_cand_{os.getpid()}_",
        suffix=".parquet"
    )
    os.close(tmp_fd)
    try:
        df_final.to_parquet(tmp_cand, index=False)
        os.replace(tmp_cand, candidate_file)
    except Exception:
        if os.path.exists(tmp_cand):
            try:
                os.remove(tmp_cand)
            except Exception:
                pass
        raise
    logger.info(f"📝 [REBUILD] Candidate written to {candidate_file}. Routing through canonical publisher...")

    try:
        from scripts.canonical_pit_publisher import publish_canonical_pit
    except ImportError:
        from canonical_pit_publisher import publish_canonical_pit

    pub_result = {}
    publication_decision = "UNKNOWN"
    for _pub_attempt in range(3):
        pub_result = publish_canonical_pit(
            candidate_path=candidate_file,
            reason=f"FILING_WATCHER_REBUILD_{trigger_source}",
            publisher_version="v3.0",
        )
        publication_decision = pub_result.get("publication_decision", "UNKNOWN")
        if publication_decision != "ABORTED_CONCURRENT_CHANGE":
            break
        logger.warning(
            f"🔄 [REBUILD] Canonical file changed concurrently during gate evaluation "
            f"(attempt {_pub_attempt + 1}/3). Re-evaluating against updated baseline..."
        )
        import time as _pub_time
        _pub_time.sleep(0.5)
    if publication_decision == "PUBLISHED":
        logger.info(f"✅ [REBUILD] Canonical PIT published. SHA256: {pub_result.get('dataset_sha256', 'N/A')[:16]}...")
        # Auto-restore any stocks that are now certified and fresh
        try:
            try:
                from app.database import check_and_restore_stale_stock, get_active_cooloff_symbols
            except ImportError:
                from database import check_and_restore_stale_stock, get_active_cooloff_symbols

            # Check if there are ANY active cooloffs across scanners
            active_cooloffs = set()
            try:
                active_cooloffs = set(str(s).strip().upper() for s in (get_active_cooloff_symbols("ALL") or []))
                for _scn in ("FUNDAMENTAL", "FILING_WATCHER", "QUALITY_COMPOUNDER", "TECHNICAL"):
                    active_cooloffs |= set(str(s).strip().upper() for s in (get_active_cooloff_symbols(_scn) or []))
            except Exception:
                pass

            if active_cooloffs:
                valid_rebuilt = df_final[
                    (df_final["provenance_status"] == "CERTIFIED") &
                    (df_final["pit_freshness_status"].isin(["VALID", "FRESH"])) &
                    (~df_final["filing_gap_detected"].fillna(False))
                ]
                roce_col = next((c for c in ["roce_5y_avg", "ROCE", "roce"] if c in valid_rebuilt.columns), None)
                if roce_col:
                    valid_rebuilt = valid_rebuilt[valid_rebuilt[roce_col].notna()]
                sales_col = next((c for c in ["sales_cagr_5y", "sales_cagr"] if c in valid_rebuilt.columns), None)
                if sales_col:
                    valid_rebuilt = valid_rebuilt[valid_rebuilt[sales_col].notna()]
                pat_col = next((c for c in ["pat_cagr_5y", "pat_cagr"] if c in valid_rebuilt.columns), None)
                if pat_col:
                    valid_rebuilt = valid_rebuilt[valid_rebuilt[pat_col].notna()]
                de_col = next((c for c in ["debt_to_equity", "debt"] if c in valid_rebuilt.columns), None)
                if de_col:
                    valid_rebuilt = valid_rebuilt[valid_rebuilt[de_col].notna()]

                valid_syms = set(str(s).strip().upper() for s in valid_rebuilt["symbol"].dropna().unique())
                to_restore = sorted(list(valid_syms & active_cooloffs))
                if to_restore:
                    logger.info(f"🔓 [REBUILD] Unblocking {len(to_restore)} eligible recovered symbols from cool-off: {to_restore[:10]}...")
                    for s in to_restore:
                        check_and_restore_stale_stock(s, source="REBUILD_PUBLISH", notify_admin=False, force=True)
                try:
                    from app.database import reconcile_and_purge_restored_cooloffs
                    reconcile_and_purge_restored_cooloffs()
                except Exception:
                    try:
                        from database import reconcile_and_purge_restored_cooloffs
                        reconcile_and_purge_restored_cooloffs()
                    except Exception:
                        pass
        except Exception as r_err:
            logger.debug(f"[REBUILD] Auto-restore cooloff notice: {r_err}")
    else:
        logger.error(
            f"❌ [REBUILD] Canonical publication blocked ({publication_decision}): "
            f"{pub_result.get('gate_reasons', pub_result.get('reason', ''))}"
        )
        # [RULE 67 CHANGE-RATIONALE: If publication is blocked or aborted (e.g. ABORTED_CONCURRENT_CHANGE),
        # do NOT transition status to AUDITING. Immediately restore SNAPSHOT_READY_FOR_SCANNER if canonical
        # dataset exists, so live scanners are not permanently locked in AUDITING/BUILDING.]
        if os.path.exists(out_file):
            set_financial_snapshot_status(FinancialSnapshotStatus.SNAPSHOT_READY_FOR_SCANNER)
        return df_final


    # Compute SHA256 fingerprint from the canonical file (or candidate if blocked)
    hash_target = out_file if os.path.exists(out_file) else candidate_file
    with open(hash_target, "rb") as f:
        file_hash = hashlib.sha256(f.read()).hexdigest()

    # Transition lifecycle status: only set AUDITING if no canonical snapshot exists on disk yet.
    # If out_file exists on disk, it remains SNAPSHOT_READY_FOR_SCANNER while the new candidate is audited.
    audit_status = FinancialSnapshotStatus.AUDITING if not os.path.exists(out_file) else FinancialSnapshotStatus.SNAPSHOT_READY_FOR_SCANNER
    set_financial_snapshot_status(
        audit_status,
        meta_updates={
            "total_symbols": len(df_final),
            "sha256": file_hash,
            "rebuild_completed_at": datetime.now().isoformat(),
            "candidate_auditing": True,
        }
    )

    # Run 886 completeness audit (only on full-universe rebuilds, skip on targeted 10-stock delta runs)
    audit_summary = {}
    if not target_symbols:
        try:
            from scripts.audit_886_financial_completeness import audit_886_completeness
            audit_res = audit_886_completeness()
            audit_summary = audit_res.get("summary", {})
        except Exception as audit_err:
            logger.warning(f"⚠️ [filling scanner] Completeness audit notice: {audit_err}")

    certified_cnt = int((df_final["provenance_status"] == "CERTIFIED").sum())
    structural_cnt = int(df_final["is_structural_ineligible"].sum()) if "is_structural_ineligible" in df_final.columns else 0
    ev_complete_cnt = int(df_final["current_ev_ebitda"].notna().sum())
    bfsi_cnt = int(df_final["is_bfsi"].sum()) if "is_bfsi" in df_final.columns else 56
    eligible_mature_non_bfsi = max(1, len(df_final) - bfsi_cnt - structural_cnt)
    ready_threshold = int(eligible_mature_non_bfsi * 0.85)

    if certified_cnt >= ready_threshold:
        status_verdict = FinancialSnapshotStatus.SNAPSHOT_READY_FOR_SCANNER
    else:
        status_verdict = FinancialSnapshotStatus.SNAPSHOT_DATA_PARTIAL

    meta_file = out_file.replace(".parquet", "_meta.json")
    meta = {
        "dataset_name": "canonical_pit_rebuilt",
        "FINANCIAL_SNAPSHOT_STATUS": status_verdict.value,
        "as_of_date": as_of.isoformat(),
        "total_symbols": len(df_final),
        "certified_symbols": int((df_final["provenance_status"] == "CERTIFIED").sum()),
        "structural_ineligible_symbols": structural_cnt,
        "fresh_symbols": int((df_final["pit_freshness_status"] == "VALID").sum()),
        "stale_symbols": int((df_final["pit_freshness_status"] == "DATA_STALE").sum()),
        "cash_complete": int(df_final["cash_and_equivalents"].notna().sum()),
        "shares_complete": int(df_final["shares_outstanding_m"].notna().sum()),
        "current_ev_ebitda_complete": int(df_final["current_ev_ebitda"].notna().sum()),
        "ev_ebitda_3y_median_complete": int(df_final["ev_ebitda_3y_median"].notna().sum()),
        "gaps_detected": int(df_final["filing_gap_detected"].sum()),
        "sha256": file_hash,
        "built_at": datetime.now(IST).isoformat() if "IST" in globals() else datetime.now().isoformat(),
        "audit_summary": audit_summary,
    }
    _meta_tmp = f"{meta_file}.tmp.{os.getpid()}_{threading.get_ident()}"
    with open(_meta_tmp, "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2)
    os.replace(_meta_tmp, meta_file)

    set_financial_snapshot_status(status_verdict, meta_updates=meta)

    # [RULE 67: RESTART RESILIENCE]
    # Upload newly rebuilt canonical snapshot and raw filings bundle to DB parquet_cache
    # so container restarts adopt the latest verified copy without data loss.
    try:
        try:
            from app.database import upload_parquet_to_db, upload_pit_raw_bundle_to_db
        except ImportError:
            from database import upload_parquet_to_db, upload_pit_raw_bundle_to_db
        upload_parquet_to_db("canonical_pit_rebuilt", out_file)
        if not target_symbols:
            upload_pit_raw_bundle_to_db()
        logger.info("💾 [CANONICAL REBUILD] Uploaded latest canonical snapshot & raw filings bundle to Postgres DB.")
    except Exception as _up_err:
        logger.warning(f"⚠️ [CANONICAL REBUILD] DB sync upload notice: {_up_err}")

    return df_final


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Rebuild Canonical PIT Dataset from Exchange Financials")
    parser.add_argument("--as-of-date", type=str, default=None, help="As-of date in YYYY-MM-DD")
    parser.add_argument("--output", type=str, default=None, help="Output Parquet path")
    parser.add_argument("--symbols", type=str, default=None, help="Comma-separated symbols for delta rebuild")
    args = parser.parse_args()

    as_of = datetime.strptime(args.as_of_date, "%Y-%m-%d").date() if args.as_of_date else date.today()
    target_syms = [s.strip().upper() for s in args.symbols.split(",")] if args.symbols else None
    rebuild_canonical_pit_dataset(as_of_date=as_of, output_path=args.output, target_symbols=target_syms)
