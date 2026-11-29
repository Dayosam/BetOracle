"""Matcher for football, basketball and ice hockey over/under markets, with real SportyBet odds.

Handles requests the old football flow cannot:
  - other sports:      "basketball total points over 160.5", "hockey over 5.5 including overtime"
  - extra statistics:  "corners over 9.5", "goal kicks over 12.5", "cards over 4.5", "shots on target over 9.5"
  - halves / quarters / periods / one team:  "first half corners over 4.5", "1st quarter over 40.5",
                                             "home team shots over 11.5"

Rules (from the project brief):
  - The market and line must really exist on SportyBet for that match. Nothing is substituted.
  - Regular time and overtime markets are never mixed. If only the other one exists, it is reported, not used.
  - Full match, half, quarter and period markets are never mixed.
  - These picks come from SportyBet's real board only. NO statistics were checked, and the reply says so.

Hook (2 lines at the very end of app.py):
    import generic_market
    generic_market.install(globals())
"""
import re
import time
import traceback
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, wait

import sportybet
from market_catalogue import classify, line_param

NUM = {"1st": 1, "first": 1, "2nd": 2, "second": 2, "3rd": 3, "third": 3, "4th": 4, "fourth": 4}

STAT_PATTERNS = [
    (r"shots?\s+on\s+(target|goal)|\bsot\b", "shots_on_target"),
    (r"\bshots?\b", "shots"),
    (r"goal[\s-]?kicks?", "goal_kicks"),
    (r"throw[\s-]?ins?", "throw_ins"),
    (r"\bcorners?\b", "corners"),
    (r"booking\s+points?", "booking_points"),
    (r"\b(bookings?|cards?|yellow\s+cards?)\b", "bookings"),
    (r"\bfouls?\b", "fouls"),
    (r"\boffsides?\b", "offsides"),
    (r"\btackles?\b", "tackles"),
    (r"\b(posts?|crossbars?|woodwork)\b", "posts"),
    (r"\bpoints?\b", "points"),
    (r"\bgoals?\b", "goals"),
]
STAT_LABEL = {
    "goals": "goals", "points": "points", "corners": "corners", "bookings": "bookings (cards)",
    "booking_points": "booking points", "shots": "shots", "shots_on_target": "shots on target",
    "fouls": "fouls", "offsides": "offsides", "throw_ins": "throw-ins", "goal_kicks": "goal kicks",
    "tackles": "tackles", "posts": "posts and crossbars",
}
EXTRA = {"corners", "bookings", "booking_points", "shots", "shots_on_target", "fouls", "offsides",
         "throw_ins", "goal_kicks", "tackles", "posts"}

NOTE_NO_STATS = ("No statistics were checked for these picks: they come straight from SportyBet's real "
                 "market board (real line, real odds). Treat them as odds only, not as predictions.")


MIXED_SPORTS_MSG = (
    "A ticket that mixes sports is not built yet, and I do not want to guess at it. Right now one ticket is one sport:\n\n"
    "- Football: stats-checked picks. \"Give me your best 10 odds\" already mixes many football markets in one ticket.\n"
    "- Basketball or hockey: real markets and odds from SportyBet, no stats checks yet. "
    "For example: \"basketball total points over 160.5 including overtime\" or \"hockey over 5.5\".\n\n"
    "Ask for each sport separately and you get one booking code per sport.")


# ------------------------------------------------------------------
# understanding the message
# ------------------------------------------------------------------

