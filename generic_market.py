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

BASKET_RE = r"\b(basket[\s-]?ball|bball|nba|euroleague|hoops)\b"
HOCKEY_RE = r"\b(ice[\s-]*hockey|hockey|nhl|khl)\b"
FOOTBALL_RE = r"\b(football|soccer)\b"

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
    if re.search(BASKET_RE, t):
        sport = "basketball"
    elif re.search(HOCKEY_RE, t):
        sport = "ice hockey"

    stat, explicit, stats_set, rest = None, False, set(), t
    for pat, name in STAT_PATTERNS:
        if name == "points" and sport != "basketball":
            continue
        if re.search(pat, rest):
            stats_set.add(name)
            rest = re.sub(pat, " ", rest)
            if stat is None:
                stat, explicit = name, True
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

    return {"sport": sport, "stat": stat, "stat_explicit": explicit, "stats_set": stats_set, "period": period, "pnum": pnum,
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
    count, target = g["parse_numbers"](t)
    if count is None and target is None:
        count = 5
    count = min(count, 15) if count else None
    board_mode = sp["side"] is None or sp["line"] is None
    list_mode = board_mode and sport != "football" and not sp["stat_explicit"]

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
    s["_excluded_n"] = 0
    if not re.search(r"\b(same|again|repeat)\b", t):
        before_n = len(evs)
        evs = [e for e in evs if e["event_id"] not in sent]
        s["_excluded_n"] = before_n - len(evs)

    # big leagues first: they are the ones SportyBet adds corners, goal kicks, cards and so on to
    top = set(("champions league", "europa league", "conference league", "nba", "euroleague", "nhl", "ahl", "khl"))
    for v in (g.get("TOP_LEAGUES") or {}).values():
        top.update(v)
    evs = sorted(evs, key=lambda e: (0 if any(k in (e.get("league") or "").lower() for k in top) else 1, e["ms"]))

    if not evs:
        return (f"SportyBet has no {'' if league_label == 'all leagues' else league_label + ' '}{sport} matches "
                f"left for {when}. Try another day.")

    if list_mode and sport == "basketball":
        return predict_basketball(t, s, evs, when, count, target, g)

    if sport == "football" and board_mode:
        import football_stats_model as fsm
        if sp["stats_set"] & set(fsm.API_KEY):
            return predict_football_stats(t, s, sp, evs, when, count, target, g)

    if list_mode:
        rows = sorted(evs, key=lambda e: e["ms"])[:12]
        lines = "\n".join(
            f"- {g['kick_short']({'kickoff_utc': datetime.fromtimestamp(e['ms'] / 1000, timezone.utc).isoformat()})}"
            f" {e['home']} v {e['away']} ({e.get('league', '')})" for e in rows)
        return (f"{len(evs)} {sport} matches on SportyBet for {when}. First {len(rows)}:\n{lines}\n\n"
                f"I can find real markets and odds for a market you name, for example:\n"
                + ("- basketball total points over 160.5 including overtime\n- basketball 1st quarter over 40.5\n"
                   if sport == "basketball" else
                   "- hockey over 5.5\n- hockey 1st period over 1.5\n- hockey over 5.5 including overtime\n")
                + f"Stats-based {sport} predictions are not built yet, so I do not pick sides for you.")

    count = count or 5
    cap = 30 if board_mode else min(max(count * 6, 12), 30)
    evs = evs[:cap]

    legs, board, checked, ot_alt_seen, errors = [], [], 0, [], 0
    for i in range(0, len(evs), 6):
        if time.time() - t0 > 60 or (not board_mode and len(legs) >= count) or (board_mode and len(board) >= 5):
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
    dropped = []
    if legs and sport == "basketball" and sp["period"] == "full" and sp["scope"] == "match" \
            and sp["stat"] == "points" and ot_wanted(sp) is True:
        legs, dropped = annotate_basketball(legs, evs, sp)
    elif legs and sport == "football" and sp["period"] == "full" and sp["stat"] in ("shots", "shots_on_target", "fouls", "tackles", "bookings"):
        legs, dropped = annotate_football_stat(legs, evs, sp, g)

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
        if dropped:
            msg = (f"SportyBet offers {label} {side_txt} on {checked} matches, but my stats model does not back it:\n"
                   + "\n".join(f"- {d}" for d in dropped[:6]))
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

    notes = []
    if any(l["reason"] == NOTE_NO_STATS for l in legs):
        notes.append(NOTE_NO_STATS)
    for d in dropped[:5]:
        notes.append(f"Left out, the stats model leans the other way: {d}")
    if scope_txt:
        notes.append(f"Settlement: {scope_txt}.")
    if len(legs) < count:
        notes.append(f"Only {len(legs)} of the {checked} matches I checked offer exactly {label} {side_txt}.")

    out = "\n\n".join([head, code_line, "\n".join(notes), "📊 **Picks**\n" + g["format_legs"](
        [{**x, "kickoff_short": g["kick_short"]({"kickoff_utc": x["kickoff"]})} for x in legs])])
    return out


def _thin(cands, k=10):
    """At most k options per match, spread across the odds so the search has room to hit a target."""
    cands = sorted(cands, key=lambda c: c["odds"])
    if len(cands) <= k:
        return cands
    step = (len(cands) - 1) / (k - 1)
    return [cands[round(i * step)] for i in range(k)]


def pick_for_target(pool, target, tols=(0.08, 0.15, 0.30)):
    """pool = one list of candidate picks per match (each has odds and model chance p).
    Chooses at most one pick per match so the ticket lands on the target odds (target up to +8%, widening
    to +15% and +30% only if needed), and among the tickets that do, the one most likely to win.
    Returns (candidates, odds, tolerance_used). If the target cannot be reached it returns the closest ticket."""
    import math
    step = 0.004
    max_idx = int(math.log(target * (1 + tols[-1])) / step) + 2
    states = {0: (0.0, [])}
    for opts in pool:
        new = dict(states)
        for idx, (sc, ch) in states.items():
            for c in opts:
                j = idx + round(math.log(c["odds"]) / step)
                if j > max_idx:
                    continue
                val = sc + math.log(c["p"])
                if j not in new or val > new[j][0]:
                    new[j] = (val, ch + [c])
        states = new
    for tol in tols:
        best = None
        for sc, ch in states.values():
            if not ch:
                continue
            o = math.prod(c["odds"] for c in ch)
            if target <= o <= target * (1 + tol) and (best is None or sc > best[0]):
                best = (sc, ch, o)
        if best:
            return best[1], best[2], tol
    best = None
    for sc, ch in states.values():
        if ch:
            o = math.prod(c["odds"] for c in ch)
            gap = abs(math.log(o / target))
            if best is None or gap < best[0] or (gap == best[0] and sc > best[1]):
                best = (gap, sc, ch, o)
    return (best[2], best[3], None) if best else ([], 0.0, None)


def target_note(target, odds, tol):
    if tol is None:
        return (f"I could only reach {odds:.2f} odds, not {target:g}: not enough picks passed the checks. "
                f"I do not lower the standard to hit a number.")
    return f"Built to your target: {odds:.2f} odds for {target:g}."


def combined_note(legs):
    """Chance that EVERY leg wins, from the model chances (legs treated as independent). Honest about long accumulators."""
    ps = [l.get("model_p") for l in legs]
    if not legs or any(x is None for x in ps):
        return ""
    c = 1.0
    for x in ps:
        c *= x
    odds = 1.0
    for l in legs:
        odds *= l["odds"]
    return (f"Chance that all {len(legs)} legs win, by my model (legs treated as independent): {c:.1%}. "
            f"At {odds:.2f} odds that is roughly 1 in {1 / c:.0f}. Each leg alone is a likely pick, "
            f"but the more legs you stack, the less likely the whole ticket is to land.")


def annotate_basketball(legs, evs, sp):
    """Checks explicit 'total points over/under X incl. overtime' picks against the model.
    Keeps a pick when the model gives it at least 50%; drops it when the model leans the other way.
    A match with no stats data is kept and keeps the no-stats note."""
    import basketball_model as bm
    by_id = {e["event_id"]: e for e in evs}
    proj = bm.project_events([by_id[l["ref"].split("|", 1)[0]] for l in legs if l["ref"].split("|", 1)[0] in by_id])
    kept, dropped = [], []
    for l in legs:
        pr = proj.get(l["ref"].split("|", 1)[0])
        if not pr:
            kept.append(l)
            continue
        p = bm.p_total(pr, sp["line"], sp["side"])
        if p < 0.50:
            dropped.append(f"{l['home']} v {l['away']}: model chance of {sp['side']} {sp['line']:g} is only {p:.0%} "
                           f"(projected total {pr['mu_total']:.1f})")
            continue
        l["reason"] = bm.note_total(pr, sp["side"], sp["line"], p, l["odds"])
        kept.append(l)
    return kept, dropped


def predict_basketball(t, s, evs, when, count, target, g):
    """Different stats-based picks (totals, winner, handicap, all incl. overtime) from real SportyBet boards.
    Only likely, low-priced picks are used (see basketball_model.py: odds 1.20 to 1.55, model chance 68%+)."""
    import basketball_model as bm
    relaxed = bool(re.search(r"\b(risky|risk|loose)\b", t))
    evs = evs[:40]  # the filter is strict, so more matches are looked at to find enough that pass
    report = {}
    proj = bm.project_events(evs, report=report)

    def funnel():
        """Where did the matches go? (so a thin ticket is never a mystery)"""
        lines = [f"Of {len(evs)} basketball matches: {report.get('matched', 0)} found in my stats provider "
                 f"({report.get('games_loaded', 0)} games listed there), {len(proj)} with enough finished games "
                 f"(a team needs {bm.MIN_GAMES})."]
        if report.get("history_days") is not None:
            lines.append(f"Past results read: {report.get('history_games', 0)} finished games from "
                         f"{report['history_days']} recent days.")
            m = re.match(r"(\d+)/(\d+)$", str(report["history_days"]))
            if m and int(m.group(1)) < int(m.group(2)):
                lines.append("Only part of the recent days loaded (the stats server is slow). Ask again in a minute: "
                             "the rest loads next time and the days already loaded are remembered.")
        if s.get("_excluded_n"):
            lines.append(f"{s['_excluded_n']} basketball matches were left out because I already put them in an "
                         f"earlier ticket in this chat. Say \"reset matches\" to use them again.")
        if report.get("unmatched"):
            lines.append("Not found in the stats provider, e.g.: " + "; ".join(report["unmatched"][:4]))
            if report.get("near"):
                lines.append("Closest game the stats provider has at that time (a spelling difference or a missing game?): "
                             + "; ".join(report["near"][:3]))
        if report.get("short"):
            lines.append("Too few finished games, e.g.: " + "; ".join(report["short"][:3]))
        if report.get("slow"):
            lines.append(f"{report['slow']} team(s) were still loading, so asking again later may find more.")
        if report.get("failed"):
            lines.append("Errors: " + " | ".join(report["failed"][:2]))
        if report.get("errors"):
            lines.append("Errors: " + " | ".join(report["errors"][:2]))
        return "\n".join(lines)

    if not proj:
        hint = ("\nThe games still to come in this window are not in my stats provider. Try tomorrow's games, "
                "or ask again when more games are listed." if not report.get("matched") else "")
        return (f"No basketball match for {when} could be judged, and I do not guess without data.\n" + funnel() + hint)
    evs2 = [e for e in evs if e["event_id"] in proj][:24]

    pool = ThreadPoolExecutor(max_workers=4)
    futs = {pool.submit(sportybet.event_markets, e["event_id"]): e for e in evs2}
    wait(list(futs), timeout=40)
    pool.shutdown(wait=False, cancel_futures=True)

    by_family = {"total": [], "winner": [], "handicap": []}
    pool = []
    for fu, e in futs.items():
        if not fu.done() or fu.exception():
            continue
        cands = bm.candidates_for_event(e, proj[e["event_id"]], fu.result(), relaxed)
        if cands:
            pool.append(_thin(cands))
        for fam, c in bm.best_per_family(cands).items():
            by_family[fam].append((e, c))
    for fam in by_family:
        by_family[fam].sort(key=lambda x: -x[1]["p"])

    if not any(by_family.values()):
        return (f"{len(proj)} basketball matches had enough stats data, but no selection passed: "
                f"I only use picks priced {bm.MIN_ODDS:.2f} to {bm.MAX_ODDS:.2f} where my model chance is at least "
                f"{bm.MIN_P:.0%}. Add \"risky\" to loosen it a little.\n" + funnel())

    legs, used, hit = [], set(), None

    if target and not count:
        chosen, odds_, tol = pick_for_target(pool, target)
        legs = [c["leg"] for c in chosen]
        used = {l["ref"].split("|", 1)[0] for l in legs}
        hit = (odds_, tol)
    else:
        def done():
            return bool((count and len(legs) >= count) or (target and legs and g["prod"](legs) >= target))

        progress = True
        while progress and not done():
            progress = False
            for fam in ("total", "winner", "handicap"):
                if done():
                    break
                while by_family[fam]:
                    e, c = by_family[fam].pop(0)
                    if e["event_id"] in used:
                        continue
                    legs.append(c["leg"])
                    used.add(e["event_id"])
                    progress = True
                    break

    s["ticket"][:] = legs
    s["slips"] = []
    s["fresh"] = True
    s.setdefault("sent", set()).update(used)

    total = g["prod"](legs)
    head = f"🎟 **Basketball stats picks: {len(legs)} leg{'s' if len(legs) != 1 else ''}, {total} odds**"
    try:
        item = g["book_legs"](legs, s)
        # booked: SportyBet logo + code + copy button (the page draws the card), then the picks with their
        # stats note. No funnel text, target note or "chance all legs win" talk before the picks.
        return (f"📋 Code: [[code:{item['code']}|sportybet]] — {item['games']} games, {item['odds']} odds.\n\n"
                + "📊 **Picks**\n" + g["format_legs"](
                    [{**x, "kickoff_short": g["kick_short"]({"kickoff_utc": x["kickoff"]})} for x in legs]))
    except Exception as ex:
        code_line = f"Ticket built, but SportyBet booking failed: {type(ex).__name__}: {ex}\nTotal odds {total}"

    notes = [funnel(), "All picks include overtime, and each one has the model chance and confidence in its note.", combined_note(legs)]
    notes = [n for n in notes if n]
    if hit:
        notes.insert(0, target_note(target, hit[0], hit[1]))
    elif target and total < target * 0.9:
        notes.append(f"Only {len(legs)} selections passed the checks, so this ticket reaches {total} odds, "
                     f"not {target:g}. I do not lower the standard to hit a number.")
    if count and len(legs) < count:
        notes.append(f"You asked for {count} legs; only {len(legs)} passed.")

    return "\n\n".join([head, code_line, "\n".join(notes), "📊 **Picks**\n" + g["format_legs"](
        [{**x, "kickoff_short": g["kick_short"]({"kickoff_utc": x["kickoff"]})} for x in legs])])


def _football_pairs(evs, g, limit):
    """SportyBet events -> (event, SportAPI fixture) for the matches my stats provider covers."""
    dates = sorted({datetime.fromtimestamp(e["ms"] / 1000, timezone.utc).date() for e in evs})
    fixtures = []
    for d in dates:
        try:
            fixtures += g["sa_fixtures"](d)
        except Exception as e:
            print("FOOTBALL FIXTURES ERROR:", d, type(e).__name__, e, flush=True)
    pairs = []
    for e in evs:
        fx = g["match_fixture"](e, fixtures)
        if fx:
            pairs.append((e, fx))
        if len(pairs) >= limit:
            break
    return pairs


def annotate_football_stat(legs, evs, sp, g):
    """Checks an explicit 'shots / fouls / ... over X' pick against the model.
    Kept when the model gives it at least 50%; dropped when it leans the other way; kept with the
    no-stats note when there is no data for the match."""
    import football_stats_model as fsm
    by_id = {e["event_id"]: e for e in evs}
    mine = [by_id[l["ref"].split("|", 1)[0]] for l in legs if l["ref"].split("|", 1)[0] in by_id]
    pairs = _football_pairs(mine, g, 12)
    hist, _problems = fsm.load_histories(pairs, budget=45)
    fx_by_ev = {e["event_id"]: fx for e, fx in pairs}
    kept, dropped = [], []
    for l in legs:
        fx = fx_by_ev.get(l["ref"].split("|", 1)[0])
        h, a = (hist.get(fx["home_id"]), hist.get(fx["away_id"])) if fx else (None, None)
        pr = fsm.projection(h, a, sp["stat"], sp["scope"]) if h and a else None
        if not pr:
            kept.append(l)
            continue
        po = fsm.p_over(pr, sp["line"])
        p = po if sp["side"] == "over" else 1 - po
        if p < 0.50:
            dropped.append(f"{l['home']} v {l['away']}: model chance of {sp['side']} {sp['line']:g} is only {p:.0%} "
                           f"(projected {pr['mu']:.1f})")
            continue
        l["reason"] = fsm.note(pr, sp["side"], sp["line"], p, l["odds"])
        kept.append(l)
    return kept, dropped


def predict_football_stats(t, s, sp, evs, when, count, target, g):
    """Different stats-based picks on shots, shots on target, fouls, tackles and yellow cards
    from real SportyBet boards."""
    import football_stats_model as fsm
    relaxed = bool(re.search(r"\b(risky|risk|loose)\b", t))
    wanted_stats = sorted(sp["stats_set"] & set(fsm.API_KEY))
    names = ", ".join(fsm.LABEL[x] for x in wanted_stats)
    unsupported = sorted(sp["stats_set"] - set(fsm.API_KEY) - {"goals"})

    pairs = _football_pairs(evs[:40], g, 6)
    if not pairs:
        return (f"None of the first {min(len(evs), 40)} football matches for {when} are covered by my stats provider, "
                f"so I cannot judge {names}. I do not guess. Try naming a league, for example \"Premier League\".")
    hist, problems = fsm.load_histories(pairs, budget=45)
    usable = [(e, fx) for e, fx in pairs
              if fsm.usable_history(hist.get(fx["home_id"])) and fsm.usable_history(hist.get(fx["away_id"]))]
    if not usable:
        return (f"I found {len(pairs)} matches my stats provider covers, but the per-match statistics for {names} "
                f"are not available for them yet. " + fsm.explain(problems, len(hist), len(hist) + len(problems["timeout"]) + len(problems["errors"])))

    pool = ThreadPoolExecutor(max_workers=4)
    futs = {pool.submit(sportybet.event_markets, e["event_id"]): (e, fx) for e, fx in usable}
    wait(list(futs), timeout=30)
    pool.shutdown(wait=False, cancel_futures=True)

    by_stat = {k: [] for k in wanted_stats}
    diag, pool = {}, []
    for fu, (e, fx) in futs.items():
        if not fu.done() or fu.exception():
            continue
        cands = fsm.candidates_for_event(e, hist[fx["home_id"]], hist[fx["away_id"]],
                                         fu.result(), set(wanted_stats), relaxed, diag)
        if cands:
            pool.append(_thin(cands))
        best = fsm.best_per_stat(cands)
        for stat, c in best.items():
            by_stat[stat].append((e, c))
    for k in by_stat:
        by_stat[k].sort(key=lambda x: -x[1]["p"])

    if not any(by_stat.values()):
        return (f"{len(usable)} matches had enough statistics for {names}, but no selection passed: I need a model "
                f"chance of at least {fsm.MIN_P:.0%}, odds of at least {fsm.MIN_ODDS:.2f}, and a "
                f"{fsm.MIN_EDGE * 100:.0f}-point edge over SportyBet's implied chance.\n"
                + fsm.diag_text(diag, wanted_stats) + "\nAdd \"risky\" to loosen it a little.")

    if not count and not target:
        count = 5
    legs, used, hit = [], set(), None

    if target and not count:
        chosen, odds_, tol = pick_for_target(pool, target)
        legs = [c["leg"] for c in chosen]
        used = {l["ref"].split("|", 1)[0] for l in legs}
        hit = (odds_, tol)
    else:
        def done():
            return bool((count and len(legs) >= count) or (target and legs and g["prod"](legs) >= target))

        progress = True
        while progress and not done():
            progress = False
            for stat in wanted_stats:
                if done():
                    break
                while by_stat[stat]:
                    e, c = by_stat[stat].pop(0)
                    if e["event_id"] in used:
                        continue
                    legs.append(c["leg"])
                    used.add(e["event_id"])
                    progress = True
                    break

    s["ticket"][:] = legs
    s["slips"] = []
    s["fresh"] = True
    s.setdefault("sent", set()).update(used)

    total = g["prod"](legs)
    head = f"🎟 **Football stats picks ({names}): {len(legs)} leg{'s' if len(legs) != 1 else ''}, {total} odds**"
    try:
        item = g["book_legs"](legs, s)
        code_line = f"📋 Code: [[code:{item['code']}]] — {item['games']} games, {item['odds']} odds."
    except Exception as ex:
        code_line = f"Ticket built, but SportyBet booking failed: {type(ex).__name__}: {ex}\nTotal odds {total}"

    notes = [f"{len(usable)} matches had enough statistics. Full-match totals only; each pick has its model chance "
             f"and confidence in its note."]
    if combined_note(legs):
        notes.append(combined_note(legs))
    if s.get("_excluded_n"):
        notes.append(f"{s['_excluded_n']} matches were left out because I already put them in an earlier ticket "
                     f"in this chat. Say \"reset matches\" to use them again.")
    if hit:
        notes.insert(0, target_note(target, hit[0], hit[1]))
    missing = [x for x in wanted_stats if not any(l["market"] and fsm.classify_stat(l) == x for l in legs)]
    if missing and len(wanted_stats) > 1:
        notes.append("Nothing passed for some of what you asked:\n" + fsm.diag_text(
            {k: v for k, v in diag.items() if k in missing}, missing))
    if unsupported:
        notes.append("No statistics exist in my data for: " + ", ".join(unsupported) + " (left out).")
    if not hit and target and total < target * 0.9:
        notes.append(f"Only {len(legs)} selections passed the checks, so this ticket reaches {total} odds, "
                     f"not {target:g}. I do not lower the standard to hit a number.")
    if count and len(legs) < count:
        notes.append(f"You asked for {count} legs; only {len(legs)} passed.")

    return "\n\n".join([head, code_line, "\n".join(notes), "📊 **Picks**\n" + g["format_legs"](
        [{**x, "kickoff_short": g["kick_short"]({"kickoff_utc": x["kickoff"]})} for x in legs])])


def _bb_sample_report(name):
    """What does the stats API return for one basketball team's games? (explains '0 games')"""
    import sportapi
    from collections import Counter
    from datetime import timedelta
    name = (name or "").lower().strip()
    found = None
    for off in (0, 1):
        d = (datetime.now(timezone.utc) + timedelta(days=off)).date().isoformat()
        for gm_ in sportapi.get(f"/basketball/games/date/{d}", sportapi.H1).get("data", []):
            for side in ("home", "away"):
                if name and name in str((gm_.get(side) or {}).get("name", "")).lower():
                    found = (gm_[side]["id"], gm_[side]["name"])
                    break
            if found:
                break
        if found:
            break
    if not found:
        return {"error": f"no basketball game today or tomorrow with a team named '{name}'"}
    data = sportapi.get(f"/basketball/teams/{found[0]}/games?limit=30", sportapi.H6).get("data", [])
    trim = lambda x: {k: x.get(k) for k in ("status", "start")} | {"home": x.get("home"), "away": x.get("away")}
    return {"team": found[1], "games_returned": len(data),
            "statuses": dict(Counter(str(x.get("status")) for x in data)),
            "with_both_scores": sum(1 for x in data if (x.get("home") or {}).get("score") is not None
                                    and (x.get("away") or {}).get("score") is not None),
            "first_two": [trim(x) for x in data[:2]], "last_two": [trim(x) for x in data[-2:]]}


def _stats_keys_report():
    """What per-match statistics does the stats API really give for football? (decides which markets can be predicted)"""
    import sportapi
    from datetime import timedelta
    day = (datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat()
    rows = sportapi.get(f"/fixtures/date/{day}", sportapi.H1).get("data", [])
    out, tried = [], 0
    for f in rows:
        if f.get("status") not in sportapi.FIN or not f.get("id"):
            continue
        tried += 1
        st = sportapi.get(f"/fixtures/{f['id']}/stats", 86400)
        if st.get("available"):
            d = st.get("data") or {}
            out.append({"match": f"{f.get('home_team')} v {f.get('away_team')}", "league": f.get("league_name"),
                        "keys": sorted((d.get("home") or {}).keys())})
        if len(out) >= 3 or tried >= 10:
            break
    keys = sorted({k for o in out for k in o["keys"]})
    return {"day": day, "matches_with_stats": len(out), "all_keys": keys,
            "has_goal_kicks": any("goal" in k and "kick" in k for k in keys),
            "has_corners": any("corner" in k for k in keys)}


def try_handle(msg, s, g):
    text = (msg or "").strip()
    t = text.lower()
    if not t or g["detect_code"](text):
        return None
    if re.search(r"\b(convert|remove|delete|drop|receipt|reset|forget|clear|start over)\b", t):
        return None
    if re.search(r"\bbook\b", t) and re.search(r"\b(this|it|that|ticket|slip|now)\b", t) and not re.search(r"\d", t):
        return None
    named = sum(bool(re.search(pat, t)) for pat in (FOOTBALL_RE, BASKET_RE, HOCKEY_RE))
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

    # every ticket, old flow and new: legs arranged by kickoff time, in the reply, the booking and the ticket image
    orig_book = g["book_legs"]

    def book_sorted(legs, s):
        key = lambda x: (x.get("kickoff") or "", x.get("home") or "")
        legs.sort(key=key)
        if s.get("ticket") is not legs:
            s["ticket"].sort(key=key)
        return orig_book(legs, s)

    g["book_legs"] = book_sorted

    app = g.get("app")
    if app is not None:
        import os

        def stats_keys(key: str = ""):
            if not key or key != os.getenv("ADMIN_KEY", ""):
                return {"error": "wrong key"}
            try:
                return _stats_keys_report()
            except Exception as e:
                return {"error": f"{type(e).__name__}: {e}"}

        def bb_sample(key: str = "", name: str = ""):
            if not key or key != os.getenv("ADMIN_KEY", ""):
                return {"error": "wrong key"}
            try:
                return _bb_sample_report(name)
            except Exception as e:
                return {"error": f"{type(e).__name__}: {e}"}

        for path, fn in (("/api/stats-keys", stats_keys), ("/api/bb-sample", bb_sample)):
            app.add_api_route(path, fn, methods=["GET"])
            app.router.routes.insert(0, app.router.routes.pop())
    # BetOracle add-ons, hooked here so app.py needs no extra lines. If one of them cannot load,
    # it is skipped and logged, and everything else keeps working.
    for _name in ("codes_patch", "match_list", "multi_day", "premium"):
        try:
            __import__(_name).install(g)
        except Exception:
            traceback.print_exc()
            print(f"{_name} NOT installed", flush=True)
    print("generic_market installed", flush=True)
