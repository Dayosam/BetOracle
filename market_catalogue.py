"""Turns a SportyBet market (as it appears on a live event page) into structured fields.

Why it reads the live description instead of a typed-in list:
SportyBet has about 380 markets across football, basketball and ice hockey, and new ones appear.
Nothing here invents an ID. It only describes what SportyBet sent, using the words in its own name.
Team names inside titles ("Arsenal Over/Under") are matched against the event's real home/away
names, so the home/away side is verified, never guessed from an ID.

classify(sport, desc, home, away, outcome_ids) -> dict with:
  period        full | 1h | 2h | quarter | period | interval | other
  includes_ot   True | False | None   (None = name says nothing, e.g. football full time)
  scope         match | home | away | player | team
  stat          goals | points | corners | bookings | cards | shots | shots_on_target | fouls |
                offsides | throw_ins | goal_kicks | tackles | posts | assists | saves | passes | ...
  kind          total | handicap | asian_handicap | 1x2 | double_chance | draw_no_bet | odd_even |
                exact | range | correct_score | btts | clean_sheet | yes_no | combo | first_event |
                winner | margin | player_prop | other
  player_market True | False
  combined      True when the market joins two results ("1X2 & GG/NG")
"""
import re


def _n(s):
    return re.sub(r"[^a-z0-9 ]", " ", str(s or "").lower()).strip()


def _has(text, *words):
    return any(w in text for w in words)


STATS = [
    ("shots on target", "shots_on_target"), ("shots on goal", "shots_on_target"), ("shots", "shots"),
    ("corner", "corners"), ("booking points", "booking_points"), ("booking", "bookings"),
    ("card", "cards"), ("sending off", "red_cards"), ("sent off", "red_cards"),
    ("foul", "fouls"), ("offside", "offsides"), ("throw-in", "throw_ins"), ("throw in", "throw_ins"),
    ("goal kick", "goal_kicks"), ("tackle", "tackles"), ("posts and crossbars", "posts"),
    ("assist", "assists"), ("saves", "saves"), ("passes", "passes"), ("substitution", "substitutions"),
    ("penalty", "penalties"), ("rebound", "rebounds"), ("block", "blocks"), ("steal", "steals"),
    ("3-point", "three_pointers"), ("field goal", "field_goals"),
]


def classify(sport, desc, home="", away="", outcome_ids=()):
    raw = str(desc or "")
    t = _n(raw)
    sport = (sport or "").lower()
    out = {"raw_name": raw, "sport": sport, "period": "full", "includes_ot": None, "scope": "match",
           "stat": None, "kind": "other", "player_market": False, "combined": False}

    # ---- player markets: outcome ids look like pre:playerprops:... or sr:player:...
    ids = [str(i) for i in outcome_ids or []]
    if any(i.startswith(("pre:playerprops", "sr:player")) for i in ids) or t.startswith(("player ", "to score", "first player", "most ")):
        out.update(player_market=True, scope="player", kind="player_prop")

    # ---- period
    if re.search(r"\b(1st|first) half\b|\b1h\b", t):
        out["period"] = "1h"
    elif re.search(r"\b(2nd|second) half\b|\b2h\b", t):
        out["period"] = "2h"
    elif re.search(r"\b(1st|2nd|3rd|4th|xth) quarter\b|\bquarter\b|quarters", t):
        out["period"] = "quarter"
    elif re.search(r"\b(1st|2nd|3rd) period\b|\bperiod\b", t):
        out["period"] = "period"
    elif re.search(r"\b(5|10|15) min|early goals|when will|\b1 minute\b", t):
        out["period"] = "interval"

    # ---- overtime
    if _has(t, "incl overtime", "incl  overtime", "including overtime"):
        out["includes_ot"] = True
    elif sport in ("basketball", "ice hockey") and out["kind"] != "player_prop":
        out["includes_ot"] = False      # SportyBet words every overtime-inclusive market explicitly

    # ---- which side, verified against the event's real team names
    h, a = _n(home), _n(away)
    if not out["player_market"]:
        if h and re.search(r"(^|\b)" + re.escape(h) + r"\b", t) and not (a and a in t and t.find(a) < t.find(h)):
            out["scope"] = "home"
        elif a and re.search(r"(^|\b)" + re.escape(a) + r"\b", t):
            out["scope"] = "away"
        elif re.search(r"\bhome team\b|\bhome\b(?! or)", t) and not _has(t, "home or", "or home"):
            out["scope"] = "home"
        elif re.search(r"\baway team\b|\baway\b(?! or)", t) and not _has(t, "away or", "or away"):
            out["scope"] = "away"
        elif re.search(r"\bteam\b", t) and _has(t, "assists", "shots on target"):
            out["scope"] = "team"

    # ---- stat
    out["stat"] = "points" if sport == "basketball" else "goals"
    for word, name in STATS:
        if word in t:
            out["stat"] = name
            break

    # ---- combined results ("1X2 & GG/NG", "Winner & Over/Under")
    if "&" in raw or re.search(r"\b(1x2|double chance|winner|halftime fulltime|half time full time) and\b", t):
        out["combined"] = True
        out["kind"] = "combo"

    # ---- kind (first match wins; combos and player props keep their kind)
    if out["kind"] == "other":
        rules = [
            ("asian_handicap", r"asian handicap"),
            ("handicap", r"handicap"),
            ("draw_no_bet", r"draw no bet|home no bet|away no bet"),
            ("double_chance", r"double chance"),
            ("btts", r"\bgg\b|both teams to score|\bng\b"),
            ("clean_sheet", r"clean sheet"),
            ("odd_even", r"odd even|odd/even"),
            ("correct_score", r"correct score"),
            ("margin", r"winning margin|point range|goal range|multigoals|multiscores|goal bounds|excluded"),
            ("range", r"\brange\b"),
            ("exact", r"exact"),
            ("first_event", r"\b1st goal\b|first goal|last goal|1st corner|last corner|1st booking|next goal|when will"),
            ("1x2", r"\b1x2\b|1x2 "),
            ("winner", r"\bwinner\b|to qualify|to win|highest scoring|win either half|win both halves|win all quarters"),
            ("total", r"over under|total|over exact under"),
            ("yes_no", r"\bwill there\b|overtime|penalty shootout|sending off|to score|to lead"),
        ]
        for kind, pat in rules:
            if re.search(pat, t):
                out["kind"] = kind
                break
    return out


def line_param(specifier):
    """'total=2.5' -> ('total', 2.5); 'hcp=-1.5' -> ('hcp', -1.5); 'total=31.5|quarternr=1' -> total plus quarter.
    Returns a dict of every key=value in the specifier. Specifiers can contain '|', which is why booking
    references must be split carefully (see split_ref)."""
    d = {}
    for part in str(specifier or "").split("|"):
        if "=" in part:
            k, v = part.split("=", 1)
            try:
                d[k] = float(v) if re.fullmatch(r"-?\d+(\.\d+)?", v) else v
            except ValueError:
                d[k] = v
    return d


def split_ref(ref):
    """Safe version of ref.split('|'): 'eventId|marketId|specifier|outcomeId' where the specifier may itself
    contain '|' (e.g. 'total=31.5|quarternr=1'). Outcome ids never contain '|'."""
    event_id, market_id, rest = ref.split("|", 2)
    specifier, outcome_id = rest.rsplit("|", 1)
    return event_id, market_id, specifier, outcome_id
