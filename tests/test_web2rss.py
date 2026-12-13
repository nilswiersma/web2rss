"""Offline tests: run with `python -m unittest discover -s tests -v`."""
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIX = Path(__file__).resolve().parent / "fixtures"
SCRIPT = ROOT / "scripts" / "web2rss.py"

CONFIG = f"""
site:
  title: Test feeds
  base_url: https://example.org/feeds
feeds:
  - id: bulletins
    title: Bulletins
    url: file://{FIX}/bulletin_index.html
    items: 'table:has(th:-soup-contains("Security patch level")) tr:has(> td)'
    fields:
      month:     {{column: Bulletin}}
      href:      {{column: Bulletin, selector: a, attr: href}}
      published: {{column: Published}}
      spl:       {{column: Patch level, separator: ", "}}
    item:
      title: "Bulletin {{month}} (SPL {{spl}})"
      link: "{{href}}"
      strip_query: true
      date: "{{published}}"
      date_format: "%B %d, %Y"
      description: "<p>{{month}}</p>{{details}}<p>n={{details_count}}</p>"
    details:
      regex: '\\bCVE-\\d{{4}}-\\d{{4,7}}\\b'
      limit: 2
      sort: true
      link: "https://www.cve.org/CVERecord?id={{match}}"
  - id: blog
    url: file://{FIX}/blog.html
    items: article
    fields:
      headline: h2
      href: {{selector: "h2 a", attr: href}}
      when: {{selector: time, attr: datetime}}
      summary: p
    item:
      title: "{{headline}}"
      link: "{{href}}"
      date: "{{when}}"
  - id: broken
    url: file://{FIX}/blog.html
    items: ".does-not-exist"
    fields: {{x: p}}
    item: {{title: "{{x}}"}}
"""


def run(args, cwd):
    return subprocess.run([sys.executable, "-I", str(SCRIPT), *args], cwd=cwd,
                          capture_output=True, text=True)


class Web2RssTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        (cls.tmp / "feeds.yml").write_text(CONFIG, encoding="utf-8")
        out = cls.tmp / "public"
        out.mkdir()
        (out / "broken.xml").write_text("<previous/>")  # must survive failure
        (out / "removed-feed.xml").write_text("<old/>")  # must be pruned
        cls.proc = run(["-o", "public", "--prune"], cls.tmp)
        cls.out = out

    def items(self, fid):
        root = ET.parse(self.out / f"{fid}.xml").getroot()
        return root, root.find("channel").findall("item")

    def test_exit_code_reports_failed_feed(self):
        self.assertEqual(self.proc.returncode, 1, self.proc.stderr)
        self.assertIn("FAIL [broken]", self.proc.stderr)

    def test_failed_feed_keeps_previous_file(self):
        self.assertEqual((self.out / "broken.xml").read_text(), "<previous/>")

    def test_prune(self):
        self.assertFalse((self.out / "removed-feed.xml").exists())

    def test_table_feed(self):
        root, items = self.items("bulletins")
        self.assertEqual([i.findtext("title") for i in items], [
            "Bulletin December 2026 (SPL 2026-12-01, 2026-12-05)",
            "Bulletin November 2026 (SPL 2026-11-05)",
            "Bulletin October 2026 (SPL 2026-10-05)",
            "Bulletin September 2026 (SPL 2026-09-01, 2026-09-05)",
            "Bulletin August 2015 (SPL N/A)"])  # undated row goes last
        self.assertEqual(items[2].findtext("link"),
                         "file:///docs/security/bulletin/pixel/2026/2026-10-01")
        self.assertTrue(items[3].findtext("link").endswith("#bulletin-september-2026-spl-2026-09-01-2026-09-05"))
        self.assertEqual(items[1].findtext("pubDate"), "Tue, 10 Nov 2026 00:00:00 +0000")
        self_link = root.find("channel/{http://www.w3.org/2005/Atom}link")
        self.assertEqual(self_link.get("href"), "https://example.org/feeds/bulletins.xml")

    def test_details(self):
        _, items = self.items("bulletins")
        d0 = items[1].findtext("description")
        self.assertIn("CVE-2025-48543</a>, <a", d0)  # sorted, deduplicated
        self.assertEqual(d0.count("CVE-2026-0012</a>"), 1)
        self.assertIn("n=2", d0)
        self.assertIn("n=</p>", items[2].findtext("description"))  # beyond limit

    def test_list_feed_and_default_description(self):
        _, items = self.items("blog")
        self.assertEqual([i.findtext("title") for i in items],
                         ["Second post & more", "First post"])
        self.assertEqual(items[0].findtext("pubDate"), "Fri, 20 Nov 2026 08:30:00 +0000")
        self.assertIn("Summary B", items[0].findtext("description"))

    def test_index_and_opml(self):
        index = (self.out / "index.html").read_text()
        self.assertIn("bulletins.xml", index)
        self.assertIn("last run failed", index)
        opml = ET.parse(self.out / "feeds.opml").getroot()
        urls = [o.get("xmlUrl") for o in opml.iter("outline")]
        self.assertIn("https://example.org/feeds/blog.xml", urls)
        self.assertTrue((self.out / ".nojekyll").exists())

    def test_rerun_is_deterministic(self):
        before = {p.name: p.read_bytes() for p in self.out.iterdir() if p.is_file()}
        run(["-o", "public", "--prune"], self.tmp)
        after = {p.name: p.read_bytes() for p in self.out.iterdir() if p.is_file()}
        self.assertEqual(before, after)

    def test_print_mode(self):
        p = run(["--only", "blog", "--print"], self.tmp)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("headline = 'First post'", p.stdout)


if __name__ == "__main__":
    unittest.main()
