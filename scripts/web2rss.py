#!/usr/bin/env python3
"""web2rss: turn web pages into RSS 2.0 feeds, driven by a YAML config.

For each feed in the config:
  1. fetch the page,
  2. select item elements with a CSS selector,
  3. extract named fields per item (CSS selector, table column, attribute, regex),
  4. render title/link/date/description from templates using those fields,
  5. optionally fetch each item's linked page and collect regex matches,
  6. write <out>/<id>.xml.

It also writes index.html and feeds.opml listing every feed.

Output is deterministic (no "generated at" timestamps), so files only change
when the source content does. A feed that fails keeps its previous file.
"""
from __future__ import annotations

import argparse
import hashlib
import html
import re
import string
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit

import requests
import yaml
from bs4 import BeautifulSoup, Tag
from dateutil import parser as dateparser
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

ATOM_NS = "http://www.w3.org/2005/Atom"
DEFAULT_UA = "web2rss/1.0 (+https://github.com/)"
ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
class ConfigError(Exception):
    pass


def load_config(path: Path) -> dict:
    cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    feeds = cfg.get("feeds")
    if not isinstance(feeds, list) or not feeds:
        raise ConfigError("config needs a non-empty 'feeds' list")
    seen = set()
    for i, f in enumerate(feeds):
        where = f"feeds[{i}]"
        for key in ("id", "url", "items", "fields", "item"):
            if key not in f:
                raise ConfigError(f"{where}: missing '{key}'")
        if not ID_RE.match(f["id"]):
            raise ConfigError(f"{where}: id must match {ID_RE.pattern}")
        if f["id"] in seen:
            raise ConfigError(f"{where}: duplicate id '{f['id']}'")
        seen.add(f["id"])
        if "title" not in f["item"]:
            raise ConfigError(f"{where}.item: missing 'title' template")
    cfg.setdefault("site", {})
    return cfg


# --------------------------------------------------------------------------- #
# Fetching
# --------------------------------------------------------------------------- #
def make_session(user_agent: str) -> requests.Session:
    s = requests.Session()
    retry = Retry(total=4, backoff_factor=2,
                  status_forcelist=(429, 500, 502, 503, 504),
                  allowed_methods=("GET",))
    s.mount("https://", HTTPAdapter(max_retries=retry))
    s.mount("http://", HTTPAdapter(max_retries=retry))
    s.headers["User-Agent"] = user_agent
    return s


def fetch(session: requests.Session, url: str, headers: dict | None = None) -> str:
    if url.startswith("file://"):  # for offline tests / authoring
        return Path(url[len("file://"):]).read_text(encoding="utf-8")
    r = session.get(url, timeout=30, headers=headers or {})
    r.raise_for_status()
    r.encoding = r.encoding or r.apparent_encoding
    return r.text


# --------------------------------------------------------------------------- #
# Extraction
# --------------------------------------------------------------------------- #
def clean(text: str) -> str:
    return " ".join(text.split())


def clean_sep(text: str, sep: str) -> str:
    """Join the text pieces of an element (split at tags) with `sep`."""
    parts = [clean(t) for t in text.split("\x1f")]
    return sep.join(t for t in parts if t)


class HeaderCache:
    """Maps a table to its lower-cased header texts, for `column:` lookups."""

    def __init__(self):
        self._cache: dict[int, list[str]] = {}

    def headers(self, table: Tag) -> list[str]:
        key = id(table)
        if key not in self._cache:
            hdr = None
            for tr in table.find_all("tr"):
                if tr.find("th"):
                    hdr = tr
                    break
            hdr = hdr or table.find("tr")
            self._cache[key] = ([clean(c.get_text(" ")).lower()
                                 for c in hdr.find_all(["th", "td"], recursive=False)]
                                if hdr else [])
        return self._cache[key]


def extract_field(el: Tag, spec, headers: HeaderCache) -> str:
    """Field spec: a CSS selector string, or a dict with
    selector / column / attr / regex / group / default."""
    if isinstance(spec, str):
        spec = {"selector": spec}
    default = str(spec.get("default", ""))
    node: Tag | None = el

    col = spec.get("column")
    if col is not None:
        cells = el.find_all(["td", "th"], recursive=False)
        if isinstance(col, int):
            idx = col
        else:
            table = el.find_parent("table")
            hdrs = headers.headers(table) if table else []
            want = str(col).lower()
            idx = next((i for i, h in enumerate(hdrs) if want in h), None)
            if idx is None:
                raise ValueError(f"column '{col}' not found in headers {hdrs}")
        node = cells[idx] if idx < len(cells) else None

    sel = spec.get("selector")
    if sel and node is not None:
        node = node.select_one(sel)
    if node is None:
        return default

    attr = spec.get("attr")
    sep = str(spec.get("separator", " "))
    value = node.get(attr, "") if attr else clean_sep(node.get_text("\x1f"), sep)
    if isinstance(value, list):
        value = " ".join(value)

    rx = spec.get("regex")
    if rx:
        m = re.search(rx, value)
        if not m:
            return default
        group = spec.get("group", 1 if m.groups() else 0)
        value = m.group(group) or ""
    return value.strip() or default