def parse_generic(t):
    t = (t or "").lower()

    sport = "football"
    if re.search(r"\b(basketball|nba|euroleague|hoops)\b", t):
        sport = "basketball"
    elif re.search(r"\b(ice\s+hockey|hockey|nhl|khl)\b", t):
        sport = "ice hockey"

    stat, explicit = None, False
    for pat, name in STAT_PATTERNS:
        if re.search(pat, t):
            if name == "points" and sport != "basketball":
                continue
            stat, explicit = name, True
            break
    if stat is None:
        stat = "points" if sport == "basketball" else "goals"

    period, pnum = "full", None
    m = re.search(r"\b(1st|first|2nd|second)[\s-]+half\b|\b([12])h\b", t)
    if m:
        word = m.group(1) or ""
        num = NUM.get(word) or int(m.group(2) or 1)
        period = "1h" if num == 1 else "2h"
    else:
        m = re.search(r"\b(1st|first|2nd|second|3rd|third|4th|fourth)[\s-]+quarter\b|\bquarter\s*([1-4])\b", t)
        if m:
            period, pnum = "quarter", NUM.get(m.group(1)) or int(m.group(2))
        elif re.search(r"\bquarters?\b", t):
            period = "quarter"
        else:
            m = re.search(r"\b(1st|first|2nd|second|3rd|third)[\s-]+period\b|\bperiod\s*([1-3])\b", t)
            if m:
                period, pnum = "period", NUM.get(m.group(1)) or int(m.group(2))
            elif re.search(r"\bperiods?\b", t):
                period = "period"

    scope = "match"
    if re.search(r"\bhome(\s+team)?\b(?!\s+(or|and|win|draw))", t):
        scope = "home"
    elif re.search(r"\baway(\s+team)?\b(?!\s+(or|and|win|draw))", t):
        scope = "away"

    side, line = None, None
    m = re.search(r"\b(over|under|o|u)\s*(\d+(?:[.,]\d+)?)\b", t)
    if m:
        side = "over" if m.group(1) in ("over", "o") else "under"
        line = float(m.group(2).replace(",", "."))

    ot = None
    if re.search(r"incl(uding|uded|\.)?\s*(ot|overtime|extra time|penalties)|with\s+(ot|overtime)", t):
        ot = True
    elif re.search(r"regulation|regular\s+time|excluding\s+(ot|overtime)|no\s+overtime|without\s+overtime", t):
        ot = False

    return {"sport": sport, "stat": stat, "stat_explicit": explicit, "period": period, "pnum": pnum,
            "scope": scope, "side": side, "line": line, "ot": ot}


def wanted(sp):
    """Should this message go to the generic matcher instead of the old football flow?"""
    if sp["sport"] != "football":
        return True
    if sp["stat_explicit"] and sp["stat"] in EXTRA:
        return True
    if sp["side"] and sp["line"] is not None and (sp["period"] != "full" or sp["scope"] != "match"):
        return True
    return False


def describe(sp):
    parts = []
    if sp["period"] == "1h":
        parts.append("1st half")
    elif sp["period"] == "2h":
        parts.append("2nd half")
    elif sp["period"] == "quarter":
        parts.append(f"quarter {sp['pnum']}" if sp["pnum"] else "quarter")
    elif sp["period"] == "period":
        parts.append(f"period {sp['pnum']}" if sp["pnum"] else "period")
    if sp["scope"] != "match":
        parts.append(f"{sp['scope']} team")
    parts.append(STAT_LABEL.get(sp["stat"], sp["stat"]))
    parts.append("total")
    return " ".join(parts)


def ot_wanted(sp):
    """Basketball / hockey: regulation time unless the user said overtime. Football: not used."""
    if sp["sport"] == "football":
        return None
    return bool(sp["ot"]) if sp["ot"] is not None else False


def ot_text(sp):
    w = ot_wanted(sp)
    if w is None:
        return ""
    return "including overtime" if w else "regulation time only"


# ------------------------------------------------------------------
# finding the market on one event page
# ------------------------------------------------------------------

def find_in_event(ev, sp):
    """Look through one event's real markets.
    Returns {"leg": leg|None, "lines": [lines offered by the matching market],
             "ot_alt": [lines offered by the same market with the other overtime setting]}"""
    sport = sp["sport"]
    want_ot = ot_wanted(sp)
    res = {"leg": None, "lines": [], "ot_alt": []}

    for m in sportybet.event_markets(ev["event_id"]):
        if m.get("status") not in (None, 0):
            continue
        outs = m.get("outcomes") or []
        labels = [str(o.get("desc") or "").strip().lower() for o in outs]
        if not (any(x.startswith("over") for x in labels) and any(x.startswith("under") for x in labels)):
            continue
        spec = m.get("specifier") or ""
        sd = line_param(spec)
        if not isinstance(sd.get("total"), float):
            continue

        c = classify(sport, m.get("desc"), ev["home"], ev["away"], [o.get("id") for o in outs])
        if c["player_market"] or c["combined"]:
            continue
        if c["stat"] != sp["stat"] or c["period"] != sp["period"] or c["scope"] != sp["scope"]:
            continue
        if sp["period"] == "quarter" and sd.get("quarternr") != float(sp["pnum"] or -1):
            continue
        if sp["period"] == "period" and sd.get("periodnr") != float(sp["pnum"] or -1):
            continue
        if want_ot is not None and c["includes_ot"] != want_ot:
            res["ot_alt"].append(sd["total"])
            continue

        res["lines"].append(sd["total"])

        if res["leg"] or sp["side"] is None or sp["line"] is None:
            continue
        if abs(sd["total"] - sp["line"]) > 1e-9:
            continue
        for o in outs:
            lab = str(o.get("desc") or "").strip().lower()
            if not lab.startswith(sp["side"]) or o.get("isActive") in (False, 0):
                continue
            try:
                odds = float(o["odds"])
            except Exception:
                continue
            res["leg"] = {
                "home": ev["home"], "away": ev["away"],
                "kickoff": datetime.fromtimestamp(ev["ms"] / 1000, timezone.utc).isoformat(),
                "sport": sport,
                "ref": f'{ev["event_id"]}|{m.get("id")}|{spec}|{o.get("id")}',
                "market": str(m.get("desc") or ""),
                "pick": str(o.get("desc") or ""),
                "show": f'{m.get("desc")}: {o.get("desc")}',
                "odds": odds,
                "reason": NOTE_NO_STATS,
                "league": ev.get("league", ""), "country": ev.get("country", ""),
                "tournament": ev.get("tournament", ""),
            }
            break

    res["lines"] = sorted(set(res["lines"]))
    res["ot_alt"] = sorted(set(res["ot_alt"]))
    return res


