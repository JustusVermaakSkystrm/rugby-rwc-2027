"""Incremental result ingestion: keep data/results.csv current.

The historical results.csv was assembled by a one-off ESPN sweep (see
scripts/). This module does the same fetch for a *recent* window only and
appends any newly-completed men's international test that isn't already on
file — so re-running `python -m rugby.run update` (hourly, in the cloud)
keeps team ratings sharp as warm-up tests through 2026-2027 are played,
without a manual rebuild.

Try counts are derived from ESPN's scoring-play details (the same method the
full build used), so freshly-ingested matches carry tries for the
bonus-point model. Every failure path degrades to "added nothing".
"""

from __future__ import annotations

import json
import urllib.request
from collections import Counter
from datetime import date, timedelta

import numpy as np
import pandas as pd

from .dataset import DATA_DIR

RESULTS_PATH = DATA_DIR / "results.csv"
UPCOMING_PATH = DATA_DIR / "upcoming_fixtures.csv"
# ESPN's scoreboard accepts `dates=YYYYMMDD`, `YYYYMM` or `YYYY`. Since
# ~2026-09 it answers HTTP 400 to the `YYYYMMDD-YYYYMMDD` range form, which
# silently froze ingestion for three months — so windows are fetched one
# calendar month at a time and filtered locally (see _fetch_window).
SCOREBOARD_URL = ("https://site.api.espn.com/apis/site/v2/sports/rugby/"
                  "{league}/scoreboard?dates={period}")

# Never look back further than this when catching up after an outage.
MAX_CATCHUP_DAYS = 400

# ESPN scoreboard league ids that carry men's international tests. 17567 is the
# World Rugby Nations Championship — the July tours and the November (Autumn)
# windows, including the July 2026 series and the finals. 289234 is the broad
# catch-all for other internationals (most Pacific / South-American Tier-2
# tests etc.). The Six Nations and Rugby Championship feeds add their own
# fixtures. Known gap: ESPN exposes no Rugby Europe Championship feed, so
# Georgia / Spain / Portugal / Romania's internal competition isn't ingested
# (their cross-tier tests still are).
LEAGUES = {
    "17567": "Nations Championship",
    "289234": "International Test Match",
    "180659": "Six Nations",
    "244293": "Rugby Championship",
    "164205": "Rugby World Cup",
}

# ESPN display name -> canonical name used across results.csv (matches the
# normalisation the full build used).
NORM = {
    "United States of America": "United States", "USA": "United States",
    "Hong Kong": "Hong Kong China", "Hong Kong, China": "Hong Kong China",
    "Korea Republic": "South Korea", "Czechia": "Czech Republic",
    "Cote d'Ivoire": "Ivory Coast", "Côte d'Ivoire": "Ivory Coast",
    "Western Samoa": "Samoa",
}
NOT_NATIONAL = {"Cambridge", "Oxford", "Barbarians", "British & Irish Lions"}


def _norm(name) -> str | None:
    if name is None:
        return None
    name = str(name).strip()
    return NORM.get(name, name)


def _venue_countries() -> dict:
    import json
    path = DATA_DIR / "venue_countries.json"
    if not path.exists():
        return {}
    with open(path) as f:
        return json.load(f).get("venues", {})


def _infer_neutral(espn_neutral: bool, venue_name: str,
                   home: str, away: str) -> bool:
    """ESPN's neutralSite flag misses overseas tests (South Africa v New
    Zealand in Baltimore reads as a home game). Its venue *address* is no help
    either — it reports 'Reunion' for the Stade de France and nothing for M&T
    Bank Stadium — so inferring from it produces false neutrals. Instead trust
    ESPN when it says neutral, and otherwise consult a curated stadium map:
    a venue in neither side's country is a neutral venue. Unknown stadium ->
    leave ESPN's flag alone."""
    if espn_neutral:
        return True
    vc = _venue_countries().get((venue_name or "").strip())
    if not vc:
        return False
    return vc != home and vc != away


