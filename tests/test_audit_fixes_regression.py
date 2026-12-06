import threading
from datetime import datetime
from unittest.mock import MagicMock
import pandas as pd

from app.market_data.services.fetch_coordinator import FetchCoordinator
from app.market_data.core.models import NormalizedMarketData, DataProvenance
from app.live_wealth_monitor import DataHealthGate, DataHealthStatus


def test_fetch_coordinator_waiter_receives_result():
    barrier = threading.Event()
    expected = NormalizedMarketData(
        symbol="INFY",
        timeframe="1d",
        dataframe=pd.DataFrame({"Close": [1500.0]}),
        provenance=DataProvenance("UPSTOX", datetime.now(), 10.0, 1),
    )

    def slow_fetch(symbol, tf, r_from, r_to):
        barrier.wait(timeout=2.0)
        return expected

    provider = MagicMock()
    provider.fetch_ohlcv.side_effect = slow_fetch
    pm = MagicMock()
    pm.get_best_provider.return_value = provider

    coord = FetchCoordinator(pm)
    results = [None, None]

    def run_req(idx):
        results[idx] = coord.fetch_delta("INFY", "1d", datetime(2026, 1, 1), datetime(2026, 1, 2))

    t1 = threading.Thread(target=run_req, args=(0,))
    t2 = threading.Thread(target=run_req, args=(1,))
    t1.start()
    t2.start()
    threading.Timer(0.1, barrier.set).start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert results[0] is expected
    assert results[1] is expected


def test_data_health_gate_accepts_lowercase_columns():
    df = pd.DataFrame({
        "open": [100.0] * 60,
        "high": [105.0] * 60,
        "low": [95.0] * 60,
        "close": [102.0] * 60,
        "volume": [10000] * 60,
    })
    status, reason = DataHealthGate.check_health("INFY", df)
    assert status == DataHealthStatus.GREEN
    assert reason is None