def _fmt_lines(lines, n=8):
    shown = ", ".join(f"{x:g}" for x in lines[:n])
    return shown + (f" (+{len(lines) - n} more)" if len(lines) > n else "")


# ------------------------------------------------------------------
# the request
# ------------------------------------------------------------------

def build(t, s, sp, g):
    t0 = time.time()
    sport = sp["sport"]
    label = describe(sp)

    if sp["period"] in ("quarter", "period") and not sp["pnum"]:
        return f"Which {sp['period']}? For example: \"{sport} 1st {sp['period']} total over 40.5\"."

    d_from, d_to, when = g["parse_dates"](t)
    count, _ = g["parse_numbers"](t)
    count = min(count or 5, 15)
    board_mode = sp["side"] is None or sp["line"] is None

    ex = ThreadPoolExecutor(max_workers=1)
    fu = ex.submit(sportybet._events, sport)
    done, _ = wait([fu], timeout=g["EVENTS_BUDGET"])
    ex.shutdown(wait=False)
    if not done:
        return "SportyBet's match list is still loading (the first load can take up to a minute). Ask again in a minute."
    try:
        all_ev = fu.result()
    except Exception as e:
        return f"SportyBet did not answer: {str(e) or type(e).__name__}"

    WAT = g["WAT"]
    start = datetime.combine(d_from, datetime.min.time(), tzinfo=WAT).timestamp() * 1000
    end = datetime.combine(d_to, datetime.min.time(), tzinfo=WAT).timestamp() * 1000 + 86400000
    now_ms = time.time() * 1000
    evs = [e for e in all_ev if max(start, now_ms) <= e["ms"] < end]

    pseudo = [{"league_name": e["league"], "_ev": e} for e in evs]
    pseudo, league_label = g["pick_leagues"](t, pseudo)
    evs = sorted((p["_ev"] for p in pseudo), key=lambda e: e["ms"])

    sent = s.setdefault("sent", set())
    if not re.search(r"\b(same|again|repeat)\b", t):
        evs = [e for e in evs if e["event_id"] not in sent]

    if not evs:
        return (f"SportyBet has no {'' if league_label == 'all leagues' else league_label + ' '}{sport} matches "
                f"left for {when}. Try another day.")

    cap = 6 if board_mode else min(max(count * 4, 8), 24)
    evs = evs[:cap]

    legs, board, checked, ot_alt_seen, errors = [], [], 0, [], 0
    for i in range(0, len(evs), 6):
        if time.time() - t0 > 60 or (not board_mode and len(legs) >= count):
            break
        batch = evs[i:i + 6]
        pool = ThreadPoolExecutor(max_workers=4)
        futs = {pool.submit(find_in_event, e, sp): e for e in batch}
        wait(list(futs), timeout=30)
        pool.shutdown(wait=False, cancel_futures=True)
        for fu2, e in futs.items():
            if not fu2.done():
                continue
            try:
                r = fu2.result()
            except Exception as ex2:
                errors += 1
                print("GENERIC LOOKUP ERROR:", e["home"], "v", e["away"], type(ex2).__name__, ex2, flush=True)
                continue
            checked += 1
            if r["lines"]:
                board.append((e, r["lines"]))
            if r["ot_alt"]:
                ot_alt_seen.append((e, r["ot_alt"]))
            if r["leg"] and len(legs) < count:
                legs.append(r["leg"])

    side_txt = f"{sp['side']} {sp['line']:g}" if not board_mode else ""
    scope_txt = ot_text(sp)

    # ---- no side / line given: show what is really offered
    if board_mode:
        if not board:
            msg = f"None of the {checked} {sport} matches I checked for {when} offer a {label}"
            msg += f" ({scope_txt})." if scope_txt else "."
            if ot_alt_seen:
                e, ls = ot_alt_seen[0]
                msg += (f" The overtime-inclusive version is offered, e.g. {e['home']} v {e['away']}: "
                        f"{_fmt_lines(ls)}. Say \"including overtime\" to use it.")
            return msg
        rows = "\n".join(f"- {e['home']} v {e['away']}: {_fmt_lines(ls)}" for e, ls in board[:5])
        return (f"SportyBet offers a {label}" + (f" ({scope_txt})" if scope_txt else "") +
                f" on these {sport} matches for {when}. Lines available:\n{rows}\n\n"
                f"Tell me over or under and a line, for example: \"{sport} {label.replace(' total', '')} over "
                f"{board[0][1][len(board[0][1]) // 2]:g}\".")

    # ---- over / under + line given
    if not legs:
        msg = (f"None of the {checked} {sport} matches I checked for {when} offer {label} {side_txt}"
               + (f" ({scope_txt})" if scope_txt else "") + " on SportyBet.")
        if board:
            e, ls = board[0]
            msg += f" Lines offered, e.g. {e['home']} v {e['away']}: {_fmt_lines(ls)}."
        if ot_alt_seen:
            e, ls = ot_alt_seen[0]
            msg += (f" The overtime-inclusive total is offered, e.g. {e['home']} v {e['away']}: {_fmt_lines(ls)}. "
                    f"I do not swap it in, because overtime markets settle differently. "
                    f"Say \"including overtime\" if you want it.")
        if errors:
            msg += f" ({errors} match page(s) did not load.)"
        return msg

    s["ticket"][:] = legs
    s["slips"] = []
    s["fresh"] = True
    sent.update(e["event_id"] for e in evs if any(l["home"] == e["home"] and l["away"] == e["away"] for l in legs))

    total = g["prod"](legs)
    head = f"🎟 **{sport.title()} {label} {side_txt}: {len(legs)} leg{'s' if len(legs) != 1 else ''}, {total} odds**"
    try:
        item = g["book_legs"](legs, s)
        code_line = f"📋 Code: [[code:{item['code']}]] — {item['games']} games, {item['odds']} odds."
    except Exception as e:
        code_line = f"Ticket built, but SportyBet booking failed: {type(e).__name__}: {e}\nTotal odds {total}"

    notes = [NOTE_NO_STATS]
    if scope_txt:
        notes.append(f"Settlement: {scope_txt}.")
    if len(legs) < count:
        notes.append(f"Only {len(legs)} of the {checked} matches I checked offer exactly {label} {side_txt}.")

    out = "\n\n".join([head, code_line, "\n".join(notes), "📊 **Picks**\n" + g["format_legs"](
        [{**x, "kickoff_short": g["kick_short"]({"kickoff_utc": x["kickoff"]})} for x in legs])])
    return out


