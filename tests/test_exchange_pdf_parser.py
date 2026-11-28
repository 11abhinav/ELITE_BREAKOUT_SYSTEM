"""
tests/test_exchange_pdf_parser.py
==================================
Unit tests for Tier-3 Fallback Exchange PDF Statement Parser.
Verifies:
  1. Strict governance invariant: PDF is NEVER touched if XML exists for that period.
  2. Extraction of SEBI LODR Regulation 33 statement tables from PDF bytes.
  3. Scaling to Crores and accounting equation validation (PBT - Tax = PAT).
  4. Proper fallback for Standalone vs Consolidated quarterly filings.
"""

import os
import io
import PyPDF2
import pytest

from app.data_providers.exchange_pdf_parser import ExchangePdfParser
from app.data_providers.fundamental_models import ConsolidationType, RawFinancialRecord


class TestExchangePdfParser:

    def test_xml_coverage_guard_skips_pdf(self):
        """
        STRICT GOVERNANCE INVARIANT:
        If XML exists for a period on NSE or BSE, the PDF is NEVER parsed or returned.
        """
        parser = ExchangePdfParser()
        announcements = [
            {
                "desc": "Outcome of Board Meeting - Financial Results for Quarter Ended 30-Jun-2026",
                "attchmntFile": "https://nsearchives.nseindia.com/corporate/TEST_Results.pdf",
                "toDate": "2026-06-30",
                "period_end_date": "2026-06-30",
            }
        ]
        # Period 2026-06-30 is already covered by XML
        existing_xml = {"2026-06-30"}
        records = parser.fetch_pdf_fallback_records(
            symbol="TESTSYM",
            announcements=announcements,
            existing_xml_periods=existing_xml,
        )
        assert len(records) == 0, "Expected 0 records because 2026-06-30 is already covered by XML"

    def test_pdf_parsed_only_when_xml_missing(self):
        """
        When XML is absent from both NSE and BSE for 2026-06-30,
        and local cached PDF exists, it successfully parses and extracts facts.
        """
        pdf_path = os.path.join("data", "pdf_cache", "2638fe003eada0fd_BFUTILITIE_14082026124214_BFUL_Standalone_Unaudited_Results_Jun_2026_14082026.pdf")
        if not os.path.exists(pdf_path):
            pytest.skip("Cached PDF not available in test environment")

        with open(pdf_path, "rb") as f:
            pdf_bytes = f.read()

        parser = ExchangePdfParser()
        records = parser.parse_sebi_reg33_pdf(
            pdf_bytes,
            symbol="BFUTILITIE",
            announcement_metadata={
                "toDate": "2026-06-30",
                "attchmntFile": pdf_path,
                "filingDate": "2026-08-14",
            }
        )

        assert len(records) >= 1
        rec = records[0]
        assert rec.symbol == "BFUTILITIE"
        assert rec.period_end_date == "2026-06-30"
        assert rec.period_type in ("QUARTERLY", "ANNUAL")
        assert rec.currency == "INR"
        assert rec.unit == "crores"
        # Revenue should be 5.8805 Cr (588.05 Lakhs)
        assert abs(rec.revenue - 5.8805) < 0.05
        # PAT should be -5.0298 Cr (-502.98 Lakhs)
        assert abs(rec.net_profit - (-5.0298)) < 0.05

    def test_parse_executes_and_releases_semaphore(self, monkeypatch):
        """
        Verifies that parse_sebi_reg33_pdf acquires and releases the semaphore properly.
        """
        from app.data_providers.exchange_pdf_parser import _PARSE_SEMAPHORE

        parser = ExchangePdfParser()

        dummy_pdf = b"%PDF-1.4\n%%EOF"
        recs = parser.parse_sebi_reg33_pdf(dummy_pdf, "TESTSYM")
        assert recs == []

        # Ensure semaphore can still be acquired (no leak)
        assert _PARSE_SEMAPHORE.acquire(blocking=False) is True
        _PARSE_SEMAPHORE.release()

    def test_month_first_date_and_decoupled_layout_ahfl(self):
        """
        Verifies parsing of Month-First date format ('September 30, 2026')
        and decoupled column table layout for Aadhar Housing Finance (AHFL).
        """
        pdf_path = os.path.join("data", "pdf_cache", "f1f102bd391438bb_AHFL2021_05112026162550_Final_Combined_resultssd.pdf")
        if not os.path.exists(pdf_path):
            pytest.skip("Cached AHFL PDF not available")

        with open(pdf_path, "rb") as f:
            pdf_bytes = f.read()

        parser = ExchangePdfParser()
        records = parser.parse_sebi_reg33_pdf(pdf_bytes, symbol="AHFL")
        assert len(records) >= 1
        rec = records[0]
        assert rec.period_end_date == "2026-09-30"
        assert rec.revenue is not None and rec.revenue > 900.0
        assert rec.net_profit is not None and rec.net_profit > 250.0

    def test_typo_date_and_decoupled_layout_aartiind(self):
        """
        Verifies parsing of dates with typographical errors ('30TH SEPTERMBER, 2026'),
        filtering out line-item index numbers from row labels, and resolving PAT
        via accounting equation (PBT - Tax = PAT) in decoupled columnar layouts.
        """
        pdf_path = os.path.join("data", "pdf_cache", "a8f44d09f1a50541_AARTIIND_30102026190215_AARTIIND_Results.pdf")
        if not os.path.exists(pdf_path):
            pytest.skip("Cached AARTIIND PDF not available")

        with open(pdf_path, "rb") as f:
            pdf_bytes = f.read()

        parser = ExchangePdfParser()
        records = parser.parse_sebi_reg33_pdf(pdf_bytes, symbol="AARTIIND")
        assert len(records) >= 2
        # Standalone record
        sa = [r for r in records if r.consolidation == ConsolidationType.STANDALONE][0]
        assert sa.period_end_date == "2026-09-30"
        assert abs(sa.revenue - 3942.0) < 1.0
        assert abs(sa.net_profit - 186.0) < 1.0

        # Consolidated record
        con = [r for r in records if r.consolidation == ConsolidationType.CONSOLIDATED][0]
        assert con.period_end_date == "2026-09-30"
        assert abs(con.revenue - 3668.0) < 1.0
        assert abs(con.net_profit - 170.0) < 1.0

    def test_advait_ocr_newline_column_block(self):
        """
        Verifies parsing of decoupled column blocks with OCR artifacts
        and accounting equation resolution for Advait Energy.
        """
        pdf_path = os.path.join("data", "pdf_cache", "6d1ccd41b3d61fd1_ADVAITENERGY_30102026172032_Outcome.pdf")
        if not os.path.exists(pdf_path):
            pytest.skip("Cached ADVAIT PDF not available")

        with open(pdf_path, "rb") as f:
            pdf_bytes = f.read()

        parser = ExchangePdfParser()
        records = parser.parse_sebi_reg33_pdf(pdf_bytes, symbol="ADVAIT")
        assert len(records) >= 1
        rec = records[0]
        assert rec.period_end_date == "2026-09-30"
        assert rec.revenue is not None and rec.revenue > 100.0
        assert rec.net_profit is not None and rec.net_profit > 10.0

    def test_aeroflex_ocr_artifacts_and_unit_discovery(self):
        """
        Verifies OCR artifact normalization, document-wide unit discovery (INR in lakhs),
        and date resolution for Aeroflex Industries.
        """
        pdf_path = os.path.join("data", "pdf_cache", "3a18481a2f703e7d_AEROFLEXINDIA_28102026175516_BMOutcomesigned.pdf")
        if not os.path.exists(pdf_path):
            pytest.skip("Cached AEROFLEX PDF not available")

        with open(pdf_path, "rb") as f:
            pdf_bytes = f.read()

        parser = ExchangePdfParser()
        records = parser.parse_sebi_reg33_pdf(pdf_bytes, symbol="AEROFLEX")
        assert len(records) >= 1
        rec = records[0]
        assert rec.period_end_date == "2026-09-30"
        assert rec.revenue is not None and rec.revenue > 150.0
        assert rec.net_profit is not None and rec.net_profit > 10.0

    def test_abcapital_press_release_fallback(self):
        """
        Verifies Strategy C (Press Release / Outcome Fallback) when statement
        pages are scanned raster images for Aditya Birla Capital.
        """
        pdf_path = os.path.join("data", "pdf_cache", "cdd4978e4453e715_ABCAPITAL_30102026134807_BM_Outcome_Financial_results_30102026_Signedd.pdf")
        if not os.path.exists(pdf_path):
            pytest.skip("Cached ABCAPITAL PDF not available")

        with open(pdf_path, "rb") as f:
            pdf_bytes = f.read()

        parser = ExchangePdfParser()
        records = parser.parse_sebi_reg33_pdf(pdf_bytes, symbol="ABCAPITAL")
        assert len(records) >= 1
        rec = records[0]
        assert rec.period_end_date == "2026-09-30"
        assert rec.revenue is not None and rec.revenue > 10000.0
        assert rec.net_profit is not None and rec.net_profit > 1000.0

    def test_aartidrugs_auditor_report_exclusion(self):
        """
        Verifies exclusion of auditor review reports and extraction of real
        financial statement tables for Aarti Drugs.
        """
        pdf_path = os.path.join("data", "pdf_cache", "60346cdf5ba0d67b_AARTIDRUGS_03112026190146_ADL.pdf")
        if not os.path.exists(pdf_path):
            pdf_path = os.path.join("data", "pdf_cache", "5612f6fb9b18b319_AARTIDRUGS_03112026190146_ADL.pdf")
        if not os.path.exists(pdf_path):
            pytest.skip("Cached AARTIDRUGS PDF not available")

        with open(pdf_path, "rb") as f:
            pdf_bytes = f.read()

        parser = ExchangePdfParser()
        records = parser.parse_sebi_reg33_pdf(pdf_bytes, symbol="AARTIDRUGS")
        assert len(records) >= 1
        rec = records[0]
        assert rec.period_end_date == "2026-09-30"
        assert rec.revenue is not None and rec.revenue > 500.0
        assert rec.net_profit is not None and rec.net_profit > 30.0

    def test_amount_in_rs_lakhs_multiline_and_exceptional_pat_ocr(self):
        """
        Verifies:
        1. '(Amount in Rs./lakhs)' unit detection -> 0.01 Cr scaling
        2. Multi-line detached numeric alignment for 'Total revenue from operations',
           'Profit/(loss) before tax', and 'Profit/(loss) after tax' (not blocked by 'ratio' in 'operations')
        3. Holding-company exceptional gain PAT (> 500 Cr, > 2.5x Rev) accepted when corroborated by PBT
        """
        import io
        from unittest.mock import patch
        from PIL import Image
        import PyPDF2
        import app.data_providers.exchange_pdf_parser as epp

        writer = PyPDF2.PdfWriter()
        writer.add_blank_page(width=600, height=840)
        writer.add_blank_page(width=600, height=840)
        buf = io.BytesIO()
        writer.write(buf)
        pdf_bytes = buf.getvalue()

        ocr_text = """TEST HOLDING CO LIMITED
STANDALONE UNAUDITED FINANCIAL RESULTS FOR QUARTER AND HALF YEAR ENDED 30TH SEPTEMBER 2026
(Amount in Rs./lakhs)
Quarter ended
30-Sep-2026 30-Jun-2026
Unaudited Unaudited
Total revenue from operations
7,442.44
0.20
Total expenses
61.33
50.61
(VII) Profit/(loss) before tax
87,608.84
(50.41)
(IX) Profit/(loss) after tax
87,556.36
(49.49)
"""
        parser = ExchangePdfParser()
        dummy_img = Image.new("RGB", (800, 1000))
        with patch.object(epp, "_OCR_AVAILABLE", True), \
             patch.object(epp, "_HAS_PDFTOPPM", True), \
             patch.object(epp, "_render_page_image_fast", return_value=dummy_img), \
             patch.object(epp, "_ocr_image_with_osd", return_value=ocr_text):
            records = parser.parse_sebi_reg33_pdf(pdf_bytes, symbol="TESTHOLD")

        assert len(records) == 1
        rec = records[0]
        assert rec.period_end_date == "2026-09-30"
        assert rec.raw_fact_details.get("unit_detected") == "lakh"
        assert abs(rec.revenue - 74.4244) < 0.01
        assert abs(rec.net_profit - 875.5636) < 0.01

    def test_integer_table_dot_thousands_and_right_border_bracket_ocr(self):
        """
        Verifies:
        1. OCR comma-as-dot repair ('77.435', '1.720]') in integer-only Indian Lakhs tables
        2. Right-edge table border stripping ('76,086]', '1,720]')
        3. Horizontal-only whitespace normalization ('6,150\\n11' not merged into '6,150.11')
        """
        import io
        from unittest.mock import patch
        from PIL import Image
        import PyPDF2
        import app.data_providers.exchange_pdf_parser as epp

        writer = PyPDF2.PdfWriter()
        writer.add_blank_page(width=600, height=840)
        writer.add_blank_page(width=600, height=840)
        buf = io.BytesIO()
        writer.write(buf)
        pdf_bytes = buf.getvalue()

        ocr_text = """TEST TYRES INDIA LIMITED
STATEMENT OF STANDALONE UNAUDITED FINANCIAL RESULTS FOR THE QUARTER AND HALF YEAR ENDED SEPTEMBER 30, 2026
(Rs. In Lakhs)
1 | Revenue from operations | 76,086] | 77.435 | 59.646 | 153.521 | 125,268 | 247.588|
2 | Other Income | 459 | 582 | 454 | 1,041 | 921 | 1,870
Total Income | 76,545 | 78,017 | 60,100 | 154,562 | 126,189 | 249,458
3 | Total expenses | 74.209 | 77,965 | 58,348 | 152,174 | 122,541 | 238,965
6 | Profit before tax | 2,336 | 870 | 1,752 | 3,206 | 3,648 | 8,316
8 | Profit/(loss) for the period/ year | 1.720] | 651 | 1,307 | 2,371 | 2,718 | 6,150
11 | (a) Basic (Rs.) | 7.46 | 2.82 | 5.67 | 10.28 | 11.78 | 26.66
"""
        parser = ExchangePdfParser()
        dummy_img = Image.new("RGB", (800, 1000))
        with patch.object(epp, "_OCR_AVAILABLE", True), \
             patch.object(epp, "_HAS_PDFTOPPM", True), \
             patch.object(epp, "_render_page_image_fast", return_value=dummy_img), \
             patch.object(epp, "_ocr_image_with_osd", return_value=ocr_text):
            records = parser.parse_sebi_reg33_pdf(pdf_bytes, symbol="TESTTYRE")

        assert len(records) == 1
        rec = records[0]
        assert rec.period_end_date == "2026-09-30"
        assert abs(rec.revenue - 760.86) < 0.01
        assert abs(rec.net_profit - 17.20) < 0.01
        assert abs(rec.eps - 7.46) < 0.01

    def test_large_mediabox_dynamic_dpi_and_wrapped_header_col0(self):
        """
        Verifies:
        1. _render_page_image_fast scales huge MediaBox (1567x2219 pts) down to 72 DPI with -gray and >=20s timeout
           so pdftoppm never blows up to 20MP and times out.
        2. Wrapped 2-date header ('30-Sep-2026 30-Jun-2026') with 6-column rows picks Col 0 (Q2 Sep 2026)
           instead of Col 5 (H1 Sep 2025) via stale nums[-num_cols] slicing.
        """
        import io
        from unittest.mock import patch, MagicMock
        from PIL import Image
        import PyPDF2
        import app.data_providers.exchange_pdf_parser as epp

        recorded_cmds = []
        recorded_timeouts = []

        def fake_run(cmd, capture_output=True, timeout=None, check=False):
            recorded_cmds.append(cmd)
            recorded_timeouts.append(timeout)
            # Create the expected PNG file at cmd[-1] + ".png"
            out_png = cmd[-1] + ".png"
            Image.new("L", (100, 140), 255).save(out_png)
            m = MagicMock()
            m.returncode = 0
            return m

        with patch.object(epp, "_OCR_AVAILABLE", True), \
             patch.object(epp, "_HAS_PDFTOPPM", True), \
             patch.object(epp.subprocess, "run", side_effect=fake_run):
            img = epp._render_page_image_fast("/tmp/fake.pdf", 2, timeout=8.0, dpi=175, page_size=(1567.0, 2219.0))

        assert img is not None
        assert recorded_cmds and "-gray" in recorded_cmds[0]
        r_idx = recorded_cmds[0].index("-r")
        assert int(recorded_cmds[0][r_idx + 1]) == 72
        assert recorded_timeouts[0] >= 20.0

        writer = PyPDF2.PdfWriter()
        writer.add_blank_page(width=600, height=840)
        writer.add_blank_page(width=600, height=840)
        buf = io.BytesIO()
        writer.write(buf)
        pdf_bytes = buf.getvalue()

        ocr_text = """TEST WRAPPED HEADER LTD
STANDALONE UNAUDITED FINANCIAL RESULTS FOR QUARTER ENDED 30TH SEPTEMBER 2026
(Amount in Rs./lakhs)
30-Sep-2026 30-Jun-2026
Total Income (I+II) 7,442.44 0.20 5,962.53 7,442.64 5,962.71 13,549.21
Total Expenses 61.33 50.61 68.50 111.94 107.62 371.01
Profit/(Loss) before tax 87,608.84 (50.41) 5,894.03 87,558.43 5,855.09 13,160.84
Profit/(Loss) after tax 87,556.36 (49.49) 5,882.01 87,506.87 5,843.83 13,135.77
"""
        parser = ExchangePdfParser()
        dummy_img = Image.new("RGB", (800, 1000))
        with patch.object(epp, "_OCR_AVAILABLE", True), \
             patch.object(epp, "_HAS_PDFTOPPM", True), \
             patch.object(epp, "_render_page_image_fast", return_value=dummy_img), \
             patch.object(epp, "_ocr_image_with_osd", return_value=ocr_text):
            recs = parser.parse_sebi_reg33_pdf(pdf_bytes, symbol="TESTWRAP")

        assert len(recs) == 1
        assert abs(recs[0].revenue - 74.4244) < 0.01
        assert abs(recs[0].net_profit - 875.5636) < 0.01