class _Blank(dict):
    def __missing__(self, key):
        return ""


def render(template: str, values: dict) -> str:
    return string.Formatter().vformat(template, (), _Blank(values))


def parse_date(text: str, fmt: str | None) -> datetime | None:
    if not text:
        return None
    try:
        dt = (datetime.strptime(text, fmt) if fmt
              else dateparser.parse(text, fuzzy=False))
    except (ValueError, OverflowError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def strip_query(url: str) -> str:
    p = urlsplit(url)
    return urlunsplit((p.scheme, p.netloc, p.path, "", ""))


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:80]


# --------------------------------------------------------------------------- #
# Feed building
# --------------------------------------------------------------------------- #
@dataclass
class Item:
    title: str
    link: str
    guid: str
    date: datetime | None
    description: str
    fields: dict = field(default_factory=dict)


@dataclass
class FeedResult:
    cfg: dict
    items: list[Item] = field(default_factory=list)
    error: str | None = None
    warnings: list[str] = field(default_factory=list)


def default_description(values: dict, field_names: list[str]) -> str:
    rows = "".join(
        f"<tr><th align='left'>{html.escape(k)}</th><td>{html.escape(values[k])}</td></tr>"
        for k in field_names if values.get(k))
    return f"<table>{rows}</table>{{details}}"


def details_html(matches: list[str], link_tpl: str | None) -> str:
    if not matches:
        return ""
    if link_tpl:
        parts = [f'<a href="{html.escape(render(link_tpl, {"match": m}))}">'
                 f"{html.escape(m)}</a>" for m in matches]
    else:
        parts = [html.escape(m) for m in matches]
    return "<p>" + ", ".join(parts) + "</p>"


def build_items(fc: dict, page_html: str, session: requests.Session,
                res: FeedResult) -> list[Item]:
    soup = BeautifulSoup(page_html, "html.parser")
    elements = soup.select(fc["items"])
    if not elements:
        raise RuntimeError(f"item selector matched nothing: {fc['items']!r}")

    tpl = fc["item"]
    headers = HeaderCache()
    field_names = list(fc["fields"].keys())
    items: list[Item] = []

    for el in elements:
        values = {name: extract_field(el, spec, headers)
                  for name, spec in fc["fields"].items()}
        if not any(values.values()):
            continue
        title = clean(render(tpl["title"], values))
        if not title:
            continue

        raw_link = render(tpl.get("link", ""), values).strip()
        link = urljoin(fc["url"], raw_link) if raw_link else ""
        if link and tpl.get("strip_query", False):
            link = strip_query(link)
        if not link:
            link = f"{fc['url']}#{slugify(title)}"

        guid = render(tpl["guid"], values) if tpl.get("guid") else link
        date_text = render(tpl.get("date", ""), values).strip()
        date = parse_date(date_text, tpl.get("date_format"))
        if date_text and date is None:
            res.warnings.append(f"unparsed date {date_text!r} for {title!r}")

        items.append(Item(title=title, link=link, guid=guid, date=date,
                          description="", fields=values))

    if not items:
        raise RuntimeError("0 items extracted (check 'fields' / 'item.title')")

    # Sort newest first; items without a date keep page order, after the rest.
    if fc.get("sort", "date") == "date":
        dated = sorted((i for i in items if i.date), key=lambda i: i.date, reverse=True)
        items = dated + [i for i in items if not i.date]
    items = items[: int(fc.get("max_items", 50))]

    # Optional: fetch each item's page and collect regex matches.
    det = fc.get("details") or {}
    det_limit = int(det.get("limit", 0)) if det else 0
    det_rx = re.compile(det["regex"]) if det.get("regex") else None

    desc_tpl = tpl.get("description")
    for n, it in enumerate(items):
        esc = {k: html.escape(v) for k, v in it.fields.items()}
        esc.update(title=html.escape(it.title), link=html.escape(it.link),
                   details="", details_count="")
        if det_rx and n < det_limit and "#" not in it.link:
            try:
                text = BeautifulSoup(fetch(session, it.link), "html.parser").get_text(" ")
                found = [m.group(0) for m in det_rx.finditer(text)]
                uniq = list(dict.fromkeys(found))
                if det.get("sort"):
                    uniq.sort()
                esc["details"] = details_html(uniq, det.get("link"))
                esc["details_count"] = str(len(uniq))
            except Exception as e:  # one bad detail page must not drop the feed
                res.warnings.append(f"details fetch failed for {it.link}: {e}")
        it.description = render(desc_tpl or default_description(it.fields, field_names), esc)
    return items