def _fetch(url: str, tries: int = 3) -> dict | None:
    for i in range(tries):
        try:
            # ESPN's Akamai edge 403s browser-style User-Agents (Mozilla/…,
            # Safari/…) that lack a real browser TLS/cookie fingerprint, but
            # allowlists known tool UAs. A curl UA passes; a spoofed browser
            # one does not. (Regressed ~2026-08, froze the hourly ingest.)
            req = urllib.request.Request(url, headers={"User-Agent": "curl/8.7.1"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except Exception:
            continue
    return None


def _months(start: date, end: date) -> list[str]:
    """Every calendar month touched by [start, end], as YYYYMM strings."""
    out, y, m = [], start.year, start.month
    while (y, m) <= (end.year, end.month):
        out.append(f"{y:04d}{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def _fetch_window(league: str, start: date, end: date) -> list[dict] | None:
    """All scoreboard events for `league` dated within [start, end]
    (inclusive), fetched month by month. None if every request failed, so
    callers can tell "ESPN unreachable" from "no matches"."""
    events, any_ok = [], False
    lo, hi = start.isoformat(), end.isoformat()
    for period in _months(start, end):
        payload = _fetch(SCOREBOARD_URL.format(league=league, period=period))
        if payload is None:
            print(f"  ingest: fetch failed league {league} {period}")
            continue
        any_ok = True
        for e in payload.get("events", []):
            if lo <= (e.get("date") or "")[:10] <= hi:
                events.append(e)
    return events if any_ok else None


def _catchup_days(default: int) -> int:
    """Look back to just before the newest result on file, so an ingestion
    outage longer than the normal window is backfilled automatically."""
    try:
        last = pd.to_datetime(pd.read_csv(RESULTS_PATH, usecols=["date"])["date"],
                              errors="coerce").max().date()
        gap = (date.today() - last).days + 3
        return max(default, min(gap, MAX_CATCHUP_DAYS))
    except Exception:
        return default


def _parse_event(e: dict, league_name: str) -> dict | None:
    comps = e.get("competitions") or []
    if not comps:
        return None
    c = comps[0]
    if not (c.get("status", {}).get("type", {}) or {}).get("completed"):
        return None
    cs = c.get("competitors") or []
    if len(cs) != 2:
        return None
    tries = Counter()
    for dd in c.get("details", []):
        if "try" in ((dd.get("type", {}) or {}).get("text", "") or "").lower():
            tid = (dd.get("team", {}) or {}).get("id")
            if tid:
                tries[tid] += 1
    home = next((x for x in cs if x.get("homeAway") == "home"), cs[0])
    away = next((x for x in cs if x.get("homeAway") == "away"), cs[1])
    ht, at = _norm(home["team"]["displayName"]), _norm(away["team"]["displayName"])
    if not ht or not at or ht in NOT_NATIONAL or at in NOT_NATIONAL:
        return None
    try:
        hs, as_ = int(home["score"]), int(away["score"])
    except (TypeError, ValueError, KeyError):
        return None
    venue = c.get("venue") or {}
    addr = venue.get("address") or {}
    country = addr.get("state") or ""
    return {
        "date": e["date"][:10], "home_team": ht, "away_team": at,
        "home_score": hs, "away_score": as_,
        "tournament": league_name, "city": addr.get("city") or "",
        "country": country,
        "neutral": _infer_neutral(bool(c.get("neutralSite")),
                                  venue.get("fullName") or "", ht, at),
        "home_tries": tries.get(home["team"]["id"]),
        "away_tries": tries.get(away["team"]["id"]),
    }


def fetch_recent(days_back: int | None = None) -> list[dict]:
    """Completed internationals over the recent window, [] on any failure.
    The window reaches back at least 18 days, and further if results.csv
    has fallen behind (outage catch-up)."""
    days_back = _catchup_days(18) if days_back is None else days_back
    end = date.today() + timedelta(days=1)
    start = date.today() - timedelta(days=days_back)
    found, seen = [], set()
    for league, name in LEAGUES.items():
        events = _fetch_window(league, start, end)
        if not events:
            continue
        for e in events:
            rec = _parse_event(e, name)
            if rec is None:
                continue
            key = (rec["date"], frozenset((rec["home_team"], rec["away_team"])))
            if key not in seen:
                seen.add(key)
                found.append(rec)
    return found


def _parse_upcoming(e: dict, league_name: str) -> dict | None:
    """A scheduled (not-yet-played) international between two national teams."""
    comps = e.get("competitions") or []
    if not comps:
        return None
    c = comps[0]
    if (c.get("status", {}).get("type", {}) or {}).get("completed"):
        return None
    cs = c.get("competitors") or []
    if len(cs) != 2:
        return None
    home = next((x for x in cs if x.get("homeAway") == "home"), cs[0])
    away = next((x for x in cs if x.get("homeAway") == "away"), cs[1])
    ht, at = _norm(home["team"]["displayName"]), _norm(away["team"]["displayName"])
    if not ht or not at or ht in NOT_NATIONAL or at in NOT_NATIONAL or ht == at:
        return None
    venue = c.get("venue") or {}
    addr = venue.get("address") or {}
    country = addr.get("state") or ""
    venue_name = venue.get("fullName") or ""
    return {
        "date": e["date"][:10], "home_team": ht, "away_team": at,
        "tournament": league_name, "city": addr.get("city") or "",
        "country": country,
        "neutral": _infer_neutral(bool(c.get("neutralSite")), venue_name, ht, at),
        # Full ISO kick-off (UTC) and stadium, for the fixture listing.
        "kickoff_utc": e.get("date") or "",
        "venue": venue_name,
    }


def fetch_upcoming(days_ahead: int = 500) -> list[dict]:
    """Scheduled internationals over the run-in to the World Cup, [] on any
    failure. The horizon (~16 months to RWC 2027) is swept
    month by month (see _fetch_window)."""
    found, seen = [], set()
    start, end = date.today(), date.today() + timedelta(days=days_ahead)
    for league, name in LEAGUES.items():
        if name == "Rugby World Cup":
            continue          # the tournament simulator owns RWC fixtures
        for e in (_fetch_window(league, start, end) or []):
            rec = _parse_upcoming(e, name)
            if rec is None:
                continue
            key = (rec["date"], frozenset((rec["home_team"], rec["away_team"])))
            if key not in seen:
                seen.add(key)
                found.append(rec)
    return found


def refresh_upcoming_fixtures() -> int:
    """Cache the scheduled-internationals list to data/upcoming_fixtures.csv
    (so the prediction step has fixtures without a second network call).
    Returns the number written; leaves any existing file in place on failure."""
    upcoming = fetch_upcoming()
    if not upcoming:
        return 0
    df = pd.DataFrame(upcoming).sort_values("date", kind="stable")
    df["neutral"] = df["neutral"].map(lambda b: "True" if bool(b) else "False")
    df.to_csv(UPCOMING_PATH, index=False)
    return len(df)


def _fmt_try(x) -> str:
    return "" if x is None or (isinstance(x, float) and np.isnan(x)) else str(int(x))


def ingest_new_results() -> list[str]:
    """Append newly-completed internationals to results.csv (dedup on date +
    unordered team pair). Returns one description per match added."""
    recent = fetch_recent()
    if not recent or not RESULTS_PATH.exists():
        return []
    existing = pd.read_csv(RESULTS_PATH)
    existing["date"] = pd.to_datetime(existing["date"], errors="coerce").dt.strftime("%Y-%m-%d")
    have = {(r.date, frozenset((r.home_team, r.away_team)))
            for r in existing.itertuples(index=False)}

    new_rows, added = [], []
    for m in recent:
        key = (m["date"], frozenset((m["home_team"], m["away_team"])))
        if key in have:
            continue
        have.add(key)
        new_rows.append({
            "date": m["date"], "home_team": m["home_team"],
            "away_team": m["away_team"], "home_score": m["home_score"],
            "away_score": m["away_score"], "tournament": m["tournament"],
            "city": m["city"], "country": m["country"],
            "neutral": "True" if m["neutral"] else "False",
            "home_tries": _fmt_try(m["home_tries"]),
            "away_tries": _fmt_try(m["away_tries"]),
        })
        added.append(f"{m['home_team']} {m['home_score']}-{m['away_score']} "
                     f"{m['away_team']} ({m['date']})")
    if not new_rows:
        return []
    combined = pd.concat([existing, pd.DataFrame(new_rows)], ignore_index=True)
    combined = combined.sort_values("date", kind="stable").reset_index(drop=True)
    combined.to_csv(RESULTS_PATH, index=False)
    return added
