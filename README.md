# web2rss

Turn web pages that don't offer RSS into RSS feeds. A GitHub Action runs once
a day and publishes every feed to GitHub Pages:

```
https://<user>.github.io/<repo>/              index of all feeds
https://<user>.github.io/<repo>/<id>.xml      one feed per site
https://<user>.github.io/<repo>/feeds.opml    import all feeds into a reader
```

It comes with two example feeds: Pixel Update Bulletins and Android Security
Bulletins, with the CVE IDs from each bulletin page.

## Setup

1. Push this folder to a new GitHub repo (public, or private on a plan with
   Pages for private repos).
2. **Settings → Actions → General → Workflow permissions**: choose
   **Read and write permissions**.
3. **Actions → Build RSS feeds → Run workflow**. The first run creates the
   `gh-pages` branch.
4. **Settings → Pages**: Source **Deploy from a branch**, branch `gh-pages`,
   folder `/ (root)`.

The workflow runs daily at 06:17 UTC, when you start it by hand, and on every
push that changes `feeds.yml` or the script.

## Adding a site

Add an entry to `feeds.yml`. The comments at the top of that file document
every option. Here is a typical blog or news list:

```yaml
  - id: example-blog
    title: Example blog
    url: https://example.org/blog/
    items: "article"                      # one element per entry
    fields:
      headline: "h2"                      # text of the first <h2>
      href:     {selector: "h2 a", attr: href}
      when:     {selector: "time", attr: datetime}
      summary:  "p"
    item:
      title: "{headline}"
      link: "{href}"                      # relative links are resolved
      date: "{when}"                      # auto-detected format
      description: "<p>{summary}</p>"
```

For tables, use `column:` with header text instead of position-based
selectors. Column lookups keep working if a column is added or reordered:

```yaml
    items: 'table:has(th:-soup-contains("Published")) tr:has(> td)'
    fields:
      name: {column: Name}
      date: {column: Published}
```

Fields can also take `regex:` (keep group 1) and `default:`. With `details:`,
the tool opens each item's link and collects regex matches, such as CVE IDs,
for the `{details}` placeholder.

Test your selectors locally before you push:

```sh
pip install -r requirements.txt
python scripts/web2rss.py --only example-blog --print
```

## Behaviour

- **No daily noise.** Output contains no build timestamps, and
  `lastBuildDate` is the date of the newest item. A commit happens only when
  a page has actually changed.
- **Feeds fail independently.** If one site breaks (layout change, 0 items,
  HTTP error), the other feeds still publish. The broken feed keeps its
  previous file, the index page marks it, and the run goes red so GitHub
  emails you.
- **Stable GUIDs.** The GUID is the item link (use `strip_query: true` to
  drop `?hl=` and similar parameters). A revised item updates in place
  instead of appearing again as new.
- Removing a feed from `feeds.yml` deletes its file (`--prune`).
- Custom domain: set `site.base_url` in `feeds.yml` and add a `CNAME` file
  to `gh-pages`.

## Limits

- Only server-rendered HTML. Pages that build their content with JavaScript
  show up as 0 items. For those, look for the JSON endpoint the page calls,
  or use a headless browser.
- Be polite: one request per page per day, plus `details.limit` requests.
  Check each site's terms.

## Tests

```sh
python -m unittest discover -s tests -v
```

The tests run offline against fixtures in `tests/fixtures`. The workflow runs
them before building.
