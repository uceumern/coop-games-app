#!/usr/bin/env python3
"""
steam_refresh.py – Updates Steam data and XGP availability in a Coop Games Tracker Gist
-----------------------------------------------------------------------------------------
Fetches the Gist, iterates over all watchlist games with a Steam AppID,
pulls current price / review score / release status from Steam, checks
PC Game Pass availability by name, and writes the updated data back to the Gist.

Requirements: Python 3.10+, requests
  pip install requests

Usage:
  python steam_refresh.py --gist-id <GIST_ID> --pat <GITHUB_PAT>

  Or via environment variables:
  GIST_ID=... GITHUB_PAT=... python steam_refresh.py

  By default, only games with an AppID but no Steam data yet are processed.

  Refresh all games:
  python steam_refresh.py --full

  Refresh candidates and replays only:
  python steam_refresh.py --candidates

  Refresh favorites only:
  python steam_refresh.py --favorites

  Priority: --full > --candidates > --favorites > default (new only)

  Dry run (fetch + print, no write):
  python steam_refresh.py --dry-run

  Skip XGP check:
  python steam_refresh.py --skip-xgp
"""

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone

try:
    import requests
except ImportError:
    print("requests not installed. Run: pip install requests")
    sys.exit(1)


GIST_API      = "https://api.github.com/gists/{gist_id}"
DETAILS_URL   = "https://store.steampowered.com/api/appdetails"
STORE_PAGE_URL = "https://store.steampowered.com/app/{appid}/"
GIST_FILE     = "coop_games_data.json"
REQUEST_DELAY = 1.2  # seconds between Steam requests
BACKOFF_SECONDS = (30, 60, 120)  # waits between retries when Steam rate-limits us

# PC Game Pass catalog (unofficial but stable Microsoft endpoints)
XGP_SIGL_URL    = "https://catalog.gamepass.com/sigls/v2"
XGP_CATALOG_URL = "https://displaycatalog.mp.microsoft.com/v7.0/products"
XGP_SIGL_ID     = "fdd9e2a7-0fee-49f6-ad69-4354098401ff"  # PC Game Pass
XGP_BATCH_SIZE  = 20


# ---------------------------------------------------------------------------
# GitHub Gist
# ---------------------------------------------------------------------------

