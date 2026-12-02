"""Multi-day tickets and "safe" picks.

What it adds (it is hooked in from generic_market.install(), so app.py needs no edits):

  1. Date ranges. A ticket can cover up to MAX_TICKET_DAYS days (default 3):
        "today to Friday", "tomorrow till Sunday", "next 3 days", "friday", "this weekend"
     Asking for more than that ("4 days", "a week", "today to Monday" when that is 5 days)
     does NOT build a ticket. It replies that the limit is 3 days and shows what to ask instead.

  2. Safe picks. If the message says "safe", "safest", "banker" or "sure":
     - the relaxed stats check is never used, not even to get closer to the odds you asked for
     - so a "safe 200 odds" ticket may come in lower than 200, and the reply says so

  3. The day words are not mistaken for a leg count ("3 days safe picks" is not "3 legs").

Free accounts: premium.py collapses any range to ONE day for them, so multi-day is a premium feature.

Install order matters (generic_market.py): "codes_patch", "match_list", "multi_day", "premium".
"""
import os
import re
import contextvars
from datetime import timedelta

MAX_DAYS = int(os.getenv("MAX_TICKET_DAYS", "3"))

_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
_WD = {}
for _i, _n in enumerate(_NAMES):
    _WD[_n.lower()] = _i
    _WD[_n.lower()[:3]] = _i
_WD.update({"tues": 1, "thur": 3, "thurs": 3})

_DAYWORDS = ("monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
             "tues|thurs|thur|mon|tue|wed|thu|fri|sat|sun")
ANCHOR = rf"(today|tonight|tomorrow|{_DAYWORDS})"

RANGE_RE = re.compile(rf"\b{ANCHOR}\b\s*(?:to|till|until|through|thru|and|-|\u2013)\s*\b{ANCHOR}\b")
SINGLE_RE = re.compile(rf"\b{ANCHOR}\b")
DAYS_RE = re.compile(r"\b(?:(\d{1,2})|(one|two|three|four|five|six|seven))[\s-]*days?\b")
WEEK_RE = re.compile(r"\b(?:(\d{1,2})|(one|two|three|four|a))?\s*weeks?\b")
NUMW = {"a": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7}

SAFE_RE = re.compile(r"\b(safe|safest|safely|banker|bankers|sure)\b")
LOOSE_RE = re.compile(r"\b(risky|risk|loose|any|don'?t mind|dont mind)\b")

_safe = contextvars.ContextVar("bo_safe_mode", default=False)

SAFE_NOTE = ("🛡 Safe picks: every leg passed the strict stats check. Nothing was relaxed, "
             "so the ticket can come in under the odds you asked for.")


def _anchor_date(word, base, today):
    if word in ("today", "tonight"):
        return today
    if word == "tomorrow":
        return today + timedelta(days=1)
    return base + timedelta(days=(_WD[word] - base.weekday()) % 7)


def _lab(d, today):
    if d == today:
        return "today"
    if d == today + timedelta(days=1):
        return "tomorrow"
    return _NAMES[d.weekday()]


def span(t, today):
    """Returns (date_from, date_to, label, days_asked). date_to is already cut to MAX_DAYS;
    days_asked is what the user really asked for."""
    t = (t or "").lower().replace("sheffield wednesday", " ")

    m = RANGE_RE.search(t)
    if m:
        a = _anchor_date(m.group(1), today, today)
        b = _anchor_date(m.group(2), a, today)
        if b < a:
            b = a
        asked = (b - a).days + 1
        end = min(b, a + timedelta(days=MAX_DAYS - 1))
        label = _lab(a, today) if a == end else f"{_lab(a, today)} to {_lab(end, today)}"
        return a, end, label, asked

    m = DAYS_RE.search(t)
    if m:
        n = max(int(m.group(1)) if m.group(1) else NUMW[m.group(2)], 1)
        k = min(n, MAX_DAYS)
        return today, today + timedelta(days=k - 1), ("today" if k == 1 else f"the next {k} days"), n

    m = WEEK_RE.search(t)
    if m:
        n = int(m.group(1)) if m.group(1) else NUMW.get(m.group(2) or "", 1)
        asked = 7 * max(n, 1)
        return today, today + timedelta(days=MAX_DAYS - 1), f"the next {MAX_DAYS} days", asked

    if "weekend" in t:
        wd = today.weekday()
        if wd == 6:
            return today, today, "this weekend", 1
        sat = today + timedelta(days=(5 - wd) % 7)
        return sat, sat + timedelta(days=1), "this weekend", 2

    m = SINGLE_RE.search(t)
    if m:
        d = _anchor_date(m.group(1), today, today)
        return d, d, _lab(d, today), 1

    return today, today, "today", 1


def too_long_message(asked, t, today):
    _, _, label, _ = span(t, today)
    example = f"the next {MAX_DAYS} days" if label.startswith("the next") else label
    return (f"A ticket can cover up to {MAX_DAYS} days at a time, and you asked for {asked}. "
            f"Ask for {MAX_DAYS} days or fewer and I'll build it, for example: "
            f"\"safe picks 200 odds {example}\". For more days, send one request for each block of {MAX_DAYS} days.")


def install(g):
    today = g["today"]

    # ---- dates
    g["parse_dates"] = lambda t: span(t, today())[:3]
    g["days_asked"] = lambda t: span(t, today())[3]

    # ---- "3 days" / "a week" must not be read as a number of legs
    orig_numbers = g["parse_numbers"]

    def parse_numbers(t):
        t = DAYS_RE.sub(" ", t or "")
        t = WEEK_RE.sub(" ", t)
        return orig_numbers(t)

    g["parse_numbers"] = parse_numbers

    # ---- safe picks: the relaxed check never runs
    orig_eval = g["evaluate"]
    orig_eval_all = g["evaluate_all"]

    def evaluate(f, h, a, market, ev=None, loose=False):
        if loose and _safe.get():
            return None
        return orig_eval(f, h, a, market, ev, loose)

    def evaluate_all(f, h, a, market, ev=None, loose=False):
        if loose and _safe.get():
            return []
        return orig_eval_all(f, h, a, market, ev, loose)

    g["evaluate"] = evaluate
    g["evaluate_all"] = evaluate_all

    # ---- the ticket builder: day limit first, then safe mode
    orig_build = g["build_ticket"]

    def build_ticket(t, s):
        asked = g["days_asked"](t)
        if asked > MAX_DAYS:
            return too_long_message(asked, t, today())
        safe = bool(SAFE_RE.search(t or ""))
        tok = _safe.set(safe)
        try:
            # a word like "any" ("any odds") would switch on the relaxed check from the start
            reply = orig_build(LOOSE_RE.sub(" ", t) if safe else t, s)
        finally:
            _safe.reset(tok)
        if safe and isinstance(reply, str) and "📊 **Picks**" in reply:
            reply = reply.replace("📊 **Picks**", SAFE_NOTE + "\n\n📊 **Picks**", 1)
        return reply

    g["build_ticket"] = build_ticket
    print("multi_day installed", flush=True)