def test_nse_xbrl_banking_capital_plus_reserves_and_shares(tmp_path):
    from app.data_providers.nse_xbrl_provider import NseXbrlProvider

    xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance"
                xmlns:in-bse-fin="http://www.bseindia.com/xbrl/fin/2020-03-31/in-bse-fin">
      <xbrli:context id="C_DUR">
        <xbrli:entity><xbrli:identifier scheme="http://www.nseindia.com">BANDHANBNK</xbrli:identifier></xbrli:entity>
        <xbrli:period>
          <xbrli:startDate>2025-04-01</xbrli:startDate>
          <xbrli:endDate>2026-03-31</xbrli:endDate>
        </xbrli:period>
      </xbrli:context>
      <xbrli:context id="C_INST">
        <xbrli:entity><xbrli:identifier scheme="http://www.nseindia.com">BANDHANBNK</xbrli:identifier></xbrli:entity>
        <xbrli:period>
          <xbrli:instant>2026-03-31</xbrli:instant>
        </xbrli:period>
      </xbrli:context>
      <xbrli:unit id="INR"><xbrli:measure>iso4217:INR</xbrli:measure></xbrli:unit>
      <xbrli:unit id="Shares"><xbrli:measure>xbrli:shares</xbrli:measure></xbrli:unit>
      <in-bse-fin:RevenueFromOperations contextRef="C_DUR" unitRef="INR" decimals="-7">200000000000</in-bse-fin:RevenueFromOperations>
      <in-bse-fin:ProfitLossForPeriod contextRef="C_DUR" unitRef="INR" decimals="-7">25000000000</in-bse-fin:ProfitLossForPeriod>
      <in-bse-fin:EquityShareCapital contextRef="C_INST" unitRef="INR" decimals="-7">16100000000</in-bse-fin:EquityShareCapital>
      <in-bse-fin:ReservesAndSurplus contextRef="C_INST" unitRef="INR" decimals="-7">200000000000</in-bse-fin:ReservesAndSurplus>
      <in-bse-fin:NumberOfEquityShares contextRef="C_INST" unitRef="Shares" decimals="0">1610970000</in-bse-fin:NumberOfEquityShares>
    </xbrli:xbrl>
    """
    xml_file = tmp_path / "bandhan.xml"
    xml_file.write_bytes(xml)
    prov = NseXbrlProvider()
    recs = prov.parse_xbrl_document(str(xml_file), "BANDHANBNK", "STANDALONE", "2026-05-15", "TEST_ID")
    assert len(recs) == 1
    rec = recs[0]
    assert rec.total_equity == 21610.0  # 1610 + 20000 Cr (Capital + ReservesAndSurplus)
    assert rec.shares_outstanding == 1610970000.0  # Preserved in raw shares, NOT divided by 1e7


def test_nse_xbrl_banking_paid_up_capital_over_face_value_shares(tmp_path):
    """Banking XBRLs omit NumberOfEquityShares and report PaidUpValueOfEquityShareCapital / FaceValueOfEquityShareCapital."""
    from app.data_providers.nse_xbrl_provider import NseXbrlProvider

    xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance"
                xmlns:in-bse-fin="http://www.bseindia.com/xbrl/fin/2020-03-31/in-bse-fin">
      <xbrli:context id="C_DUR">
        <xbrli:entity><xbrli:identifier scheme="http://www.nseindia.com">INDUSINDBK</xbrli:identifier></xbrli:entity>
        <xbrli:period>
          <xbrli:startDate>2024-04-01</xbrli:startDate>
          <xbrli:endDate>2024-09-30</xbrli:endDate>
        </xbrli:period>
      </xbrli:context>
      <xbrli:context id="C_INST">
        <xbrli:entity><xbrli:identifier scheme="http://www.nseindia.com">INDUSINDBK</xbrli:identifier></xbrli:entity>
        <xbrli:period>
          <xbrli:instant>2024-09-30</xbrli:instant>
        </xbrli:period>
      </xbrli:context>
      <xbrli:unit id="INR"><xbrli:measure>iso4217:INR</xbrli:measure></xbrli:unit>
      <xbrli:unit id="INRPerShare"><xbrli:measure>iso4217:INR</xbrli:measure></xbrli:unit>
      <in-bse-fin:RevenueFromOperations contextRef="C_DUR" unitRef="INR" decimals="-7">298596300000</in-bse-fin:RevenueFromOperations>
      <in-bse-fin:ProfitLossForPeriod contextRef="C_DUR" unitRef="INR" decimals="-7">35019800000</in-bse-fin:ProfitLossForPeriod>
      <in-bse-fin:Capital contextRef="C_INST" unitRef="INR" decimals="-7">7790000000</in-bse-fin:Capital>
      <in-bse-fin:ReservesAndSurplus contextRef="C_INST" unitRef="INR" decimals="-7">649225900000</in-bse-fin:ReservesAndSurplus>
      <in-bse-fin:PaidUpValueOfEquityShareCapital contextRef="C_INST" unitRef="INR" decimals="-7">7790000000</in-bse-fin:PaidUpValueOfEquityShareCapital>
      <in-bse-fin:FaceValueOfEquityShareCapital contextRef="C_INST" unitRef="INRPerShare" decimals="2">10.00</in-bse-fin:FaceValueOfEquityShareCapital>
    </xbrli:xbrl>
    """
    xml_file = tmp_path / "indusind.xml"
    xml_file.write_bytes(xml)
    prov = NseXbrlProvider()
    recs = prov.parse_xbrl_document(str(xml_file), "INDUSINDBK", "STANDALONE", "2024-10-24", "TEST_ID2")
    assert len(recs) == 1
    rec = recs[0]
    assert rec.total_equity == 65701.59
    assert rec.shares_outstanding == 779000000.0


