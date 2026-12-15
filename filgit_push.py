#!/usr/bin/env python3
"""
E-RANI filgit cloud scraper (runs on GitHub Actions).

1. Asks the E-RANI Web App which symbols to fetch (ER + REYESFAM holdings + DCA plan).
2. Fetches filgit.com/pse-dividends (pages 1-2) -> rows for Filgit_Raw.
3. Fetches filgit.com/{sym}-stock-price-pse for each symbol -> rows for Filgit_Stats.
4. POSTs everything to the Web App's doPost(), which writes the sheet.

Stdlib only. Needs two GitHub secrets: ERANI_WEBAPP_URL and ERANI_SECRET.
Logs print counts only (no symbols, prices or holdings), so a public repo leaks nothing.
Any field that can't be read is sent blank; nothing is guessed.
"""
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

WEBAPP_URL = os.environ.get("ERANI_WEBAPP_URL", "").strip()
SECRET = os.environ.get("ERANI_SECRET", "").strip()
DRY_RUN = os.environ.get("DRY_RUN", "") == "1"   # test mode: fetch filgit only, don't post
DEBUG = DRY_RUN                                    # print label snippets (public test tickers only)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://filgit.com/",
}


def fetch(url, timeout=30):
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read().decode("utf-8", errors="replace")


def clean_cell(raw):
    """Same cleanup as the old Apps Script scraper: strip tags, decode entities, squash spaces."""
    v = re.sub(r"<[^>]*>", "", raw)
    v = html.unescape(v).replace("\xa0", " ")
    return re.sub(r"\s+", " ", v).strip()


def scrape_dividends():
    """Port of scrapeFilgitDividends() table parsing. Returns list of rows (row 0 = header)."""
    all_rows = []
    for page in (1, 2):
        url = f"https://filgit.com/pse-dividends?page={page}"
        try:
            status, body = fetch(url)
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"pse-dividends page {page}: HTTP {e.code}")
        if status != 200:
            raise RuntimeError(f"pse-dividends page {page}: HTTP {status}")
        table = re.search(r"<table[\s\S]*?</table>", body, re.I)
        if not table:
            break
        trs = re.findall(r"<tr[\s\S]*?</tr>", table.group(0), re.I)
        page_rows = []
        for tr in trs:
            cells = [clean_cell(c) for c in re.findall(r"<t[hd][^>]*>([\s\S]*?)</t[hd]>", tr, re.I)]
            if cells:
                page_rows.append(cells)
        if len(page_rows) <= 1:
            break
        all_rows.extend(page_rows if page == 1 else page_rows[1:])
        time.sleep(1)
    # drop ad-banner / junk rows (fewer than 3 cells), same as before
    return [r for r in all_rows if len(r) >= 3]


NUM = r"(-?[\d,]+(?:\.\d+)?)"


def page_text(body):
    t = re.sub(r"<(script|style)[\s\S]*?</\1>", " ", body, flags=re.I)
    t = re.sub(r"<[^>]+>", "\n", t)
    t = html.unescape(t).replace("\xa0", " ")
    t = re.sub(r"[ \t]+", " ", t)
    return re.sub(r"\n\s*\n+", "\n", t)


def grab(pattern, text, group=1):
    m = re.search(pattern, text, re.I)
    if not m:
        return ""
    return m.group(group).replace(",", "").strip()


# Labels on filgit's stock page. Used to stop a search at the next label.
LABELS = {x.lower() for x in [
    "Previous Close", "Day Low / High", "52W Low / High", "52-Week Low / High", "Trade Amount",
    "Trade Volume", "Market Cap", "P/E Ratio", "Earnings Per Share", "EPS", "Book Value Per Share",
    "Dividend Yield", "Sector", "Subsector", "Outstanding Shares", "Board Lot"]}

VALUE = {
    "money":   r"₱?\s*" + NUM,
    "number":  NUM,
    "percent": NUM + r"\s*%",
    "range":   r"₱?\s*" + NUM + r"\s*(?:-|–|—)\s*₱?\s*" + NUM,
    "cap":     r"(₱?\s*[\d,.]+\s*(?:Thousand|Million|Billion|Trillion))",
}


def after_label(lines, labels, kind, look=8):
    """Find a line equal to one of `labels`, skip definition text, return the first line that is
    only a value. Stops at the next label. Returns '' (or None for ranges) if nothing found."""
    wanted = {x.lower() for x in labels}
    for i, ln in enumerate(lines):
        if ln.lower() not in wanted:
            continue
        for nxt in lines[i + 1: i + 1 + look]:
            low = nxt.lower()
            if low in LABELS and low not in wanted:
                break                      # reached the next field: this one has no value
            m = re.fullmatch(VALUE[kind], nxt, re.I)
            if m:
                if kind == "range":
                    return (m.group(1).replace(",", ""), m.group(2).replace(",", ""))
                return m.group(1).replace(",", "").strip()
    return None if kind == "range" else ""


