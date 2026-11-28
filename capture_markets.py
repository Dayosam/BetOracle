"""Records every market SportyBet really offers, per sport, into catalogue_<sport>.json.

Run next to sportybet.py:
    python capture_markets.py football 40
    python capture_markets.py basketball 30
    python capture_markets.py tennis 30
    python capture_markets.py baseball 30
    (or: python capture_markets.py all 25)

The second number is how many matches to sample per sport. It is slow on purpose
(pauses between requests) so SportyBet does not block you. Stops at once on HTTP 202.
Nothing is invented: every entry comes from a live SportyBet response.
"""
import json
import sys
import time

import sportybet as sb

PAUSE = 1.5          # seconds between requests
PAGES = 3            # pages of 100 matches fetched for the sample


def sample_events(sport, n):
    sid = sb.SPORTS[sport]
    out = []
    for page in range(1, PAGES + 1):
        d = sb._get(
            "/factsCenter/pcUpcomingEvents",
            {"sportId": sid, "marketId": sb.LIST_IDS, "pageSize": 100, "pageNum": page, "todayGames": "false"},
            0,
        ) or {}
        for t in d.get("tournaments") or []:
            for e in t.get("events") or []:
                out.append({"event_id": e["eventId"], "home": e["homeTeamName"], "away": e["awayTeamName"],
                            "league": f'{t.get("categoryName", "")} {t.get("name", "")}'.strip()})
        if not d.get("tournaments"):
            break
        time.sleep(PAUSE)
    # spread the sample across the list instead of taking only the first matches
    step = max(1, len(out) // max(n, 1))
    return out[::step][:n]


def capture(sport, n):
    events = sample_events(sport, n)
    print(f"{sport}: sampling {len(events)} matches", flush=True)
    cat = {}
    for i, ev in enumerate(events, 1):
        try:
            markets = sb.event_markets(ev["event_id"])
        except Exception as e:
            print(f"  stopped at match {i}: {e}", flush=True)
            break
        for m in markets:
            key = str(m.get("id"))
            row = cat.setdefault(key, {
                "market_id": key,
                "names": set(),
                "specifiers": set(),
                "outcomes": {},
                "events_seen": 0,
                "example_event": ev["event_id"],
            })
            row["names"].add(str(m.get("desc") or m.get("name") or ""))
            if m.get("specifier"):
                row["specifiers"].add(str(m["specifier"]))
            row["events_seen"] += 1
            for o in m.get("outcomes") or []:
                row["outcomes"].setdefault(str(o.get("id")), set()).add(str(o.get("desc") or ""))
        print(f"  {i}/{len(events)} {ev['home']} v {ev['away']}: {len(markets)} markets, {len(cat)} distinct so far", flush=True)
        time.sleep(PAUSE)

    result = {
        "sport": sport,
        "sampled_events": len(events),
        "markets": sorted(
            ({
                "market_id": r["market_id"],
                "names": sorted(r["names"]),
                "specifiers_seen": sorted(r["specifiers"])[:40],
                "outcomes": {k: sorted(v) for k, v in r["outcomes"].items()},
                "events_seen": r["events_seen"],
                "example_event": r["example_event"],
            } for r in cat.values()),
            key=lambda r: -r["events_seen"],
        ),
    }
    path = f"catalogue_{sport.replace(' ', '_')}.json"
    with open(path, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=1, ensure_ascii=False)
    print(f"{sport}: wrote {path} ({len(result['markets'])} distinct market ids)", flush=True)
    return result


# ---- web link (used by app.py: two lines, see instructions) ----
import os
from fastapi import APIRouter

router = APIRouter()


@router.get("/api/capture")
def capture_endpoint(sport: str = "football", n: int = 10, key: str = ""):
    if not key or key != os.getenv("ADMIN_KEY", ""):
        return {"error": "wrong key"}
    try:
        return capture(sport, min(n, 15))
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}


if __name__ == "__main__":
    which = sys.argv[1] if len(sys.argv) > 1 else "football"
    n = int(sys.argv[2]) if len(sys.argv) > 2 else 30
    sports = ["football", "basketball", "ice hockey"] if which == "all" else [which]
    for s in sports:
        capture(s, n)
