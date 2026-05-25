#!/usr/bin/env python3
"""
process_x_discover.py
=====================
Starter script for Process X -- semi-automates the URL-discovery and
RSS-detection phases of generating `sites_config.json`.

What it does
------------
1. Reads the raw investor CSV and normalizes names / builds investor_id slugs.
2. For each investor, runs a sequence of Google "dork" queries to find the
   most likely Newsroom / Investor Relations / Board Governance page.
3. Probes that candidate URL (and common feed paths) for an RSS/Atom feed.
4. Applies a quick static-vs-dynamic heuristic on the raw HTML.
5. Writes `discovery_output.csv` for a human to review and promote into
   the final JSON config.

What it does NOT do
-------------------
- It does not extract CSS selectors (do that manually in Chrome DevTools).
- It does not bypass CAPTCHAs, WAFs, or login walls -- it just records them.
- Its output is a DRAFT. Every row needs human confirmation.

Install
-------
    pip install requests beautifulsoup4 lxml feedparser googlesearch-python tldextract

Usage
-----
    python process_x_discover.py raw_investors.csv -o discovery_output.csv
    python process_x_discover.py raw_investors.csv --pause 5 --limit 20

Notes
-----
- Google will rate-limit `googlesearch-python`. Use --pause to slow down,
  --limit to test on a subset, and run in batches if needed.
- Be polite: the script sets a real User-Agent, honours timeouts, and sleeps
  between investors.
"""

import argparse
import csv
import re
import sys
import time
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
import feedparser

# googlesearch is optional at import time so the script still loads without it
try:
    from googlesearch import search as google_search
    HAS_GOOGLE = True
except ImportError:
    HAS_GOOGLE = False


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

REQUEST_TIMEOUT = 20  # seconds

# Common feed paths to probe when no <link rel="alternate"> is declared.
COMMON_FEED_PATHS = [
    "/feed", "/feed/", "/rss", "/rss.xml", "/atom.xml",
    "/news/feed", "/news/feed/", "/feeds/news.xml", "/?feed=rss2",
]

# Words that, if present in raw HTML, suggest document links are server-rendered.
STATIC_HINT_WORDS = ["annual report", "minutes", "publication", "press release",
                     "/news/", "/media/", ".pdf"]

# Frameworks whose presence strongly suggests a JS-rendered (dynamic) site.
DYNAMIC_FRAMEWORK_HINTS = ["__NEXT_DATA__", "data-reactroot", "ng-version",
                           "window.__NUXT__", "id=\"root\"></div>"]


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def slugify(name: str) -> str:
    """Turn an investor name into a stable lowercase underscore slug."""
    s = name.strip().lower()
    s = re.sub(r"[^a-z0-9]+", "_", s)
    return s.strip("_")


def clean(value: str) -> str:
    """Trim whitespace; the source CSV has trailing spaces in several columns."""
    return (value or "").strip()


def fetch(url: str):
    """GET a URL politely. Returns (response | None, note)."""
    try:
        r = requests.get(url, headers=HEADERS, timeout=REQUEST_TIMEOUT,
                          allow_redirects=True)
        return r, ""
    except requests.exceptions.SSLError:
        return None, "ssl_error"
    except requests.exceptions.ConnectionError:
        return None, "connection_error"
    except requests.exceptions.Timeout:
        return None, "timeout"
    except requests.exceptions.RequestException as exc:
        return None, f"request_error:{type(exc).__name__}"


def origin(url: str) -> str:
    """Return scheme://netloc for a URL."""
    p = urlparse(url)
    if not p.scheme or not p.netloc:
        return ""
    return f"{p.scheme}://{p.netloc}"


# --------------------------------------------------------------------------
# Step 2 -- URL discovery via Google dorks
# --------------------------------------------------------------------------

def build_dorks(name: str):
    """Ordered list of search queries, most-specific first."""
    n = f'"{name}"'
    return [
        f'{n} (newsroom OR "investor relations" OR "press releases")',
        f'{n} (inurl:news OR inurl:media OR inurl:publications)',
        f'{n} ("board minutes" OR "board meeting" OR governance)',
        f'{n} intitle:"annual report"',
        f'{n} official website',
    ]