def try_handle(msg, s, g):
    text = (msg or "").strip()
    t = text.lower()
    if not t or g["detect_code"](text):
        return None
    if re.search(r"\b(convert|remove|delete|drop|receipt|reset|forget|clear|start over)\b", t):
        return None
    if re.search(r"\bbook\b", t) and re.search(r"\b(this|it|that|ticket|slip|now)\b", t) and not re.search(r"\d", t):
        return None
    named = sum(bool(re.search(pat, t)) for pat in (
        r"\b(football|soccer)\b", r"\b(basketball|nba|euroleague|hoops)\b", r"\b(ice\s+hockey|hockey|nhl|khl)\b"))
    if named >= 2 or re.search(r"\b(different|all|every|multi|across|mixed)[\s-]+sports?\b", t):
        return MIXED_SPORTS_MSG
    sp = parse_generic(t)
    if not wanted(sp):
        return None
    return build(t, s, sp, g)


def install(g):
    """Called from the end of app.py: puts this matcher in front of the old handler.
    Anything it does not recognise goes to the old football flow unchanged."""
    orig = g["handle"]

    def handle(msg, s):
        try:
            r = try_handle(msg, s, g)
        except Exception as e:
            traceback.print_exc()
            return f"Something went wrong: {type(e).__name__}: {e}"
        return r if r is not None else orig(msg, s)

    g["handle"] = handle
    print("generic_market installed", flush=True)