def test_roce_uses_quarterly_balance_sheet_equity_fallback(tmp_path):
    """When annual statement has operating_profit but total_equity=None, ROCE must use quarterly Balance Sheet equity."""
    import json
    from datetime import date
    from unittest.mock import patch
    from scripts.rebuild_pit_from_exchange import compute_canonical_symbol_row

    raw_dir = tmp_path / "data" / "pit_raw_filings"
    raw_dir.mkdir(parents=True, exist_ok=True)
    filings = [
        {
            "symbol": "TESTCO",
            "period_end_date": "2026-03-31",
            "filing_date": "2026-05-20",
            "statement_type": "ANNUAL",
            "basis": "STANDALONE",
            "revenue": 500.0,
            "operating_profit": 100.0,
            "net_profit": 70.0,
            "total_equity": None,
            "total_debt": None,
            "shares_outstanding": 10000000.0,
        },
        {
            "symbol": "TESTCO",
            "period_end_date": "2025-09-30",
            "filing_date": "2025-11-10",
            "statement_type": "QUARTERLY",
            "basis": "STANDALONE",
            "revenue": 120.0,
            "operating_profit": 25.0,
            "net_profit": 18.0,
            "total_equity": 400.0,
            "total_debt": 100.0,
            "shares_outstanding": 10000000.0,
        },
    ]
    (raw_dir / "TESTCO.json").write_text(json.dumps(filings))
    with patch("scripts.rebuild_pit_from_exchange.BASE_DIR", str(tmp_path)):
        row = compute_canonical_symbol_row("TESTCO", as_of=date(2026, 12, 6))
    assert row is not None
    assert row["debt_to_equity"] == 0.25  # 100 / 400
    assert row["roce"] == 20.0  # 100 / (400 + 100) * 100


def test_close_position_atomic_allows_partial_win_and_scales_pnl(monkeypatch):
    from unittest.mock import patch
    from app import database

    executed_sql = []

    class FakeCursor:
        def __init__(self):
            self.rowcount = 1
        def execute(self, sql, params=None):
            executed_sql.append((sql, params))
        def fetchall(self):
            return [(101, 100.0, "2026-01-01", "QUALITY_COMPOUNDER", 10.0)]
        def fetchone(self):
            return None
        def __enter__(self):
            return self
        def __exit__(self, *a):
            pass

    class FakeConn:
        def cursor(self):
            return FakeCursor()
        def commit(self):
            pass
        def rollback(self):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *a):
            pass

    with patch.object(database, "get_connection", return_value=FakeConn()):
        ok = database.close_position_atomic("INFY", 120.0, "TARGET_HIT", alert_id=101, strategy_id="QUALITY_COMPOUNDER")
    assert ok is True
    update_sql, update_params = next((s, p) for s, p in executed_sql if "UPDATE alerts" in s)
    assert "PARTIAL_WIN_1" in update_sql
    assert update_params[5] == 200.0  # (120 - 100) * 10 shares


def test_parse_nse_ca_subject_and_bonus_dilution():
    from app.corporate_actions import _parse_nse_ca_subject
    from app.financial_data_integrity import compute_share_dilution_3y, DataStatus

    assert _parse_nse_ca_subject("Bonus 5:1") == ("BONUS", 6.0)
    assert _parse_nse_ca_subject("Bonus 2:1") == ("BONUS", 3.0)
    assert _parse_nse_ca_subject("Bonus 1:1") == ("BONUS", 2.0)
    assert _parse_nse_ca_subject("Face Value Split (Sub-Division) - From Rs 10/- Per Share To Rs 2/- Per Share") == ("SPLIT", 5.0)

    # SANDUMA: 27M -> 486M with 5:1 (2024-02-02) + 2:1 (2025-09-22) = 18x -> 0% dilution
    annuals = [
        {"period_end_date": "2023-03-31", "shares_outstanding": 27_000_000.0},
        {"period_end_date": "2024-03-31", "shares_outstanding": 162_000_000.0},
        {"period_end_date": "2025-03-31", "shares_outstanding": 162_000_000.0},
        {"period_end_date": "2026-03-31", "shares_outstanding": 486_000_000.0},
    ]
    ca = [
        {"ex_date": "2024-02-02", "action_type": "BONUS", "adjustment_factor": 6.0},
        {"ex_date": "2025-09-22", "action_type": "BONUS", "adjustment_factor": 3.0},
    ]
    res = compute_share_dilution_3y(annuals, symbol="SANDUMA", corporate_actions=ca)
    assert res.status == DataStatus.VALID
    assert res.share_dilution_3y == 0.0


