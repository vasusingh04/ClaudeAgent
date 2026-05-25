# Process X — Technical SOP

**Standard Operating Procedure for generating `sites_config.json`**

This guide is the hands-on companion to the *Process X PRD*. It tells you how to
actually do the enrichment work for each institutional investor: find the right
URL, pick the scraping method, extract the CSS selector, and write the JSON
entry. It assumes ~150 investors (pension funds, SWFs, endowments, foundations,
insurers, FoFs, consultants) and is designed to be run **semi-automated** — a
script does the bulk discovery, a human resolves the hard cases.

---

## Table of Contents

1. [Before You Start](#1-before-you-start)
2. [Step 1 — Normalize the Raw List](#2-step-1--normalize-the-raw-list)
3. [Step 2 — Find the Exact URL with Google Dorks](#3-step-2--find-the-exact-url-with-google-dorks)
4. [Step 3 — Check for a Hidden RSS Feed](#4-step-3--check-for-a-hidden-rss-feed)
5. [Step 4 — Classify Static vs Dynamic](#5-step-4--classify-static-vs-dynamic)
6. [Step 5 — Extract the CSS Selector with DevTools](#6-step-5--extract-the-css-selector-with-devtools)
7. [Step 6 — Write & Validate the JSON Entry](#7-step-6--write--validate-the-json-entry)
8. [Edge Cases Cheat Sheet](#8-edge-cases-cheat-sheet)
9. [Appendix — Starter Python Script](#9-appendix--starter-python-script)

---

## 1. Before You Start

**Environment**

```bash
python -m venv venv
source venv/bin/activate          # Windows: venv\Scripts\activate
pip install requests beautifulsoup4 lxml feedparser googlesearch-python tldextract
```

**Tooling checklist**

| Tool | Purpose |
|------|---------|
| Chrome + DevTools | Selector extraction, static-vs-dynamic check |
| `requests` + `BeautifulSoup` | Raw HTML fetch and parse |
| `feedparser` | Validate RSS/Atom feeds |
| `googlesearch-python` | Semi-automated URL discovery |
| A text editor with JSON linting | Writing `sites_config.json` |

**Golden rules**

- Be polite: check `robots.txt`, throttle requests (`time.sleep`), use a real User-Agent.
- Never bypass a CAPTCHA or anti-bot wall. If you hit one, mark the entry `manual` and move on.
- Never log in or create accounts to reach content.
- Every investor ends with *either* a validated entry *or* a logged reason. No silent gaps.

---

## 2. Step 1 — Normalize the Raw List

The raw CSV has typos that will break search queries (`University of Michigam`,
`State Board of Admiistration Florida`, `Texas Muncipal`). Clean before you search.

1. Load the CSV, strip whitespace from every cell (note the trailing spaces in
   `Name ` and `Pension `).
2. Fix obvious name typos — these are your search keywords, so they must be correct.
3. Generate a stable `investor_id` slug: lowercase, alphanumeric, underscores
   (`CalPERS` → `calpers`, `AP Fonden 4` → `ap_fonden_4`).
4. Deduplicate.

> **Tip:** Keep an `original_name` column too, so you can trace back to the source row.

---

## 3. Step 2 — Find the Exact URL with Google Dorks

The goal is the **list page** where documents are published — not the homepage,
not an individual PDF. Use search operators to cut straight to it.

### 3.1 Core operators

| Operator | Effect | Example |
|----------|--------|---------|
| `"..."` | Exact phrase | `"investor relations"` |
| `site:` | Restrict to a domain | `site:calpers.ca.gov` |
| `inurl:` | Term must be in the URL | `inurl:newsroom` |
| `intitle:` | Term must be in the page title | `intitle:publications` |
| `filetype:` | Restrict to a file type | `filetype:pdf` |
| `OR` / `|` | Either term | `minutes OR agenda` |
| `-` | Exclude a term | `-careers` |

### 3.2 Dork recipes (run top to bottom, stop when you get a clean hit)

**A. Find the disclosure landing page**
```
"<Investor Name>" (newsroom OR "investor relations" OR "press releases")
"<Investor Name>" (inurl:news OR inurl:media OR inurl:publications)
"<Investor Name>" (intitle:publications OR intitle:reports)
```

**B. Find board / governance pages (for board minutes)**
```
"<Investor Name>" ("board meeting" OR "board minutes" OR "meeting agenda")
"<Investor Name>" inurl:board (minutes OR agenda OR governance)
```

**C. Find annual reports directly**
```
"<Investor Name>" "annual report" filetype:pdf
"<Investor Name>" intitle:"annual report" -site:linkedin.com
```

**D. Once you know the domain, dig within it**
```
site:calpers.ca.gov (board minutes OR annual report)
site:calpers.ca.gov inurl:rss
```

### 3.3 What to record

For each investor, capture the **deepest stable list URL** — the page that shows
a *list* of documents and updates when a new one is published. That becomes
`target_url`. Note your confidence (high if it's an obvious official IR page,
low if you're guessing).

> **Pension fund note:** US public pension funds (CalPERS, CalSTRS, state boards)
> almost always have a `/board/` or `/about/board` section with meeting minutes.
> Small foundations and endowments frequently publish nothing — don't burn time;
> mark them `retired` with a note.

---

## 4. Step 3 — Check for a Hidden RSS Feed

**Always check RSS first** — a feed is structured, stable, and the easiest thing
to scrape. Many sites have one without advertising it.

### 4.1 Fast manual checks

1. **View source** (`Ctrl+U`) and search (`Ctrl+F`) for:
   - `application/rss+xml`
   - `application/atom+xml`
   - `feed` or `rss`

   A feed is usually declared in `<head>`:
   ```html
   <link rel="alternate" type="application/rss+xml" href="/news/feed/">
   ```

2. **Guess common feed paths** — append these to the domain or section URL:
   ```
   /feed        /feed/        /rss        /rss.xml
   /atom.xml    /news/feed    /feeds/news.xml    ?feed=rss2
   ```

3. **CMS tells:** WordPress sites almost always expose `/feed/`. If the site
   looks like WordPress (`/wp-content/` in source), try `/feed/` immediately.

### 4.2 Confirm it's a real feed

A valid feed is XML starting with `<rss` or `<feed`. Verify with `feedparser`:

```python
import feedparser
d = feedparser.parse("https://example.org/news/feed/")
print(len(d.entries), "entries")
print(d.entries[0].title, d.entries[0].link)   # sanity check
```

If `d.entries` is non-empty and the links point at documents/news → set
`method: "rss"` and you're done with this investor.

---

## 5. Step 4 — Classify Static vs Dynamic

No feed? Decide whether the document links exist in the **raw HTML** (static) or
are **injected by JavaScript** (dynamic).

### 5.1 The decisive test

Static sites return the content in the initial HTTP response. Dynamic sites
return an near-empty shell and fill it in with JS.

**Method 1 — `requests` vs browser (scriptable):**
```python
import requests
html = requests.get(URL, headers={"User-Agent": "Mozilla/5.0 ..."}).text
# Search the raw HTML for a document link you can SEE on the page
print("annual" in html.lower())   # True  -> likely static
                                  # False -> likely dynamic
```

**Method 2 — disable JavaScript in Chrome:**
1. DevTools (`F12`) → `Ctrl+Shift+P` → type **"Disable JavaScript"** → Enter.
2. Reload the page.
3. Document links still visible → **static**. Page empty/spinner → **dynamic**.

**Method 3 — DevTools "View Source" vs "Inspect":**
- `Ctrl+U` (View Source) shows the *raw* HTML the server sent.
- *Inspect* (Elements panel) shows the *rendered* DOM after JS.
- If a link appears in Inspect but **not** in View Source → it was added by JS → **dynamic**.

### 5.2 Recording the decision

| Result | `method` | Extra fields |
|--------|----------|--------------|
| Feed found | `rss` | `rss_url` set |
| Links in raw HTML | `static` | — |
| Links only after JS | `dynamic` | `render_wait_selector` set |

> If a static fetch returns **403 / 429 / a challenge page**, retry once with a
> full browser-like header set and set `requires_headers: true`. Still blocked →
> `status: "blocked"`, route to the exception queue. Do not attempt evasion.

---

## 6. Step 5 — Extract the CSS Selector with DevTools

You need the selector that isolates **document link elements** — usually `<a>`
tags inside the news/publications list.

### 6.1 Procedure

1. Open the page in Chrome → `F12` for DevTools.
2. Click the **inspect arrow** (top-left of DevTools, or `Ctrl+Shift+C`).
3. Click directly on one document link in the list.
4. The Elements panel jumps to that `<a>`. Look at its tag, `class`, and parent
   container.
5. Identify the **repeating pattern**. A good selector matches *every* document
   row, not just the one you clicked. Example structure:
   ```html
   <ul class="news-list">
     <li class="news-item">
       <a class="news-item__link" href="/reports/annual-2025.pdf">Annual Report 2025</a>
     </li>
     ...
   </ul>
   ```
   Selector → `ul.news-list a.news-item__link`

### 6.2 Test the selector before trusting it

In the DevTools **Console**, `$$` returns all matches for a CSS selector:

```javascript
$$('ul.news-list a.news-item__link')          // returns an array of nodes
$$('ul.news-list a.news-item__link').length   // should equal the visible count
```

- Count matches the documents you see → selector is good.
- Returns 0 or far too many → tighten/loosen it and re-test.

You can also right-click an element in the Elements panel → **Copy → Copy
selector**, but treat that as a *starting point only* — Chrome's auto-generated
selectors are brittle (`:nth-child` chains). Always simplify to a semantic,
class-based selector.

### 6.3 Selector quality rules

- **Prefer** semantic class names: `.news-item__link`, `.publication-row a`.
- **Avoid** auto-generated/hashed classes (`.css-1x9f2`, `.jss42`) — they change on every deploy.
- **Avoid** long `:nth-child()` chains — they break when content reorders.
- Capture `title_selector` and `date_selector` too if title/date sit in separate elements.
- Note the link attribute: usually `href`, occasionally `data-href` or `data-url`.

### 6.4 Dynamic sites — also grab a wait selector

For `dynamic` sites, pick a `render_wait_selector` — an element that only exists
*after* the content loads (e.g. the list container `ul.news-list`). The runtime
engine waits for it before extracting.

---

## 7. Step 6 — Write & Validate the JSON Entry

### 7.1 Entry template

```json
{
  "investor_id": "calpers",
  "name": "CalPERS",
  "geography": "USA",
  "type": "Pension",
  "tier": "II",
  "target_url": "https://www.calpers.ca.gov/page/newsroom",
  "method": "static",
  "rss_url": null,
  "document_selector": "div.news-list a.news-card__link",
  "document_url_attribute": "href",
  "title_selector": "div.news-list a.news-card__link",
  "date_selector": "div.news-list span.news-card__date",
  "base_url": "https://www.calpers.ca.gov",
  "document_types": ["annual_report", "board_minutes", "investment_update"],
  "render_wait_selector": null,
  "requires_headers": true,
  "status": "active",
  "confidence": "high",
  "last_verified": "2026-05-25",
  "verified_by": "process_x_dryrun",
  "notes": ""
}
```

(See the PRD §5.2 for the full field dictionary.)

### 7.2 Validation dry-run

Before accepting an entry, prove the selector returns links **on the live page**:

```python
import requests
from bs4 import BeautifulSoup

def dry_run(entry):
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    r = requests.get(entry["target_url"], headers=headers, timeout=20)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "lxml")
    hits = soup.select(entry["document_selector"])
    print(f'{entry["investor_id"]}: {len(hits)} links')
    for a in hits[:3]:
        print("   ", a.get(entry["document_url_attribute"]))
    return len(hits) > 0
```

- ≥ 1 link → mark `active`, set `last_verified`.
- 0 links on a `static` site → recheck the selector, or it's actually `dynamic`.
- For `dynamic` entries, the dry-run needs a rendering engine (Playwright/Selenium);
  the runtime engine handles that — at minimum confirm the selector with `$$` in DevTools.

### 7.3 Final file

`sites_config.json` is a JSON array of these objects. Lint it (no trailing
commas, valid UTF-8) before handing it to the engine. Anything not `active`
goes in `enrichment_log.csv` with a reason.

---

## 8. Edge Cases Cheat Sheet

| You hit... | Do this |
|------------|---------|
| **403 / 429 / WAF** | Retry once with full browser headers; set `requires_headers: true`. Still blocked → `status: "blocked"`. |
| **CAPTCHA / human check** | Stop. `status: "manual"`. Never solve or bypass it. |
| **Empty page / spinner** | It's `dynamic`. Set `method: "dynamic"` + `render_wait_selector`. |
| **Docs behind clicks/tabs/search** | Record the deepest reachable list URL; document the path in `notes`. Unreachable without interaction → `status: "manual"`. |
| **No newsroom/IR page exists** | Common for small foundations. `status: "retired"` + note. Don't force it. |
| **Hashed CSS classes** | Anchor on a stable parent (`<main>`, `<section id=...>`, semantic container) instead. |
| **Minutes bundled in one big PDF** | Point selector at the parent PDF link; note the bundling. |
| **Login wall / geo-block** | `status: "manual"` or `retired`. Never authenticate. |
| **Selector returns 0 on re-run** | Site changed. Drop `confidence` to `low`, redo Step 5. |

---

## 9. Appendix — Starter Python Script

A lightweight, single-file script that semi-automates **Step 2 (URL discovery)**
and **Step 3 (RSS check)** for the whole investor list. It does *not* try to be
clever — it proposes candidates and a confidence score for a human to confirm.
Selector extraction (Step 5) stays manual.

> **Usage**
> ```bash
> pip install requests beautifulsoup4 lxml feedparser googlesearch-python
> python process_x_discover.py "Untitled_spreadsheet_-_Sheet1.csv" -o discovery_output.csv
> ```
> The script throttles between requests. Google may still rate-limit
> `googlesearch-python`; if so, increase `--pause` or run in smaller batches.
> Treat its output as a **draft** — every row needs human confirmation before it
> enters `sites_config.json`.

See the companion file **`process_x_discover.py`** delivered alongside this SOP.
The script:

1. Reads the raw investor CSV and normalizes names + builds `investor_id` slugs.
2. For each investor, runs a sequence of Google dorks and grabs the top candidate URL.
3. Probes that URL (and common feed paths) for an RSS/Atom feed.
4. Does a quick static-vs-dynamic heuristic on the raw HTML.
5. Writes a `discovery_output.csv` with: `investor_id`, `name`, `candidate_url`,
   `rss_url`, `method_guess`, `http_status`, `confidence`, `notes` — ready for a
   human to review and promote into the JSON config.

---

*End of SOP — Process X. Companion documents: `PRD_Process_X.docx`, `process_x_discover.py`.*