def discover_url(name: str, pause: float):
    """
    Run dorks until a plausible candidate URL is found.
    Returns (candidate_url, confidence, note).
    """
    if not HAS_GOOGLE:
        return "", "none", "googlesearch_not_installed"

    for i, query in enumerate(build_dorks(name)):
        try:
            results = list(google_search(query, num_results=3, lang="en"))
        except Exception as exc:  # noqa: BLE001 - googlesearch raises broadly
            return "", "none", f"search_failed:{type(exc).__name__}"

        # Filter out obvious noise domains.
        noise = ("linkedin.com", "wikipedia.org", "bloomberg.com",
                 "facebook.com", "twitter.com", "x.com", "youtube.com")
        for url in results:
            if url and not any(d in url for d in noise):
                # Earlier (more specific) dorks => higher confidence.
                confidence = "high" if i <= 1 else "medium" if i <= 3 else "low"
                time.sleep(pause)
                return url, confidence, f"dork_{i}"

        time.sleep(pause)

    return "", "none", "no_candidate_found"


# --------------------------------------------------------------------------
# Step 3 -- RSS feed detection
# --------------------------------------------------------------------------

def find_rss(url: str):
    """
    Look for an RSS/Atom feed: first via <link> tags in the page, then by
    probing common feed paths. Returns (rss_url | "", note).
    """
    resp, note = fetch(url)
    if resp is None:
        return "", note
    if resp.status_code != 200:
        return "", f"http_{resp.status_code}"

    soup = BeautifulSoup(resp.text, "lxml")

    # 1) Declared feed links in <head>.
    for link in soup.find_all("link", attrs={"rel": "alternate"}):
        ftype = (link.get("type") or "").lower()
        if "rss" in ftype or "atom" in ftype:
            href = link.get("href")
            if href:
                feed_url = urljoin(url, href)
                if _is_valid_feed(feed_url):
                    return feed_url, "declared_link"

    # 2) Probe common feed paths against the site origin.
    base = origin(url)
    if base:
        for path in COMMON_FEED_PATHS:
            candidate = urljoin(base, path)
            if _is_valid_feed(candidate):
                return candidate, "probed_path"

    return "", "no_feed"


def _is_valid_feed(feed_url: str) -> bool:
    """A feed is valid if feedparser finds at least one entry."""
    try:
        parsed = feedparser.parse(feed_url)
        return bool(parsed.entries)
    except Exception:  # noqa: BLE001
        return False


# --------------------------------------------------------------------------
# Step 4 -- static vs dynamic heuristic
# --------------------------------------------------------------------------

def classify_method(url: str, rss_url: str):
    """
    Returns (method_guess, http_status, note).
    method_guess in {rss, static, dynamic, unknown}.
    """
    if rss_url:
        return "rss", "", "feed_found"

    resp, note = fetch(url)
    if resp is None:
        return "unknown", "", note
    if resp.status_code in (403, 429):
        return "unknown", str(resp.status_code), "blocked_retry_with_headers"
    if resp.status_code != 200:
        return "unknown", str(resp.status_code), f"http_{resp.status_code}"

    html = resp.text
    lower = html.lower()

    has_static_hint = any(w in lower for w in STATIC_HINT_WORDS)
    has_dynamic_hint = any(h in html for h in DYNAMIC_FRAMEWORK_HINTS)

    # Very small body + framework marker => almost certainly a JS shell.
    body_len = len(BeautifulSoup(html, "lxml").get_text(strip=True))

    if has_dynamic_hint and not has_static_hint:
        return "dynamic", "200", f"framework_shell(body={body_len})"
    if has_static_hint:
        return "static", "200", f"links_in_raw_html(body={body_len})"
    if body_len < 500:
        return "dynamic", "200", f"thin_body(body={body_len})"
    return "unknown", "200", f"inconclusive(body={body_len})"


# --------------------------------------------------------------------------
# Main pipeline
# --------------------------------------------------------------------------