def test_get_connection_pool_ping_slots_connection(monkeypatch):
    """psycopg2.extensions.connection is a C type without __dict__; pre-ping must not fail with AttributeError."""
    from unittest.mock import patch
    from app import database

    class SlotsCursor:
        __slots__ = ("executed",)

        def __init__(self):
            self.executed = []

        def execute(self, sql, params=None):
            self.executed.append(sql)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    class SlotsInfo:
        __slots__ = ("transaction_status",)

        def __init__(self):
            self.transaction_status = 0

    class SlotsConn:
        __slots__ = ("closed", "info", "ping_count")

        def __init__(self):
            self.closed = 0
            self.info = SlotsInfo()
            self.ping_count = 0

        def cursor(self):
            self.ping_count += 1
            return SlotsCursor()

        def rollback(self):
            pass

    fake_conn = SlotsConn()

    class FakePool:
        maxconn = 5

        def getconn(self):
            return fake_conn

        def putconn(self, c, close=False):
            assert close is False

    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@localhost:5432/db")
    database._pool_ping_ts.clear()
    with patch.object(database, "_get_pool", return_value=FakePool()), \
         patch("psycopg2.connect", side_effect=AssertionError("Must not fall back to direct emergency connection")):
        with database.get_connection() as c1:
            assert c1 is fake_conn
        assert fake_conn.ping_count == 1
        # Second checkout within 60s should skip redundant ping
        with database.get_connection() as c2:
            assert c2 is fake_conn
        assert fake_conn.ping_count == 1


def test_sync_nse_corporate_actions_uses_get():
    """sync_nse_corporate_actions must call NseXbrlProvider._get (not non-existent _nse_get_json)."""
    from unittest.mock import patch
    from app import corporate_actions
    from app.data_providers.nse_xbrl_provider import NseXbrlProvider

    assert hasattr(NseXbrlProvider, "_get")
    registered = []
    sample_ca = [
        {"exDate": "02-Feb-2024", "subject": "Bonus 5:1"},
        {"exDate": "22-Sep-2025", "subject": "Bonus 2:1"},
    ]
    with patch.object(NseXbrlProvider, "_get", return_value=sample_ca) as mock_get, \
         patch.object(corporate_actions, "register_corporate_action", side_effect=lambda *a, **kw: registered.append((a, kw))):
        synced = corporate_actions.sync_nse_corporate_actions("SANDUMA")
    assert mock_get.called
    assert len(synced) == 2
    assert synced[0]["adjustment_factor"] == 6.0
    assert synced[1]["adjustment_factor"] == 3.0


def test_unwrap_pdf_bytes_handles_zip_and_raw_pdf():
    """NSE older annual reports (2020-2023) are .zip archives containing a PDF; _unwrap_pdf_bytes must extract it."""
    import io
    import zipfile
    from app.data_providers.exchange_pdf_parser import _unwrap_pdf_bytes

    raw_pdf = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF"
    assert _unwrap_pdf_bytes(raw_pdf) == raw_pdf
    assert _unwrap_pdf_bytes(b"%PDF-1.4\ntruncated") is None

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("readme.txt", "hello")
        zf.writestr("AR_2021_2022.pdf", raw_pdf)
    assert _unwrap_pdf_bytes(buf.getvalue()) == raw_pdf


def test_is_financial_result_announcement_allows_annual_report_zip():
    """NSE 2020-2023 Annual Reports are AR_*.zip archives; they must pass while generic .zip attachments are skipped."""
    from app.data_providers.exchange_pdf_parser import is_financial_result_announcement

    ar_ann = {
        "attchmntFile": "https://nsearchives.nseindia.com/annual_reports/AR_19930_GMBREW_2021_2022_05092022164400.zip",
        "desc": "Annual Report for FY 2021-22",
        "statement_type": "ANNUAL",
        "bse_category": "result",
    }
    assert is_financial_result_announcement(ar_ann, ar_ann["attchmntFile"]) is True

    generic_zip = {
        "attchmntFile": "https://nsearchives.nseindia.com/corporate/press_kit_2024.zip",
        "desc": "Press kit archive",
    }
    assert is_financial_result_announcement(generic_zip, generic_zip["attchmntFile"]) is False


