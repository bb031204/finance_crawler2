import unittest

import lxml.html as lh

from edgar_8k import (accepted_eastern, decide, has_window_filing, index_sic, lead_excerpt, name_score,
                      submission_rows, visible_text, window_names)

START, END = "2013-01-02", "2017-12-08"


class Edgar8kTests(unittest.TestCase):
    def test_name_score_ignores_legal_suffixes_and_case(self):
        self.assertEqual(name_score("AAON, Inc.", "AAON INC"), 1.0)
        self.assertEqual(name_score("Arch Capital Group Ltd.", "ARCH CAPITAL GROUP LTD."), 1.0)
        self.assertLess(name_score("Aceto Corporation", "Adicet Bio, Inc."), 0.6)
        self.assertEqual(name_score("", "Apple Inc."), 0.0)

    def test_window_names_keep_only_overlapping_former_names(self):
        data = {"name": "Axon Enterprise, Inc.", "formerNames": [
            {"name": "TASER International Inc", "from": "2001-01-01", "to": "2017-04-05"},
            {"name": "Old Shell Co", "from": "1990-01-01", "to": "1999-01-01"}]}
        self.assertEqual(window_names(data, START, END), ["Axon Enterprise, Inc.", "TASER International Inc"])
        renamed_later = {"name": "COHERENT CORP.", "formerNames": [{"name": "II-VI INC", "from": "1994-01-01", "to": "2022-09-08"}]}
        self.assertEqual(window_names(renamed_later, START, END), ["II-VI INC"])

    def test_window_filing_uses_recent_and_history_files(self):
        self.assertTrue(has_window_filing({"filings": {"recent": {"filingDate": ["2015-03-01"]}, "files": []}}, START, END))
        self.assertTrue(has_window_filing({"filings": {"recent": {"filingDate": ["2020-01-01"]},
                                                       "files": [{"filingFrom": "2010-01-01", "filingTo": "2014-01-01"}]}}, START, END))
        self.assertFalse(has_window_filing({"filings": {"recent": {"filingDate": ["2019-01-01"]}, "files": []}}, START, END))

    def test_decide_rejects_reused_ticker_and_reports_conflicts(self):
        reused = decide({"1": {"sec_current_ticker"}}, {"1": {"window": True, "names": ["Adicet Bio, Inc."]}}, "Aceto Corporation")
        self.assertEqual((reused["status"], reused["reason"], reused["cik"]), ("unresolved", "name_mismatch", None))
        ok = decide({"1": {"sec_current_ticker"}}, {"1": {"window": True, "names": ["APPLE INC"]}}, "Apple Inc.")
        self.assertEqual((ok["status"], ok["cik"]), ("verified", "1"))
        agree = decide({"1": {"sec_current_ticker", "sec_window_filer_name"}}, {"1": {"window": True, "names": ["X"]}}, "")
        self.assertEqual((agree["status"], agree["reason"]), ("verified", "sources_agree"))
        stale = decide({"1": {"sec_current_ticker"}}, {"1": {"window": False, "names": ["APPLE INC"]}}, "Apple Inc.")
        self.assertEqual(stale["reason"], "no_filing_in_window")
        both = decide({"1": {"sec_window_filer_name"}, "2": {"sec_window_filer_name"}},
                      {"1": {"window": True, "names": ["Same Name Inc"]}, "2": {"window": True, "names": ["Same Name Corp"]}}, "Same Name")
        self.assertEqual((both["status"], both["cik"]), ("conflict", None))
        tie = decide({"1": {"sec_current_ticker", "sec_window_filer_name"}, "2": {"sec_window_filer_name"}},
                     {"1": {"window": True, "names": ["Alphabet Inc."]}, "2": {"window": True, "names": ["Alphabet Holding Company"]}}, "Alphabet Inc.")
        self.assertEqual((tie["status"], tie["reason"], tie["cik"]), ("verified", "sources_agree_tiebreak", "1"))
        self.assertEqual(decide({}, {}, "Apple")["reason"], "no_candidate")

    def test_submission_rows_filters_forms_dates_and_parses_items(self):
        columns = {"accessionNumber": ["0000320193-15-000001", "0000320193-15-000002", "0000320193-19-000003"],
                   "filingDate": ["2015-01-27", "2015-02-01", "2019-01-01"], "form": ["8-K", "10-Q", "8-K"],
                   "items": ["2.02,9.01", "", "7.01"], "acceptanceDateTime": ["2015-01-27T16:31:00.000Z", None, None],
                   "primaryDocument": ["d8k.htm", "q.htm", "x.htm"]}
        rows = submission_rows(columns, "0000320193", START, END)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["items"], ["2.02", "9.01"])
        with self.assertRaises(ValueError):
            submission_rows(dict(columns, form=["8-K"]), "0000320193", START, END)

    def test_accepted_time_is_us_eastern_with_dst(self):
        self.assertEqual(accepted_eastern("2017-02-01 16:05:12"), "2017-02-01T16:05:12-05:00")
        self.assertEqual(accepted_eastern("2017-07-25 16:30:00"), "2017-07-25T16:30:00-04:00")

    def test_lead_excerpt_skips_cover_page_and_is_bounded(self):
        main = "UNITED STATES SECURITIES AND EXCHANGE COMMISSION\nFORM 8-K\nCURRENT REPORT\nItem 2.02 Results of Operations. " + "Revenue rose. " * 300
        text, status = lead_excerpt(main, True)
        self.assertEqual(status, "ok"); self.assertTrue(text.startswith("Item 2.02")); self.assertLessEqual(len(text), 2000)
        self.assertEqual(lead_excerpt("FORM 8-K cover only", True), (None, "no_item_heading"))
        exhibit, status = lead_excerpt("Exhibit 99.1\nApple Reports First Quarter Results. Revenue grew strongly in the quarter, the company said today.", False)
        self.assertEqual(status, "ok"); self.assertTrue(exhibit.startswith("Apple Reports"))
        self.assertEqual(lead_excerpt("Exhibit 99.1 short", False), (None, "too_short"))

    def test_document_choice_prefers_labelled_press_release_and_skips_statements(self):
        from sec_documents import FilingDocument
        from edgar_8k import choose_document
        main = FilingDocument(1, "8-K", "8-K", "d8k.htm")
        press = FilingDocument(2, "EX-99.1", "PRESS RELEASE", "ex991.htm")
        audit = FilingDocument(3, "EX-99.1", "AUDITED FINANCIAL STATEMENTS", "ex991.htm")
        blank = FilingDocument(4, "EX-99.1", "", "ex991.htm")
        self.assertEqual(choose_document(main, [audit, press], ["2.01"]), (press, False))
        self.assertEqual(choose_document(main, [audit], ["1.01", "2.01", "9.01"]), (main, True))
        self.assertEqual(choose_document(main, [blank], ["2.02", "9.01"]), (blank, False))
        self.assertEqual(choose_document(main, [blank], ["5.02"]), (main, True))
        self.assertEqual(choose_document(main, [], ["8.01"]), (main, True))

    def test_acceptance_cross_check_and_canonical_index(self):
        from edgar_8k import accepted_consistent, index_url
        self.assertTrue(accepted_consistent("2017-10-20T12:10:50-04:00", "2017-10-20T16:10:50.000Z"))
        self.assertFalse(accepted_consistent("2017-10-20T12:10:50-04:00", "2017-10-20T12:10:50.000Z"))
        self.assertIsNone(accepted_consistent("2017-10-20T12:10:50-04:00", None))
        self.assertEqual(index_url("0000002034", "0001144204-17-055967"),
                         "https://www.sec.gov/Archives/edgar/data/2034/000114420417055967/0001144204-17-055967-index.htm")

    def test_exhibit_page_headers_are_stripped(self):
        text, status = lead_excerpt("2 v474009_ex99-1.htm\nEXHIBIT 99.1\nExhibit 99.1\nACETO Corporation reported fiscal results today, with revenue rising across all segments of the business.", False)
        self.assertEqual(status, "ok"); self.assertTrue(text.startswith("ACETO Corporation"))

    def test_index_sic_and_visible_text(self):
        acronym = lh.fromstring('<html><p class="identInfo"><acronym title="Standard Industrial Code">SIC</acronym>: <a>5122</a></p></html>')
        self.assertEqual(index_sic(acronym), "5122")
        tree = lh.fromstring('<html><div class="companyInfo"><p class="identInfo">IRS No.: 942404110 | SIC: <a>3571</a> Electronic Computers</p></div></html>')
        self.assertEqual(index_sic(tree), "3571")
        self.assertIsNone(index_sic(lh.fromstring("<html><p>nothing</p></html>")))
        text = visible_text(b"<html><head><title>x</title><script>bad()</script></head><body><p>Item 2.02</p><p>Results&nbsp;up</p></body></html>")
        self.assertEqual(text, "Item 2.02\nResults up")


if __name__ == "__main__":
    unittest.main()