def build_rss(fc: dict, items: list[Item], base_url: str | None) -> bytes:
    ET.register_namespace("atom", ATOM_NS)
    rss = ET.Element("rss", version="2.0")
    ch = ET.SubElement(rss, "channel")
    ET.SubElement(ch, "title").text = fc.get("title", fc["id"])
    ET.SubElement(ch, "link").text = fc.get("link", fc["url"])
    ET.SubElement(ch, "description").text = fc.get(
        "description", f"Scraped from {fc['url']}")
    ET.SubElement(ch, "language").text = fc.get("language", "en")
    if base_url:
        ET.SubElement(ch, f"{{{ATOM_NS}}}link", href=f"{base_url}/{fc['id']}.xml",
                      rel="self", type="application/rss+xml")
    ET.SubElement(ch, "generator").text = "web2rss"
    dates = [i.date for i in items if i.date]
    if dates:
        ET.SubElement(ch, "lastBuildDate").text = format_datetime(max(dates))

    for i in items:
        e = ET.SubElement(ch, "item")
        ET.SubElement(e, "title").text = i.title
        ET.SubElement(e, "link").text = i.link
        ET.SubElement(e, "guid", isPermaLink=str(i.guid == i.link).lower()).text = i.guid
        if i.date:
            ET.SubElement(e, "pubDate").text = format_datetime(i.date)
        for cat in fc.get("categories", []):
            ET.SubElement(e, "category").text = cat
        if i.description:
            ET.SubElement(e, "description").text = i.description

    ET.indent(rss)
    return ET.tostring(rss, encoding="utf-8", xml_declaration=True) + b"\n"


def write_if_changed(path: Path, data: bytes) -> bool:
    if path.exists() and path.read_bytes() == data:
        return False
    path.write_bytes(data)
    return True


# --------------------------------------------------------------------------- #
# Index + OPML
# --------------------------------------------------------------------------- #
def read_feed_summary(path: Path) -> tuple[str, str]:
    """(newest item title, newest pubDate) from an existing feed file."""
    try:
        ch = ET.parse(path).getroot().find("channel")
        first = ch.find("item") if ch is not None else None
        if first is None:
            return "", ""
        return first.findtext("title", ""), first.findtext("pubDate", "")
    except (ET.ParseError, OSError):
        return "", ""


def build_index(cfg: dict, results: list[FeedResult], out: Path) -> bytes:
    site = cfg["site"]
    title = html.escape(site.get("title", "RSS feeds"))
    rows = []
    for r in results:
        fc = r.cfg
        newest, when = read_feed_summary(out / f"{fc['id']}.xml")
        status = ('<span class="err">last run failed</span>' if r.error
                  else "")
        rows.append(
            "<tr>"
            f"<td><a href='{fc['id']}.xml'><b>{html.escape(fc.get('title', fc['id']))}</b></a>"
            f"<br><small><a href='{html.escape(fc['url'])}'>{html.escape(fc['url'])}</a></small></td>"
            f"<td>{html.escape(newest)}<br><small>{html.escape(when)}</small> {status}</td>"
            "</tr>")
    links = "".join(
        f'<link rel="alternate" type="application/rss+xml" '
        f'title="{html.escape(r.cfg.get("title", r.cfg["id"]))}" href="{r.cfg["id"]}.xml">'
        for r in results)
    doc = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>{links}