def test_digital_annual_report_skips_ocr_and_tail_scan(monkeypatch):
    """Digital Annual Reports (>40 pages with digital text) must not run OCR on blank/tail pages."""
    from unittest.mock import MagicMock
    from app.data_providers import exchange_pdf_parser as ep

    # Build a synthetic 50-page fast_pages dict: 48 blank/prose pages + 1 digital P&L page
    pnl_text = (
        "STATEMENT OF AUDITED FINANCIAL RESULTS FOR THE YEAR ENDED 31ST MARCH 2022\n"
        "(Rs. in Crores)\n"
        "Particulars | Year ended 31.03.2022 | Year ended 31.03.2021\n"
        "Revenue from operations | 458.46 | 390.10\n"
        "Total Expenses | 340.00 | 300.00\n"
        "Profit before tax | 118.46 | 90.10\n"
        "Profit for the period | 93.35 | 70.00\n"
        "Basic EPS | 51.07 | 38.30\n"
    )
    fast_pages = {i: ("Annual Report Corporate Overview " * 20 if i % 2 == 0 else "") for i in range(50)}
    fast_pages[25] = pnl_text

    fake_reader = MagicMock()
    fake_reader.pages = [MagicMock() for _ in range(50)]

    monkeypatch.setattr(ep, "_PDF_READER_CLS", lambda *a, **kw: fake_reader)
    monkeypatch.setattr(ep, "_HAS_PDFTOTEXT", True)
    monkeypatch.setattr(ep, "_OCR_AVAILABLE", True)
    monkeypatch.setattr(ep, "_extract_pdf_pages_fast", lambda *a, **kw: fast_pages)
    monkeypatch.setattr(ep, "_render_page_image_fast", MagicMock(side_effect=AssertionError("Must not OCR digital annual report")))
    monkeypatch.setattr(ep, "_ocr_image_with_osd", MagicMock(side_effect=AssertionError("Must not OCR digital annual report")))

    parser = ep.ExchangePdfParser()
    recs = parser.parse_sebi_reg33_pdf(b"%PDF-1.4\n%%EOF", "GMBREW", {"statement_type": "ANNUAL", "filing_date": "2022-04-25"})
    assert len(recs) >= 1


def test_pdftotext_skips_lazy_pypdf_reader(monkeypatch):
    """When Poppler pdftotext returns pages, pypdf.PdfReader must not be instantiated on digital PDFs."""
    from unittest.mock import MagicMock
    from app.data_providers import exchange_pdf_parser as ep

    pnl_text = (
        "STATEMENT OF AUDITED FINANCIAL RESULTS FOR THE YEAR ENDED 31ST MARCH 2022\n"
        "(Rs. in Crores)\n"
        "Particulars | Year ended 31.03.2022 | Year ended 31.03.2021\n"
        "Revenue from operations | 372.10 | 280.00\n"
        "Total Expenses | 350.00 | 265.00\n"
        "Profit before tax | 22.10 | 15.00\n"
        "Profit for the period | 7.80 | 11.00\n"
        "Basic EPS | 5.10 | 7.20\n"
    )
    monkeypatch.setattr(ep, "_PDF_READER_CLS", MagicMock(side_effect=AssertionError("PdfReader must stay lazy when pdftotext succeeds")))
    monkeypatch.setattr(ep, "_HAS_PDFTOTEXT", True)
    monkeypatch.setattr(ep, "_OCR_AVAILABLE", False)
    monkeypatch.setattr(ep, "_extract_pdf_pages_fast", lambda *a, **kw: {0: "Cover letter", 1: pnl_text})

    parser = ep.ExchangePdfParser()
    recs = parser.parse_sebi_reg33_pdf(b"%PDF-1.4\n%%EOF", "HIRECT", {"statement_type": "ANNUAL", "filing_date": "2022-07-14"})
    assert len(recs) >= 1






