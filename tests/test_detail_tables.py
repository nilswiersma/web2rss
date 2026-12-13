"""Tests for details.tables (structured CVE tables)."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import web2rss  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures"
ASB_CFG = {
    "scope": ".devsite-article-body", "key_column": "CVE",
    "section_heading": "h2", "section_regex": r"(\d{4}-\d{2}-\d{2}) security patch level",
    "section_label": "Patch level {0}", "group_heading": "h3",
    "columns": ["Type", "Severity", "Subcomponent", "Updated AOSP", "References"],
    "summary_column": "Severity", "link": "https://www.cve.org/CVERecord?id={match}",
}
PIXEL_CFG = {k: v for k, v in ASB_CFG.items()
             if k not in ("section_heading", "section_regex", "section_label")}


class DetailTablesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.asb = web2rss.render_detail_tables(
            (FIX / "asb_detail.html").read_text(), "https://source.android.com/x", ASB_CFG)
        cls.px = web2rss.render_detail_tables(
            (FIX / "pixel_detail.html").read_text(), "https://source.android.com/y", PIXEL_CFG)

    def test_counts_and_summary(self):
        _, n, summary = self.asb
        self.assertEqual(n, 3)  # 58860 counted once despite the Play table
        self.assertEqual(summary, "3 CVEs · Critical 1 · High 2")
        self.assertEqual(self.px[2], "3 CVEs · Critical 2 · Moderate 1")

    def test_sections_and_groups(self):
        h = self.asb[0]
        self.assertIn("<h3>Patch level 2026-12-01 (2)</h3>", h)
        self.assertIn("<h3>Patch level 2026-12-05 (1)</h3>", h)
        self.assertLess(h.index("<h4>Framework</h4>"), h.index("<h4>Google Play system updates</h4>"))
        self.assertLess(h.index("2026-12-01"), h.index("<h4>Arm components</h4>"))
        self.assertNotIn("Navigation", h)          # outside scope
        self.assertNotIn("CVE-2000-0001", h)       # nav table ignored
        self.assertNotIn("CVE-2026-59599", h)      # Versions notes ignored
        self.assertNotIn("Abbreviation", h)        # FAQ table ignored

    def test_columns_order_and_blank_column_dropped(self):
        h = self.asb[0]
        self.assertIn("<tr><th>CVE</th><th>Type</th><th>Severity</th>"
                      "<th>Updated AOSP versions</th><th>References</th></tr>", h)
        self.assertIn("<tr><th>CVE</th><th>Severity</th><th>Subcomponent</th>"
                      "<th>References</th></tr>", h)

    def test_links_and_anchors(self):
        h = self.asb[0]
        self.assertIn('<a href="https://www.cve.org/CVERecord?id=CVE-2026-58860">', h)
        self.assertIn('<a href="https://android.googlesource.com/a">A-503541238</a> '
                      '[<a href="https://android.googlesource.com/b">2</a>]', h)
        self.assertIn("<td>A-551963344 *</td>", h)  # in-page anchor unwrapped
        self.assertNotIn("#asterisk", h)

    def test_rowspan_rows_merge(self):
        h = self.asb[0]
        row = h[h.index("id=CVE-2026-59054"):]
        row = row[: row.index("</tr>")]
        self.assertIn("<td>ID</td><td>Critical</td><td>17</td>", row)
        self.assertIn("A-514736436</a><br><a", row)

    def test_pixel_groups(self):
        h = self.px[0]
        self.assertNotIn("<h3>", h)  # no patch-level sections configured
        self.assertIn("<h4>Kernel</h4>", h)
        self.assertIn("<h4>Pixel</h4>", h)
        self.assertNotIn("Functional", h)

    def test_no_tables(self):
        self.assertEqual(web2rss.render_detail_tables("<p>none</p>", "u", ASB_CFG), ("", 0, ""))


if __name__ == "__main__":
    unittest.main()