def gist_get(gist_id: str, pat: str) -> dict:
    resp = requests.get(
        GIST_API.format(gist_id=gist_id),
        headers={"Authorization": f"token {pat}", "Accept": "application/vnd.github+json"},
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json()


def gist_patch(gist_id: str, pat: str, content: str):
    payload = {"files": {GIST_FILE: {"content": content}}}
    resp = requests.patch(
        GIST_API.format(gist_id=gist_id),
        headers={"Authorization": f"token {pat}", "Accept": "application/vnd.github+json"},
        json=payload,
        timeout=15,
    )
    resp.raise_for_status()


# ---------------------------------------------------------------------------
# Steam API
# ---------------------------------------------------------------------------

class RateLimited(Exception):
    """Raised when Steam keeps answering HTTP 429 after all retries."""


def steam_get(url: str, params: dict, **kwargs) -> requests.Response:
    """
    GET a Steam URL without following redirects.
    Only HTTP 429 counts as rate limiting: it is retried with backoff and
    finally raises RateLimited. Any other response is returned as-is so the
    caller can decide what a redirect or an unexpected body means.
    """
    for attempt in range(len(BACKOFF_SECONDS) + 1):
        resp = requests.get(url, params=params, timeout=15, allow_redirects=False, **kwargs)
        if resp.status_code != 429:
            return resp
        if attempt == len(BACKOFF_SECONDS):
            raise RateLimited(f"HTTP 429 from {url}")
        wait = BACKOFF_SECONDS[attempt]
        print(f"\n    ⏳ Rate limited by Steam — waiting {wait}s before retry "
              f"({attempt + 1}/{len(BACKOFF_SECONDS)})...", file=sys.stderr)
        time.sleep(wait)


def steam_details(appid: int) -> dict | None:
    try:
        resp = steam_get(DETAILS_URL, {"appids": appid, "cc": "DE", "l": "english"})
        if resp.status_code != 200 or "json" not in resp.headers.get("Content-Type", "").lower():
            print(f"    ⚠ Steam details unavailable (HTTP {resp.status_code})", file=sys.stderr)
            return None
        entry = resp.json().get(str(appid), {})
        return entry.get("data") if entry.get("success") else None
    except RateLimited:
        raise
    except Exception as e:
        print(f"    ⚠ Steam details failed: {e}", file=sys.stderr)
        return None


class ReviewSource:
    """
    Reads the overall review percentage from the Steam store page, e.g.
    "84% of the 2,571 user reviews for this game are positive."
    (The old appreviews JSON endpoint now redirects to the store homepage.)
    After MAX_FAILURES consecutive hard failures (redirect, error page,
    network error) it disables itself for the rest of the run, so a broken
    source never slows down or blocks the other Steam fields.
    """
    MAX_FAILURES = 5
    PATTERN = re.compile(r"(\d+)% of the [\d,]+ user reviews for this game are positive")
    # Skip the age gate for mature titles
    COOKIES = {"birthtime": "0", "lastagecheckage": "1-0-1900", "wants_mature_content": "1"}

    def __init__(self):
        self.failures = 0
        self.disabled = False

    def review_pct(self, appid: int) -> int | None:
        if self.disabled:
            return None
        try:
            resp = steam_get(STORE_PAGE_URL.format(appid=appid), {"l": "english", "cc": "DE"},
                             cookies=self.COOKIES)
            ok = resp.status_code == 200
        except RateLimited:
            raise
        except Exception as e:
            print(f"    ⚠ Steam store page failed: {e}", file=sys.stderr)
            ok = False

        if not ok:
            self.failures += 1
            if self.failures >= self.MAX_FAILURES:
                self.disabled = True
                print(f"\n⚠ Steam store page failed {self.failures}x in a row — "
                      f"skipping review percentages for the rest of this run.\n", file=sys.stderr)
            return None

        self.failures = 0
        match = self.PATTERN.search(resp.text)
        return int(match.group(1)) if match else None  # no match: game has too few reviews


def parse_release_date(text: str) -> str | None:
    """Convert Steam's English date text (e.g. '3 Mar, 2023' or 'Mar 3, 2023') to ISO YYYY-MM-DD."""
    text = (text or "").strip()
    for fmt in ("%d %b, %Y", "%b %d, %Y", "%d %B, %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(text, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def fetch_steam_data(appid: int, reviews: "ReviewSource | None" = None) -> dict | None:
    """
    Returns dict with steam_status, price, review_pct, review_count, release_date,
    or None if Steam returned no details for this AppID.
    """
    result = {"steam_status": "unknown", "price": None, "review_pct": None, "review_count": None,
              "release_date": None}

    details = steam_details(appid)
    time.sleep(REQUEST_DELAY)

    if not details:
        return None  # keep existing Gist values instead of overwriting them with "unknown"

    genres = details.get("genres", [])
    is_ea = any(g["description"] == "Early Access" for g in genres)
    rd = details.get("release_date", {})
    coming_soon = rd.get("coming_soon", True)

    if coming_soon:
        result["steam_status"] = "unreleased"
    elif is_ea:
        result["steam_status"] = "ea"
    else:
        result["steam_status"] = "released"

    # Release date only for released / EA games; unreleased ones carry vague text ("Q3 2026")
    if result["steam_status"] != "unreleased":
        result["release_date"] = parse_release_date(rd.get("date", ""))

    price_info = details.get("price_overview")
    if price_info:
        result["price"] = price_info.get("final_formatted", "")
    elif details.get("is_free"):
        result["price"] = "Free to Play"

    # Review count straight from appdetails (all languages), no extra request
    total = (details.get("recommendations") or {}).get("total")
    if total is not None:
        result["review_count"] = total

    # Review percentage from the store page (optional: failures never block the fields above)
    if reviews is not None:
        result["review_pct"] = reviews.review_pct(appid)
        time.sleep(REQUEST_DELAY)

    return result


# ---------------------------------------------------------------------------
# PC Game Pass catalog
# ---------------------------------------------------------------------------

def normalize_name(name: str) -> str:
    """Lowercase, strip punctuation and extra whitespace for name matching."""
    return re.sub(r'[^a-z0-9 ]', '', name.lower()).strip()


def fetch_xgp_catalog() -> set[str]:
    """
    Returns a set of normalized game titles currently in PC Game Pass.
    Uses two Microsoft endpoints:
      1. catalog.gamepass.com/sigls — list of product IDs
      2. displaycatalog.mp.microsoft.com — product titles for those IDs
    """
    # Step 1: fetch product IDs
    resp = requests.get(
        XGP_SIGL_URL,
        params={"id": XGP_SIGL_ID, "language": "en-us", "market": "US"},
        timeout=15,
    )
    resp.raise_for_status()
    items = resp.json()
    ids = [item["id"] for item in items if isinstance(item, dict) and "id" in item]
    print(f"  {len(ids)} product IDs fetched from Game Pass catalog.")

    # Step 2: batch-fetch product titles
    titles: set[str] = set()
    total_batches = (len(ids) + XGP_BATCH_SIZE - 1) // XGP_BATCH_SIZE
    for i in range(0, len(ids), XGP_BATCH_SIZE):
        batch = ids[i:i + XGP_BATCH_SIZE]
        batch_num = i // XGP_BATCH_SIZE + 1
        try:
            r = requests.get(
                XGP_CATALOG_URL,
                params={
                    "bigIds": ",".join(batch),
                    "market": "US",
                    "languages": "en-us",
                    "MS-CV": "DGU1mcuYo0WMMp.1",
                },
                timeout=15,
            )
            r.raise_for_status()
            for product in r.json().get("Products", []):
                for lp in product.get("LocalizedProperties", []):
                    title = lp.get("ProductTitle", "").strip()
                    if title:
                        titles.add(normalize_name(title))
                        break
        except Exception as e:
            print(f"  ⚠ Batch {batch_num}/{total_batches} failed: {e}", file=sys.stderr)
        time.sleep(0.3)

    return titles


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    global REQUEST_DELAY

    parser = argparse.ArgumentParser(description="Update Steam data and XGP availability in Coop Games Gist")
    parser.add_argument("--gist-id",  default=os.environ.get("GIST_ID"),     help="GitHub Gist ID")
    parser.add_argument("--pat",      default=os.environ.get("GITHUB_PAT"),  help="GitHub Personal Access Token (gist scope)")
    parser.add_argument("--full",       action="store_true", help="Refresh all games (default: only new games without Steam data)")
    parser.add_argument("--candidates", action="store_true", help="Refresh candidate and replay games only")
    parser.add_argument("--favorites",  action="store_true", help="Refresh favorite games only")
    parser.add_argument("--dry-run",    action="store_true", help="Fetch and print, do not write back to Gist")
    parser.add_argument("--skip-xgp", action="store_true", help="Skip PC Game Pass availability check")
    parser.add_argument("--delay",    type=float, default=REQUEST_DELAY,     help="Seconds between Steam API requests (default: 1.2)")
    args = parser.parse_args()

    REQUEST_DELAY = args.delay

    if not args.gist_id or not args.pat:
        print("Error: --gist-id and --pat (or GIST_ID / GITHUB_PAT env vars) are required.")
        sys.exit(1)

    # --- Fetch Gist ---
    print(f"Fetching Gist {args.gist_id}...")
    gist = gist_get(args.gist_id, args.pat)
    raw = gist.get("files", {}).get(GIST_FILE, {}).get("content")
    if not raw:
        print(f"Error: '{GIST_FILE}' not found in Gist.")
        sys.exit(1)

    data = json.loads(raw)
    watchlist = data.get("watchlist", [])
    games_with_appid = [g for g in watchlist if g.get("appid")]

    def is_new(g):
        """Game has an AppID but no Steam data fetched yet."""
        steam = g.get("steam", {})
        return g.get("appid") and not steam.get("steam_updated")

    new_games = [g for g in watchlist if is_new(g)]
    candidate_games = [g for g in games_with_appid if g.get("status") in ("candidate", "replay")]
    favorite_games = [g for g in games_with_appid if g.get("favorite")]
    print(f"{len(watchlist)} games in Gist, {len(games_with_appid)} with Steam AppID, {len(new_games)} without Steam data.")
    print(f"  {len(candidate_games)} candidates/replays, {len(favorite_games)} favorites.\n")

    # Priority: --full > --candidates > --favorites > default (new only)
    if args.full:
        process_list = watchlist
        mode = "all games"
    elif args.candidates:
        process_list = candidate_games
        mode = "candidates & replays"
    elif args.favorites:
        process_list = favorite_games
        mode = "favorites"
    else:
        process_list = new_games
        mode = "new games only"

    if not process_list:
        print(f"No games to process ({mode}). Use --full to refresh all.")
        return

    # --- Fetch PC Game Pass catalog ---
    xgp_titles: set[str] = set()
    if not args.skip_xgp:
        print("Fetching PC Game Pass catalog...")
        try:
            xgp_titles = fetch_xgp_catalog()
            print(f"  {len(xgp_titles)} titles in PC Game Pass.\n")
        except Exception as e:
            print(f"⚠ Could not load XGP catalog: {e} — skipping XGP check.\n", file=sys.stderr)

    # --- Fetch Steam data and check XGP ---
    updated = 0
    steam_blocked = False
    review_source = ReviewSource()
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"Processing {len(process_list)} games ({mode})...\n")

    for i, game in enumerate(process_list, 1):
        appid = game.get("appid")
        name  = game.get("name", "?")
        changes = []

        print(f"[{i}/{len(process_list)}] {name}"
              f"{f' (AppID {appid})' if appid else ' (no AppID)'}...", end=" ", flush=True)

        steam = None
        if appid and not steam_blocked:
            try:
                steam = fetch_steam_data(int(appid), review_source)
            except RateLimited as e:
                steam_blocked = True
                print(f"\n⚠ Steam keeps rate-limiting ({e}). Skipping remaining Steam "
                      f"fetches; data fetched so far is still saved. Re-run later to finish.\n",
                      file=sys.stderr)

        if steam:
            steam_obj = game.setdefault("steam", {})
            for key in ("steam_status", "price", "review_pct", "review_count", "release_date"):
                if steam[key] is not None and steam_obj.get(key) != steam[key]:
                    steam_obj[key] = steam[key]
                    changes.append(key)

            steam_obj["steam_updated"] = timestamp

            # Migrate: remove legacy flat top-level Steam fields if present
            for key in ("steam_status", "price", "review_pct", "review_count", "steam_updated"):
                game.pop(key, None)
            updated += 1

            status_str = steam["steam_status"]
            review_str = f"{steam['review_pct']}%" if steam["review_pct"] else "—"
            price_str  = steam["price"] or "—"
            suffix     = f"{status_str} | {price_str} | {review_str}"
        elif appid and steam_blocked:
            suffix = "Steam skipped (rate limited)"
        elif appid:
            suffix = "no Steam details (kept existing data)"
        else:
            suffix = "no Steam data"

        # XGP check — works for all games regardless of AppID
        if xgp_titles:
            is_xgp = normalize_name(name) in xgp_titles
            if game.get("xgp") != is_xgp:
                game["xgp"] = is_xgp
                changes.append("xgp+" if is_xgp else "xgp-")

        xgp_str = " [XGP]" if game.get("xgp") else ""
        print(f"{suffix}{xgp_str}" + (f" ({', '.join(changes)} changed)" if changes else ""))

    print(f"\n{updated} games processed." +
          (" Steam fetch was cut short by rate limiting — re-run later." if steam_blocked else ""))

    if args.dry_run:
        print("Dry-run: Gist not updated.")
        return

    # --- Update metadata ---
    data["lastModified"]   = timestamp
    data["lastModifiedBy"] = "steam_refresh"

    # --- Write Gist ---
    print("Writing Gist...")
    gist_patch(args.gist_id, args.pat, json.dumps(data, ensure_ascii=False, indent=2))
    print(f"✅ Gist updated ({timestamp})")


if __name__ == "__main__":
    main()