def process_row(row: dict, pause: float) -> dict:
    """Run discovery + classification for a single investor row."""
    name = clean(row.get("Name") or row.get("Name ") or "")
    out = {
        "investor_id": slugify(name),
        "name": name,
        "geography": clean(row.get("Geography", "")),
        "type": clean(row.get("Type", "")),
        "tier": clean(row.get("Tier", "")),
        "candidate_url": "",
        "rss_url": "",
        "method_guess": "unknown",
        "http_status": "",
        "confidence": "none",
        "notes": "",
    }

    if not name:
        out["notes"] = "empty_name"
        return out

    # Step 2 -- discover the URL.
    url, confidence, dork_note = discover_url(name, pause)
    out["candidate_url"] = url
    out["confidence"] = confidence
    notes = [dork_note]

    if not url:
        out["notes"] = ";".join(notes)
        return out

    # Step 3 -- check for an RSS feed.
    rss_url, rss_note = find_rss(url)
    out["rss_url"] = rss_url
    notes.append(f"rss:{rss_note}")

    # Step 4 -- classify static vs dynamic.
    method, status, method_note = classify_method(url, rss_url)
    out["method_guess"] = method
    out["http_status"] = status
    notes.append(f"method:{method_note}")

    out["notes"] = ";".join(n for n in notes if n)
    return out


def read_investors(path: str):
    """Read the raw CSV, tolerating the trailing-space header quirks."""
    with open(path, newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        # Normalize header keys by stripping whitespace.
        for raw in reader:
            yield {clean(k): v for k, v in raw.items()}


OUTPUT_FIELDS = ["investor_id", "name", "geography", "type", "tier",
                 "candidate_url", "rss_url", "method_guess", "http_status",
                 "confidence", "notes"]


def main():
    parser = argparse.ArgumentParser(
        description="Process X -- semi-automated URL discovery & RSS detection.")
    parser.add_argument("input_csv", help="Raw investor list CSV")
    parser.add_argument("-o", "--output", default="discovery_output.csv",
                        help="Output CSV path (default: discovery_output.csv)")
    parser.add_argument("--pause", type=float, default=3.0,
                        help="Seconds to pause between requests (default: 3)")
    parser.add_argument("--limit", type=int, default=0,
                        help="Process only the first N investors (0 = all)")
    args = parser.parse_args()

    if not HAS_GOOGLE:
        print("WARNING: googlesearch-python not installed -- URL discovery "
              "will be skipped. Install with: pip install googlesearch-python",
              file=sys.stderr)

    rows = list(read_investors(args.input_csv))
    if args.limit > 0:
        rows = rows[:args.limit]

    print(f"Processing {len(rows)} investors -> {args.output}")
    results = []
    for idx, row in enumerate(rows, start=1):
        name = clean(row.get("Name", ""))
        print(f"[{idx}/{len(rows)}] {name or '(blank)'} ...", flush=True)
        try:
            result = process_row(row, args.pause)
        except Exception as exc:  # noqa: BLE001 - never let one row kill the run
            result = {f: "" for f in OUTPUT_FIELDS}
            result["name"] = name
            result["investor_id"] = slugify(name)
            result["notes"] = f"row_error:{type(exc).__name__}:{exc}"
        results.append(result)
        print(f"    -> url={result['candidate_url'] or '-'} "
              f"| method={result['method_guess']} "
              f"| rss={'yes' if result['rss_url'] else 'no'} "
              f"| confidence={result['confidence']}")
        time.sleep(args.pause)

    with open(args.output, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=OUTPUT_FIELDS)
        writer.writeheader()
        writer.writerows(results)

    # Quick summary so you know where the human review effort should go.
    total = len(results)
    found = sum(1 for r in results if r["candidate_url"])
    feeds = sum(1 for r in results if r["rss_url"])
    low = sum(1 for r in results if r["confidence"] in ("low", "none"))
    print("\n--- Summary ---")
    print(f"  Investors processed : {total}")
    print(f"  Candidate URL found : {found}")
    print(f"  RSS feeds found     : {feeds}")
    print(f"  Need human review   : {low}  (low/none confidence)")
    print(f"  Output written to   : {args.output}")
    print("\nNext: open the CSV, confirm each URL, then do Step 5 "
          "(CSS selector extraction) in Chrome DevTools.")


if __name__ == "__main__":
    main()
