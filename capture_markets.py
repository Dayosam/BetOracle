"""Records the markets SportyBet really offers, per sport.

Phone use (through app.py's link): open
  /api/capture?sport=football&n=10&key=YOURKEY            first 40 markets, short text
  /api/capture?sport=football&offset=40&key=YOURKEY       next 40 (no new SportyBet calls)
  /api/capture?sport=football&fresh=1&key=YOURKEY         capture again
Computer use:  python capture_markets.py football 40   (writes catalogue_football.json)

Nothing is invented: every line comes from a live SportyBet response.
Noise markets (BetBuilder combos with thousands of ids) are counted but not listed.
"""
import json
import sys
import time

import sportybet as sb

PAUSE = 1.5          # seconds between requests
PAGES = 3            # pages of 100 matches fetched for the sample
NOISE = ("betbuilder", "precanned")   # generated combo markets, not real market types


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
    step = max(1, len(out) // max(n, 1))      # spread the sample across the list
    return out[::step][:n]


def capture(sport, n):
    events = sample_events(sport, n)
    print(f"{sport}: sampling {len(events)} matches", flush=True)
    cat, noise_ids, stopped = {}, set(), ""
    for i, ev in enumerate(events, 1):
        try:
            markets = sb.event_markets(ev["event_id"])
        except Exception as e:
            stopped = f"stopped at match {i}: {e}"
            print("  " + stopped, flush=True)
            break
        for m in markets:
            key = str(m.get("id"))
            name = str(m.get("desc") or m.get("name") or "")
            if any(w in name.lower() for w in NOISE):
                noise_ids.add(key)
                continue
            row = cat.setdefault(key, {"market_id": key, "names": set(), "specifiers": set(),
                                       "outcomes": {}, "events_seen": 0, "example_event": ev["event_id"]})
            row["names"].add(name)
            if m.get("specifier"):
                row["specifiers"].add(str(m["specifier"]))
            row["events_seen"] += 1
            for o in m.get("outcomes") or []:
                row["outcomes"].setdefault(str(o.get("id")), set()).add(str(o.get("desc") or ""))
        print(f"  {i}/{len(events)} {ev['home']} v {ev['away']}: {len(cat)} market ids so far", flush=True)
        time.sleep(PAUSE)

    result = {
        "sport": sport,
        "sampled_events": len(events),
        "ignored_noise_market_ids": sorted(noise_ids),
        "stopped": stopped,
        "markets": sorted(
            ({
                "market_id": r["market_id"],
                "names": sorted(r["names"]),
                "specifiers_seen": sorted(r["specifiers"]),
                "outcomes": {k: sorted(v) for k, v in r["outcomes"].items()},
                "events_seen": r["events_seen"],
                "example_event": r["example_event"],
            } for r in cat.values()),
            key=lambda r: (-r["events_seen"], r["market_id"]),
        ),
    }
    path = f"catalogue_{sport.replace(' ', '_')}.json"
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(result, f, indent=1, ensure_ascii=False)
    except OSError:
        pass
    print(f"{sport}: {len(result['markets'])} distinct market ids", flush=True)
    return result


def _cut(s, n):
    s = str(s)
    return s if len(s) <= n else s[: n - 1] + "…"


def compact(result, offset=0, limit=40):
    """Short plain text, one market per line, so it fits on a phone screen."""
    ms = result["markets"]
    lines = [
        f'{result["sport"]}: {len(ms)} markets from {result["sampled_events"]} matches '
        f'(ignored {len(result["ignored_noise_market_ids"])} BetBuilder ids). Showing {offset + 1}-{min(offset + limit, len(ms))}.',
    ]
    if result.get("stopped"):
        lines.append("NOTE " + result["stopped"])
    for r in ms[offset: offset + limit]:
        if any(k.startswith("pre:playerprops") for k in r["outcomes"]):
            lines.append(
                f'{r["market_id"]} | {_cut(" / ".join(r["names"]), 40)} | seen {r["events_seen"]} | '
                f'PLAYER MARKET, {len(r["outcomes"])} outcomes, ids look like pre:playerprops:<match>:<player>:<n>'
            )
            continue
        outs = []
        for oid, labels in list(r["outcomes"].items())[:8]:
            outs.append(f"{oid}={_cut(labels[0] if labels else '', 18)}")
        spec = ",".join(_cut(x, 14) for x in r["specifiers_seen"][:4])
        more = len(r["specifiers_seen"]) - 4
        if more > 0:
            spec += f" (+{more})"
        extra = len(r["outcomes"]) - 8
        lines.append(
            f'{r["market_id"]} | {_cut(" / ".join(r["names"]), 40)} | seen {r["events_seen"]} | '
            f'lines: {spec or "-"} | outs: {" ".join(outs)}{f" (+{extra})" if extra > 0 else ""}'
        )
    if offset + limit < len(ms):
        lines.append(f"-- next: add &offset={offset + limit} to the link")
    else:
        lines.append("-- end")
    return "\n".join(lines)


# ---- web link (used by app.py) ----
import os
from fastapi import APIRouter
from fastapi.responses import PlainTextResponse

router = APIRouter()
_LAST = {}


@router.get("/api/capture", response_class=PlainTextResponse)
def capture_endpoint(sport: str = "football", n: int = 10, offset: int = 0, limit: int = 40,
                     fresh: int = 0, key: str = ""):
    if not key or key != os.getenv("ADMIN_KEY", ""):
        return "wrong key"
    try:
        if fresh or sport not in _LAST:
            _LAST[sport] = capture(sport, min(n, 15))
        return compact(_LAST[sport], max(offset, 0), max(1, min(limit, 80)))
    except Exception as e:
        return f"error: {type(e).__name__}: {e}"


if __name__ == "__main__":
    which = sys.argv[1] if len(sys.argv) > 1 else "football"
    n = int(sys.argv[2]) if len(sys.argv) > 2 else 30
    sports = ["football", "basketball", "ice hockey"] if which == "all" else [which]
    for s in sports:
        capture(s, n)
