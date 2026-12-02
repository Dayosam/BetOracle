"""Answers questions like "are there matches today?" with the real number of matches on SportyBet
and the exact matches, grouped by league, with kickoff times (Nigeria time).

It never builds a ticket for these questions. Anything that asks for picks, odds, a ticket or a code
(for example "5 GG matches today") is left alone and goes to the normal flow.

Hooked in from generic_market.install(), so app.py needs no extra lines.
"""
import os
import re
import time
import traceback
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, wait

import sportybet

LIST_MAX = int(os.getenv("MATCH_LIST_MAX", "150"))  # most matches listed in one reply (say "all" to lift it)

# a message that asks for picks, odds, a ticket or a code is NOT an availability question
TICKET = re.compile(
    r"\d|\b(gg|btts|over|under|2-?up|1-?up|odds?|tickets?|slips?|picks?|tips?|predict\w*|banker|safe|"
    r"double|chance|win|winners?|code|convert|book|risky|best|give|build|make|need|want|receipt|remove|reset|clear)\b"
)

SUBJECT = re.compile(r"\b(match(es)?|games?|fixtures?|football|soccer|basketball|hockey)\b")

ASK = (
    r"\b(are|is)\s+(there|any)\b",
    r"\bhow\s+many\b",
    r"\b(do|does)\s+(you|sportybet)\s+have\b",
    r"^\W*any\b",
    r"\b(what|which)\b.*\b(matches|games|fixtures)\b",
    r"\b(list|show|see|display)\b.*\b(matches|games|fixtures)\b",
    r"^\W*(football\s+|basketball\s+|hockey\s+|soccer\s+)?(matches|games|fixtures)"
    r"(\s+(today|tomorrow|tonight|this\s+weekend|on\s+sportybet))?\W*$",
)

TOP = ("champions league", "europa league", "conference league", "premier league", "la liga", "serie a",
       "bundesliga", "ligue 1", "eredivisie", "championship", "nba", "euroleague", "nhl")


def _sport(t):
    if re.search(r"\b(basket[\s-]?ball|bball|nba|euroleague)\b", t):
        return "basketball"
    if re.search(r"\b(ice[\s-]*hockey|hockey|nhl|khl)\b", t):
        return "ice hockey"
    return "football"


def _clock(ms, multi, WAT):
    dt = datetime.fromtimestamp(ms / 1000, WAT)
    t = dt.strftime("%I:%M %p").lstrip("0").lower()
    return (dt.strftime("%a ") + t) if multi else t


def _head(e, g):
    country = e.get("country") or ""
    tour = e.get("tournament") or e.get("league") or ""
    if country:
        return f"{g['flag_for'](country)} {country}" + (f" · {tour}" if tour else "")
    return "\U0001F30D " + (tour or "Other")


def answer(t, g):
    sport = _sport(t)
    d_from, d_to, when = g["parse_dates"](t)
    WAT = g["WAT"]

    ex = ThreadPoolExecutor(max_workers=1)
    fu = ex.submit(sportybet._events, sport)
    done, _ = wait([fu], timeout=g["EVENTS_BUDGET"])
    ex.shutdown(wait=False)
    if not done:
        return ("SportyBet's match list is still loading (the first load after a restart can take up to a minute). "
                "Ask again in a minute.")
    try:
        all_ev = fu.result()
    except Exception as e:
        return f"SportyBet did not answer: {str(e) or type(e).__name__}"

    start = datetime.combine(d_from, datetime.min.time(), tzinfo=WAT).timestamp() * 1000
    end = datetime.combine(d_to, datetime.min.time(), tzinfo=WAT).timestamp() * 1000 + 86400000
    now_ms = time.time() * 1000
    evs = [e for e in all_ev if max(start, now_ms) <= e["ms"] < end]

    pseudo = [{"league_name": e["league"], "_ev": e} for e in evs]
    pseudo, label = g["pick_leagues"](t, pseudo)
    evs = sorted((p["_ev"] for p in pseudo), key=lambda e: e["ms"])

    where = "" if label == "all leagues" else f" in {label}"
    n = len(evs)

    if n == 0:
        return (f"No {sport} matches{where} left on SportyBet for {when}. "
                f"Matches that already kicked off are not counted. Try asking about tomorrow.")

    multi = d_from != d_to
    groups = {}
    for e in evs:
        groups.setdefault(_head(e, g), []).append(e)

    def rank(item):
        head, rows = item
        top = any(k in (rows[0].get("league") or "").lower() for k in TOP)
        return (0 if top else 1, rows[0]["ms"])

    ordered = sorted(groups.items(), key=rank)

    cap = 100000 if re.search(r"\ball\b", t) else LIST_MAX
    blocks, shown, used_groups = [], 0, 0
    for head, rows in ordered:
        if used_groups and shown >= cap:
            break
        lines = [f"**{head} ({len(rows)})**"]
        lines += [f"{_clock(e['ms'], multi, WAT)} {e['home']} vs {e['away']}" for e in rows]
        blocks.append("\n".join(lines))
        shown += len(rows)
        used_groups += 1

    verb = "are" if n != 1 else "is"
    plural = "es" if n != 1 else ""
    summary = (f"Yes, there {verb} **{n}** {sport} match{plural}{where} on SportyBet for {when}, "
               f"across {len(groups)} league{'s' if len(groups) != 1 else ''}. "
               f"Matches that already kicked off are not counted.")

    out = [summary] + blocks

    if shown < n:
        rest_groups = len(groups) - used_groups
        out.append(f"…and {n - shown} more match{'es' if n - shown != 1 else ''} in {rest_groups} other "
                   f"league{'s' if rest_groups != 1 else ''}. Name a league to see them, for example "
                   f"\"matches today in Serie A\", or say \"all matches today\" for the full list.")

    out.append(f"Want a ticket from these? Try \"5 GG matches {when}\" or \"your best 10 odds {when}\".")
    return "\n\n".join(out)


def try_handle(msg, s, g):
    text = (msg or "").strip()
    t = text.lower()
    if not t or len(t) > 120:
        return None
    if g["detect_code"](text) or TICKET.search(t):
        return None
    if not SUBJECT.search(t):
        return None
    if not any(re.search(p, t) for p in ASK):
        return None
    return answer(t, g)


def install(g):
    orig = g["handle"]

    def handle(msg, s):
        try:
            r = try_handle(msg, s, g)
        except Exception:
            traceback.print_exc()
            r = None
        return r if r is not None else orig(msg, s)

    g["handle"] = handle