def scrape_stock(sym):
    """Per-stock page. Returns dict; blank string for anything not found."""
    url = f"https://filgit.com/{sym.lower()}-stock-price-pse"
    try:
        status, body = fetch(url)
    except urllib.error.HTTPError as e:
        return {"symbol": sym, "error": f"HTTP {e.code}"}
    except Exception as e:  # network error
        return {"symbol": sym, "error": str(e)[:80]}
    if status != 200:
        return {"symbol": sym, "error": f"HTTP {status}"}
    t = page_text(body)
    lines = [ln.strip() for ln in t.split("\n") if ln.strip()]
    rng = after_label(lines, ["Day Low / High"], "range")
    wk = after_label(lines, ["52-Week Low / High", "52W Low / High"], "range")
    out = {
        "symbol": sym,
        "price": grab(r"Stock Price Today[\s:]*₱?\s*" + NUM, t),
        "prev_close": after_label(lines, ["Previous Close"], "money"),
        "day_low": rng[0] if rng else "", "day_high": rng[1] if rng else "",
        "wk52_low": wk[0] if wk else "", "wk52_high": wk[1] if wk else "",
        # metric block first; filgit's own description sentence as fallback
        "pe": after_label(lines, ["P/E Ratio"], "number")
              or grab(r"P/?E\s*ratio\s*(?:is|of)\s*" + NUM, t),
        "eps": grab(r"current EPS is\s*" + NUM, t)
               or after_label(lines, ["Earnings Per Share", "EPS"], "number"),
        "div_yield": after_label(lines, ["Dividend Yield"], "percent"),
        "market_cap": after_label(lines, ["Market Cap"], "cap"),
        "filgit_updated": grab(r"Last updated[:\s]*(\d{2}-[A-Za-z]{3}-\d{4}[^\n]{0,20})", t),
    }
    if DEBUG:
        for lab in ["Previous Close", "Day Low / High", "52-Week Low / High", "P/E Ratio",
                    "Dividend Yield", "Market Cap"]:
            idx = [i for i, ln in enumerate(lines) if ln.lower() == lab.lower()]
            if idx:
                nxt = " | ".join(x[:50] for x in lines[idx[-1] + 1: idx[-1] + 5])
                print(f"  DEBUG {lab}: {nxt}")
    return out


def get_symbols():
    url = f"{WEBAPP_URL}?key={urllib.parse.quote(SECRET)}&action=symbols"
    req = urllib.request.Request(url, headers={"User-Agent": "erani-filgit-action"})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = json.loads(r.read().decode("utf-8"))
    if "error" in data:
        raise RuntimeError("Web App refused symbols request: " + data["error"])
    return [s for s in data.get("symbols", []) if re.fullmatch(r"[A-Z0-9]{1,8}", s)]


def post(payload):
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(WEBAPP_URL, data=body, method="POST",
                                 headers={"Content-Type": "application/json"})
    # Apps Script answers with a 302 to the result page; urllib follows it as a GET.
    with urllib.request.urlopen(req, timeout=300) as r:
        return json.loads(r.read().decode("utf-8"))


def main():
    started = datetime.now(timezone.utc).isoformat()
    errors = []

    # 1. Dividends table
    try:
        rows = scrape_dividends()
        print(f"pse-dividends: {max(len(rows) - 1, 0)} stocks")
    except Exception as e:
        rows = []
        errors.append(str(e))
        print(f"pse-dividends FAILED: {e}")

    # 2. Per-stock stats
    if DRY_RUN:
        symbols = ["AP", "BPI", "MER"]   # fixed public tickers: the test needs no sheet changes
    else:
        symbols = get_symbols()
    stats, bad = [], 0
    for sym in symbols:
        s = scrape_stock(sym)
        if s.get("error") or not s.get("price"):
            bad += 1
        stats.append(s)
        time.sleep(1)
    print(f"stock pages: {len(stats) - bad} ok, {bad} failed of {len(stats)}")
    if bad:
        codes = sorted({s.get("error", "no price found") for s in stats if s.get("error") or not s.get("price")})
        errors.append("stock pages: " + "; ".join(codes))

    if DRY_RUN:
        if stats:
            print("DRY_RUN: not posting. Fields found on first stock page:",
                  {k: ("yes" if v else "blank") for k, v in stats[0].items() if k != "symbol"})
        sys.exit(0 if rows and bad < len(stats) else 1)

    # 3. Push to the sheet
    result = post({
        "key": SECRET,
        "dividends": rows,
        "stats": stats,
        "meta": {"started": started, "run_id": os.environ.get("GITHUB_RUN_ID", ""),
                 "errors": errors},
    })
    print("sheet response:", json.dumps({k: result.get(k) for k in ("ok", "rawRows", "statsRows", "skipped", "error")}))
    if not result.get("ok"):
        sys.exit(1)
    if not rows:
        sys.exit(1)  # stats may have landed, but flag the run red so you see it


if __name__ == "__main__":
    main()