<style>
body{{font:15px/1.5 system-ui,sans-serif;max-width:900px;margin:2rem auto;padding:0 1rem;color:#222}}
table{{border-collapse:collapse;width:100%}}td{{padding:.6rem;border-bottom:1px solid #ddd;vertical-align:top}}
small{{color:#666;word-break:break-all}}.err{{color:#b00020;font-weight:600}}a{{color:#0b57d0}}
@media(prefers-color-scheme:dark){{body{{background:#121212;color:#ddd}}td{{border-color:#333}}small{{color:#999}}a{{color:#8ab4f8}}}}
</style></head><body>
<h1>{title}</h1>
<p>{len(results)} feeds &middot; <a href="feeds.opml">OPML</a> (import all into a feed reader)</p>
<table>{''.join(rows)}</table>
</body></html>
"""
    return doc.encode("utf-8")


def build_opml(cfg: dict, base_url: str | None) -> bytes:
    opml = ET.Element("opml", version="2.0")
    head = ET.SubElement(opml, "head")
    ET.SubElement(head, "title").text = cfg["site"].get("title", "RSS feeds")
    body = ET.SubElement(opml, "body")
    for fc in cfg["feeds"]:
        xml_url = f"{base_url}/{fc['id']}.xml" if base_url else f"{fc['id']}.xml"
        ET.SubElement(body, "outline", type="rss", text=fc.get("title", fc["id"]),
                      title=fc.get("title", fc["id"]), xmlUrl=xml_url,
                      htmlUrl=fc.get("link", fc["url"]))
    ET.indent(opml)
    return ET.tostring(opml, encoding="utf-8", xml_declaration=True) + b"\n"


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def run_feed(fc: dict, session: requests.Session) -> FeedResult:
    res = FeedResult(cfg=fc)
    try:
        page = fetch(session, fc["url"], fc.get("headers"))
        res.items = build_items(fc, page, session, res)
    except Exception as e:  # one broken feed must not take the others down
        res.error = f"{type(e).__name__}: {e}"
    return res


def main() -> int:
    ap = argparse.ArgumentParser(description="Turn web pages into RSS feeds.")
    ap.add_argument("-c", "--config", type=Path, default=Path("feeds.yml"))
    ap.add_argument("-o", "--out", type=Path, default=Path("public"))
    ap.add_argument("--base-url", help="public URL of the output dir "
                    "(overrides site.base_url), e.g. https://me.github.io/feeds")
    ap.add_argument("--only", action="append", metavar="ID",
                    help="build only this feed id (repeatable)")
    ap.add_argument("--print", dest="print_items", action="store_true",
                    help="print extracted items instead of writing files "
                         "(for writing selectors)")
    ap.add_argument("--prune", action="store_true",
                    help="delete <id>.xml files for feeds no longer in the config")
    args = ap.parse_args()

    try:
        cfg = load_config(args.config)
    except (ConfigError, yaml.YAMLError, OSError) as e:
        print(f"config error: {e}", file=sys.stderr)
        return 2

    base_url = (args.base_url or cfg["site"].get("base_url") or "").rstrip("/") or None
    session = make_session(cfg["site"].get("user_agent", DEFAULT_UA))
    feeds = [f for f in cfg["feeds"] if not args.only or f["id"] in args.only]
    if args.only and not feeds:
        print(f"no feed with id {args.only}", file=sys.stderr)
        return 2

    results = [run_feed(fc, session) for fc in feeds]

    if args.print_items:
        for r in results:
            print(f"== {r.cfg['id']}: {r.error or f'{len(r.items)} items'}")
            for w in r.warnings:
                print(f"   WARN {w}")
            for it in r.items:
                d = it.date.date().isoformat() if it.date else "????-??-??"
                print(f"   {d}  {it.title}\n               {it.link}")
                for k, v in it.fields.items():
                    print(f"               {k} = {v!r}")
        return 1 if any(r.error for r in results) else 0

    args.out.mkdir(parents=True, exist_ok=True)
    changed = []
    for r in results:
        fid = r.cfg["id"]
        for w in r.warnings:
            print(f"WARN [{fid}] {w}", file=sys.stderr)
        if r.error:
            print(f"FAIL [{fid}] {r.error} (keeping previous file)", file=sys.stderr)
            continue
        if write_if_changed(args.out / f"{fid}.xml", build_rss(r.cfg, r.items, base_url)):
            changed.append(fid)
        print(f"ok   [{fid}] {len(r.items)} items; newest: {r.items[0].title}")

    if not args.only:  # index/OPML/prune need the full feed list
        if args.prune:
            keep = {f"{f['id']}.xml" for f in cfg["feeds"]}
            for p in args.out.glob("*.xml"):
                if p.name not in keep:
                    p.unlink()
                    print(f"pruned {p.name}")
        write_if_changed(args.out / "index.html", build_index(cfg, results, args.out))
        write_if_changed(args.out / "feeds.opml", build_opml(cfg, base_url))
        (args.out / ".nojekyll").touch()

    print(f"changed: {', '.join(changed) or 'none'}")
    failed = [r.cfg["id"] for r in results if r.error]
    if failed:
        print(f"{len(failed)} feed(s) failed: {', '.join(failed)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
