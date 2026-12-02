"""
BetOracle: no AI, no Groq.

How a request works (built to use as few API calls as possible):
1. SportyBet's own match list (one cached download, with GG / Over odds included) is
   filtered by day and league and ranked by those odds. This costs ZERO SportAPI calls.
2. Only the best matches get their form checked on SportAPI (2 calls per match,
   remembered in memory, including failed lookups). If SportAPI's daily limit is reached,
   sportapi.py switches to goal-api.com automatically.
3. Matches that pass the form check (and the Over 1.5 check) are booked on SportyBet
   and you get the code right away.

Markets: GG, Over 1.5, Over 2.5, 2UP (replaces straight win), 1UP (+ Over 2.5 form),
double chance, or "best picks" which mixes them (GG kept to a small share).
"""

import os
import re
import math
import time
import traceback
import threading
import unicodedata

from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from functools import lru_cache
from concurrent.futures import ThreadPoolExecutor, wait

from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import sportybet
import sportapi
import bookmakers
import convert_router as router

import cache
from cache import count_call


# =========================================================
# CONFIGURATION
# =========================================================

load_dotenv()

MAX_ANALYSE = int(os.getenv("MAX_ANALYSE", "48"))        # most matches whose form is checked per request
BATCH = int(os.getenv("BATCH", "12"))                    # matches checked per round (it stops once it has enough)
TOTAL_BUDGET = float(os.getenv("TOTAL_BUDGET", "80"))    # seconds for the whole request
FORM_BUDGET = float(os.getenv("FORM_BUDGET", "30"))      # seconds allowed for loading team stats
EVENTS_BUDGET = float(os.getenv("EVENTS_BUDGET", "50"))  # seconds allowed for SportyBet's match list
MARKET_BUDGET = float(os.getenv("MARKET_BUDGET", "20"))  # seconds allowed for extra SportyBet lookups
GG_MAX_SHARE = float(os.getenv("GG_MAX_SHARE", "0.25"))  # GG may be at most this share of a mixed ticket (min 1)
MIN_ODDS = float(os.getenv("MIN_ODDS", "1.20"))          # no pick with odds below this is ever used
UP_MIN_ODDS = float(os.getenv("UP_MIN_ODDS", str(MIN_ODDS)))  # 1UP / 2UP odds below this are not used
FORM_N = 10                                              # last N finished matches per team
MIN_FORM = 6                                             # need at least this many matches of data

WAT = timezone(timedelta(hours=1))                       # Nigeria time

SESSIONS = {}


# =========================================================
# SMALL HELPERS
# =========================================================

def prod(legs):
    return round(math.prod(x["odds"] for x in legs), 2) if legs else 0


def norm(x):
    return re.sub(r"[^a-z0-9]", "", str(x).lower())


def slugify(name):
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


@lru_cache(maxsize=20000)
def team_norm(name):
    n = unicodedata.normalize("NFKD", str(name)).encode("ascii", "ignore").decode().lower()
    n = re.sub(r"[^a-z0-9 ]", " ", n)
    n = re.sub(r"\b(fc|cf|sc|afc|ac|as|fk|sk|club|de|the)\b", " ", n)
    return re.sub(r"\s+", " ", n).strip()


def sim(a, b):
    return SequenceMatcher(None, team_norm(a), team_norm(b)).ratio()


def today():
    return datetime.now(WAT).date()


def iso_from_ms(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat()


def ts_of(raw):
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def kick_short(f):
    raw = f.get("kickoff_utc") or ""
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(WAT).strftime("%I:%M %p").lstrip("0").lower()
    except Exception:
        return ""


def kick_time(f):
    raw = f.get("kickoff_utc") or ""
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(WAT).strftime("%a %d %b, %I:%M %p")
    except Exception:
        return raw


# =========================================================
# COUNTRY FLAGS
# =========================================================

COUNTRY_ISO = {
    "albania": "AL", "algeria": "DZ", "andorra": "AD", "angola": "AO", "argentina": "AR", "armenia": "AM",
    "australia": "AU", "austria": "AT", "azerbaijan": "AZ", "bahrain": "BH", "bangladesh": "BD", "belarus": "BY",
    "belgium": "BE", "bolivia": "BO", "bosnia and herzegovina": "BA", "bosnia & herzegovina": "BA", "brazil": "BR",
    "bulgaria": "BG", "cameroon": "CM", "canada": "CA", "chile": "CL", "china": "CN", "colombia": "CO",
    "costa rica": "CR", "croatia": "HR", "cyprus": "CY", "czech republic": "CZ", "czechia": "CZ", "denmark": "DK",
    "ecuador": "EC", "egypt": "EG", "el salvador": "SV", "estonia": "EE", "ethiopia": "ET", "faroe islands": "FO",
    "finland": "FI", "france": "FR", "georgia": "GE", "germany": "DE", "ghana": "GH", "greece": "GR",
    "guatemala": "GT", "honduras": "HN", "hong kong": "HK", "hungary": "HU", "iceland": "IS", "india": "IN",
    "indonesia": "ID", "iran": "IR", "iraq": "IQ", "ireland": "IE", "republic of ireland": "IE", "israel": "IL",
    "italy": "IT", "ivory coast": "CI", "jamaica": "JM", "japan": "JP", "jordan": "JO", "kazakhstan": "KZ",
    "kenya": "KE", "kosovo": "XK", "kuwait": "KW", "latvia": "LV", "lebanon": "LB", "lithuania": "LT",
    "luxembourg": "LU", "malaysia": "MY", "malta": "MT", "mexico": "MX", "moldova": "MD", "montenegro": "ME",
    "morocco": "MA", "netherlands": "NL", "new zealand": "NZ", "nigeria": "NG", "north macedonia": "MK",
    "northern ireland": "GB", "norway": "NO", "oman": "OM", "panama": "PA", "paraguay": "PY", "peru": "PE",
    "philippines": "PH", "poland": "PL", "portugal": "PT", "qatar": "QA", "romania": "RO", "russia": "RU",
    "saudi arabia": "SA", "senegal": "SN", "serbia": "RS", "singapore": "SG", "slovakia": "SK", "slovenia": "SI",
    "south africa": "ZA", "south korea": "KR", "spain": "ES", "sweden": "SE", "switzerland": "CH", "syria": "SY",
    "tanzania": "TZ", "thailand": "TH", "tunisia": "TN", "turkey": "TR", "turkiye": "TR", "uganda": "UG",
    "ukraine": "UA", "united arab emirates": "AE", "uruguay": "UY", "usa": "US", "united states": "US",
    "uzbekistan": "UZ", "venezuela": "VE", "vietnam": "VN", "zambia": "ZM", "zimbabwe": "ZW", "europe": "EU",
}


def _tag_flag(name):
    """England / Scotland / Wales flags (emoji tag sequences)."""
    return "\U0001F3F4" + "".join(chr(0xE0000 + ord(c)) for c in name) + "\U000E007F"


COUNTRY_SPECIAL = {
    "england": _tag_flag("gbeng"),
    "scotland": _tag_flag("gbsct"),
    "wales": _tag_flag("gbwls"),
}


def flag_for(country):
    n = unicodedata.normalize("NFKD", str(country or "")).encode("ascii", "ignore").decode().lower().strip()
    words = n.split()

    # "England Amateur" -> England, "Italy Women" -> Italy ...
    for i in range(len(words), 0, -1):
        part = " ".join(words[:i])

        if part in COUNTRY_SPECIAL:
            return COUNTRY_SPECIAL[part]

        iso = COUNTRY_ISO.get(part)

        if iso:
            return "".join(chr(0x1F1E6 + ord(c) - 65) for c in iso)

    return "\U0001F30D"  # globe for international / unknown


def place_line(x, when_txt=""):
    """'🇮🇹 Italy · Serie A · 8:45 pm'"""
    country = x.get("country") or ""
    tournament = x.get("tournament") or ""

    if country:
        parts = [f"{flag_for(country)} {country}", tournament, when_txt]
    else:
        parts = ["\U0001F30D " + (x.get("league") or "").strip(), when_txt]

    return " · ".join(p for p in parts if p and p.strip())


# =========================================================
# SPORTAPI WITH A MEMORY (saves your daily request limit)
# =========================================================
# - Fixtures list: never kept here (sportapi.py caches it for 5 minutes only),
#   so a thin or partial list can never get stuck.
# - Team stats / form: remembered for hours (0 API calls on repeat requests).
# - Failed lookups: remembered 2 minutes (a 404 for a wrong team slug: 1 day).

_MEM = {}
_MISS = object()


def sa_get(path, ttl):
    if path.startswith("/fixtures/"):
        return sportapi.get(path, ttl)

    ttl = max(ttl, sportapi.STATS_TTL)

    hit = _MEM.get(path)

    if hit and time.time() - hit[0] < hit[1]:
        if hit[2] is _MISS:
            raise LookupError("remembered: not found")
        return hit[2]

    try:
        data = sportapi.get(path, ttl)
    except Exception as e:
        msg = str(e)
        if "limit" in msg.lower():
            raise
        _MEM[path] = (time.time(), 86400 if "404" in msg else 120, _MISS)
        raise

    if len(_MEM) > 4000:
        _MEM.clear()

    _MEM[path] = (time.time(), ttl, data)
    return data


# =========================================================
# READING THE USER'S MESSAGE
# =========================================================

def parse_dates(t):
    d = today()

    if "tomorrow" in t:
        d = d + timedelta(days=1)
        return d, d, "tomorrow"

    if "weekend" in t:
        wd = d.weekday()
        if wd == 6:
            return d, d, "this weekend"
        sat = d + timedelta(days=(5 - wd) % 7)
        return sat, sat + timedelta(days=1), "this weekend"

    return d, d, "today"


def parse_market(t):
    # 1UP / 2UP first, so "1up over 2.5" is not read as a plain Over 2.5 request
    if re.search(r"\b1-?up\b|\bone-?up\b", t):
        return "up1"
    if re.search(r"\b2-?up\b|\btwo-?up\b", t):
        return "win"  # 2UP replaces the straight win
    if re.search(r"\b(gg|btts|bts|both teams|both team)\b", t):
        return "gg"
    if re.search(r"\bover\s*2\.?5\b|\bo2\.?5\b", t):
        return "over25"
    if re.search(r"\bover\s*1\.?5\b|\bo1\.?5\b", t):
        return "over15"
    if re.search(r"\bunder\s*3\.?5\b|\bu3\.?5\b", t):
        return "under35"
    if re.search(r"\b(team to score|teams to score|home to score|away to score)\b", t):
        return "ts"
    if re.search(r"\beither half\b", t):
        return "eh"
    if re.search(r"\bhome or draw\b|\b1x\b", t):
        return "dc1x"
    if re.search(r"\bdraw or away\b|\bx2\b", t):
        return "dcx2"
    if re.search(r"\bhome or away\b|\bno draw\b", t):
        return "dc12"
    if re.search(r"\b(double chance|dc)\b", t):
        return "dc"
    if re.search(r"\b(straight wins?|win only|wins only|home win|away win|match winner|1x2|to win|winners?)\b", t):
        return "win"
    return None


def parse_numbers(t):
    """Returns (count, target_odds). Either can be None."""

    target = None
    count = None

    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:total\s*)?odds?\b", t)
    if m:
        target = float(m.group(1))

    m = re.search(
        r"\b(\d{1,2})\s+(?:(?!odds?\b)[a-z0-9.+/]+\s+){0,3}?"
        r"(?:matches|match|games|game|picks|pick|legs|leg|teams|selections|fixtures)\b",
        t
    )
    if m:
        count = int(m.group(1))

    return count, target


# Only other continents' "Champions League" style cups are dropped for European requests.
# Nothing else is excluded: women's, youth and every other league stay in.
EXCLUDE = ("caf", "afc", "concacaf", "conmebol")

LEAGUE_GROUPS = [
    (("europa league",), ("europa league",), "Europa League"),
    (("conference league",), ("conference league", "europa conference"), "Conference League"),
    (("champions league",), ("champions league",), "Champions League"),
    (("european", "europe", "uefa", "euro comp"),
     ("champions league", "europa league", "conference league", "europa conference"),
     "European competitions"),
]

TOP_LEAGUES = {
    "premier league": ("premier league", "english premier league", "england premier league"),
    "la liga": ("la liga", "laliga", "spain la liga", "spain laliga"),
    "serie a": ("serie a", "italy serie a"),
    "bundesliga": ("bundesliga", "germany bundesliga"),
    "ligue 1": ("ligue 1", "france ligue 1"),
    "eredivisie": ("eredivisie", "netherlands eredivisie"),
    "championship": ("championship", "efl championship", "england championship"),
}


def mentions_league(t):
    for triggers, _, _ in LEAGUE_GROUPS:
        if any(k in t for k in triggers):
            return True
    return any(k in t for k in TOP_LEAGUES)


def pick_leagues(t, items):
    """Filter dicts that have a 'league_name' by the league the user mentioned.
    Returns (items, label)."""

    for triggers, words, label in LEAGUE_GROUPS:
        if any(k in t for k in triggers):
            out = []
            for f in items:
                n = f.get("league_name", "").lower()
                if any(w in n for w in words) and not any(x in n for x in EXCLUDE):
                    out.append(f)
            return out, label

    for key, variants in TOP_LEAGUES.items():
        if key in t:
            return [f for f in items if f.get("league_name", "").lower() in variants], key.title()

    names = {f.get("league_name", "") for f in items}
    hit = [n for n in names if len(n) >= 5 and n.lower() in t]
    if hit:
        return [f for f in items if f.get("league_name") in hit], ", ".join(hit)

    return items, "all leagues"


# ---- bookmakers and booking codes ----

def bookmaker_aliases():
    out = []
    for key, v in bookmakers.BOOKMAKERS.items():
        label = v.get("label", key) if isinstance(v, dict) else key
        al = {norm(key), norm(label), norm(label.split()[0])}
        if "sporty" in norm(key) or "sporty" in norm(label):
            al.add("sporty")
        out.append((key, {a for a in al if len(a) >= 4}))
    return out


def detect_bookmaker(t):
    """Find which bookmaker the user means. Text after ' to ' wins."""

    parts = re.split(r"\bto\b|\bon\b|\binto\b", t)
    zones = [parts[-1], t] if len(parts) > 1 else [t]

    for zone in zones:
        n = norm(zone)
        best = None
        for key, al in bookmaker_aliases():
            for a in al:
                if a in n and (best is None or len(a) > best[1]):
                    best = (key, len(a))
        if best:
            return best[0]
    return None


def detect_code(text):
    all_aliases = set()
    for _, al in bookmaker_aliases():
        all_aliases |= al

    for tok in re.findall(r"\b[A-Za-z0-9]{5,12}\b", text):
        if norm(tok) in all_aliases:
            continue
        if tok.lower() in ("over25", "over15", "under25"):
            continue
        if re.search(r"\d", tok) and re.search(r"[A-Za-z]", tok):
            return tok.upper()

    m = re.search(r"code[:\s]+([A-Za-z0-9]{5,12})\b", text, re.I)
    if m:
        return m.group(1).upper()

    return None


# =========================================================
# TEAM FORM FROM sportapi
# =========================================================

def lookup_slug(f, team_id):
    try:
        rows = sa_get(f"/standings/{f['league_id']}", sportapi.H6).get("data", [])
        for r in rows:
            if r["team"]["id"] == team_id:
                return r["team"]["slug"]
    except Exception:
        pass
    return None


def team_form(f, side):
    tid = f[f"{side}_id"]
    name = f[f"{side}_team"]

    def fetch_results(s):
        try:
            return sa_get(f"/teams/slug/{s}", sportapi.H6).get("results", [])
        except Exception:
            return []

    res, slug = [], None

    for s in dict.fromkeys(x for x in (f.get(f"{side}_slug"), slugify(name)) if x):
        res = fetch_results(s)
        if res:
            slug = s
            break

    if not res:
        s = lookup_slug(f, tid)
        if s:
            res = fetch_results(s)
            slug = s if res else None

    if not res:
        return None

    fin = [
        m for m in res
        if m.get("status") in sportapi.FIN
        and m.get("home_score") is not None
        and m.get("away_score") is not None
    ]
    fin.sort(key=lambda m: m.get("date", ""), reverse=True)

    rows = []

    for m in fin[:FORM_N]:
        home = m.get("home_slug") == slug or m.get("home_team") == name
        away = m.get("away_slug") == slug or m.get("away_team") == name

        if not (home or away):
            continue

        gf, ga = (
            (m["home_score"], m["away_score"]) if home
            else (m["away_score"], m["home_score"])
        )
        rows.append((gf, ga, "H" if home else "A"))

    n = len(rows)

    if n < MIN_FORM:
        return None

    sc = sum(1 for gf, ga, _ in rows if gf > 0)
    co = sum(1 for gf, ga, _ in rows if ga > 0)
    bt = sum(1 for gf, ga, _ in rows if gf > 0 and ga > 0)
    o15 = sum(1 for gf, ga, _ in rows if gf + ga >= 2)
    o25 = sum(1 for gf, ga, _ in rows if gf + ga >= 3)
    o35 = sum(1 for gf, ga, _ in rows if gf + ga >= 4)

    def wdl(sub):
        w = sum(1 for gf, ga, _ in sub if gf > ga)
        d = sum(1 for gf, ga, _ in sub if gf == ga)
        return {"n": len(sub), "w": w, "d": d, "l": len(sub) - w - d}

    return {
        "n": n, "sc": sc, "co": co, "bt": bt, "o15c": o15, "o25c": o25,
        "scored": sc / n, "conceded": co / n, "btts": bt / n,
        "o15": o15 / n, "o25": o25 / n, "o35c": o35, "o35": o35 / n,
        "all": wdl(rows),
        "H": wdl([r for r in rows if r[2] == "H"]),
        "A": wdl([r for r in rows if r[2] == "A"]),
    }


def load_forms(fixtures, budget=None):
    """Load team form in parallel, but never longer than FORM_BUDGET seconds.
    Returns (forms, unfinished_team_count)."""

    tasks = {}

    for f in fixtures:
        for side in ("home", "away"):
            tasks.setdefault(f[f"{side}_id"], (f, side))

    def work(item):
        tid, (f, side) = item
        try:
            return tid, team_form(f, side)
        except Exception as e:
            print("FORM ERROR:", f.get(f"{side}_team"), type(e).__name__, e, flush=True)
            return tid, None

    ex = ThreadPoolExecutor(max_workers=16)
    futs = [ex.submit(work, item) for item in tasks.items()]

    done, pending = wait(futs, timeout=budget or FORM_BUDGET)

    # slow requests keep running in the background and fill the memory for next time
    ex.shutdown(wait=False, cancel_futures=True)

    forms = {}

    for fu in done:
        try:
            tid, form = fu.result()
            forms[tid] = form
        except Exception:
            pass

    return forms, len(pending)


# =========================================================
# MARKETS: SCORING THE MATCHES
# =========================================================

MARKETS = {
    "gg": {
        "label": "GG (both teams to score)", "show": "BTTS Yes",
        "market": "GG/NG", "pick": "Yes",
        "search": "GG/NG,Both Teams To Score,BTTS",
    },
    "over25": {
        "label": "Over 2.5 goals", "show": "Over 2.5 Goals",
        "market": "Over/Under 2.5", "pick": "Over 2.5",
        "search": "Over/Under,Total",
    },
    "over15": {
        "label": "Over 1.5 goals", "show": "Over 1.5 Goals",
        "market": "Over/Under 1.5", "pick": "Over 1.5",
        "search": "Over/Under,Total",
    },
    # straight win is now booked as 2UP (falls back to the plain win if SportyBet has no 2UP)
    "win_home": {
        "label": "Home 2UP (win)", "show": "Home 2UP",
        "market": "1X2 - 2UP", "pick": "Home", "search": "1X2",
    },
    "win_away": {
        "label": "Away 2UP (win)", "show": "Away 2UP",
        "market": "1X2 - 2UP", "pick": "Away", "search": "1X2",
    },
    "up1_home": {
        "label": "Home 1UP (with Over 2.5 form)", "show": "Home 1UP",
        "market": "1X2 - 1UP", "pick": "Home",
    },
    "up1_away": {
        "label": "Away 1UP (with Over 2.5 form)", "show": "Away 1UP",
        "market": "1X2 - 1UP", "pick": "Away",
    },
    "eh_home": {
        "label": "Home to win either half", "show": "Home to win either half",
        "market": "Win Either Half", "pick": "Home",
    },
    "eh_away": {
        "label": "Away to win either half", "show": "Away to win either half",
        "market": "Win Either Half", "pick": "Away",
    },
    "dc_12": {
        "label": "Home or away (no draw)", "show": "Home or Away",
        "market": "Double Chance", "pick": "Home or Away", "search": "Double Chance",
    },
    "under35": {
        "label": "Under 3.5 goals", "show": "Under 3.5 Goals",
        "market": "Over/Under 3.5", "pick": "Under 3.5",
    },
    "ts_home": {
        "label": "Home team to score", "show": "Home to score",
        "market": "Home Team Goals 0.5", "pick": "Home Over 0.5",
    },
    "ts_away": {
        "label": "Away team to score", "show": "Away to score",
        "market": "Away Team Goals 0.5", "pick": "Away Over 0.5",
    },
    "dc_1x": {
        "label": "Home or draw", "show": "Home or Draw",
        "market": "Double Chance", "pick": "Home or Draw", "search": "Double Chance",
    },
    "dc_x2": {
        "label": "Draw or away", "show": "Draw or Away",
        "market": "Double Chance", "pick": "Draw or Away", "search": "Double Chance",
    },
}

# what the user's word means -> which concrete markets are tried
GROUPS = {
    "gg": ["gg"],
    "over25": ["over25"],
    "over15": ["over15"],
    "win": ["win_home", "win_away"],
    "up1": ["up1_home", "up1_away"],
    "dc": ["dc_1x", "dc_x2"],
    "under35": ["under35"],
    "ts": ["ts_home", "ts_away"],
    "eh": ["eh_home", "eh_away"],
    "dc1x": ["dc_1x"],
    "dcx2": ["dc_x2"],
    "dc12": ["dc_12"],
    "auto": ["gg", "over25", "over15", "under35", "up1_home", "up1_away",
             "win_home", "win_away", "dc_1x", "dc_x2", "dc_12", "ts_home", "ts_away",
             "eh_home", "eh_away"],
}

TITLES = {
    "gg": "GG ticket", "over25": "Over 2.5 ticket", "over15": "Over 1.5 ticket",
    "win": "2UP ticket", "up1": "1UP ticket", "dc": "Double chance ticket",
    "under35": "Under 3.5 ticket", "ts": "Team to score ticket", "eh": "Win either half ticket",
    "dc1x": "Home or draw ticket", "dcx2": "Draw or away ticket", "dc12": "Home or away ticket",
    "auto": "Best picks ticket",
}

# 1UP has no price in SportyBet's match list, so its odds are checked against the plain 1X2 price
BASE_KEY = {"up1_home": "win_home", "up1_away": "win_away"}

# keys that are booked from the 1X2 - 1UP / 2UP markets: key -> (UP number, side)
UP_KEYS = {
    "win_home": (2, "home"), "win_away": (2, "away"),
    "up1_home": (1, "home"), "up1_away": (1, "away"),
}

# markets that are not in SportyBet's match list: they are read from the event page when the ticket is built
PAGE_KEYS = {"under35", "ts_home", "ts_away", "eh_home", "eh_away"}

# win either half: key -> side
EH_KEYS = {"eh_home": "home", "eh_away": "away"}

# mixed tickets take picks family by family, so no single market (e.g. Over 2.5) dominates
FAMILY = {
    "gg": "gg", "over25": "o25", "over15": "o15", "under35": "u35",
    "win_home": "win", "win_away": "win", "up1_home": "up1", "up1_away": "up1",
    "dc_1x": "dc", "dc_x2": "dc", "dc_12": "dc", "ts_home": "ts", "ts_away": "ts",
    "eh_home": "eh", "eh_away": "eh",
}
FAM_ORDER = ["win", "o25", "eh", "up1", "u35", "o15", "dc", "ts", "gg"]


def venue_record(form, venue):
    """Wins/draws/losses at home (H) or away (A); falls back to all matches if fewer than 3."""
    r = form[venue]
    return (r, True) if r["n"] >= 3 else (form["all"], False)


def o15_ok(h, a, loose=False):
    """Over 1.5 check that every prediction must pass."""
    r = 0.1 if loose else 0.0
    return min(h["o15"], a["o15"]) >= 0.6 - r and (h["o15"] + a["o15"]) / 2 >= 0.75 - r


def score_market(key, h, a, loose=False, odds=None):
    r = 0.1 if loose else 0.0  # how much to relax the thresholds

    if key == "gg":
        est = ((h["scored"] + a["conceded"]) / 2) * ((a["scored"] + h["conceded"]) / 2)
        score = 0.5 * est + 0.5 * ((h["btts"] + a["btts"]) / 2)
        thr = 0.55 - r
        ok = min(h["btts"], a["btts"]) >= 0.5 - r
    elif key == "over25":
        score = (h["o25"] + a["o25"]) / 2
        thr = 0.60 - r
        ok = min(h["o25"], a["o25"]) >= 0.5 - r
    elif key == "over15":
        score = (h["o15"] + a["o15"]) / 2
        thr = 0.80 - r
        ok = min(h["o15"], a["o15"]) >= 0.7 - r
    elif key in ("eh_home", "eh_away"):
        hr, _ = venue_record(h, "H")
        ar, _ = venue_record(a, "A")
        hn, an = max(hr["n"], 1), max(ar["n"], 1)

        if key == "eh_home":
            base = 0.5 * hr["w"] / hn + 0.5 * ar["l"] / an
            side_ok = hr["w"] / hn >= 0.4 - r
        else:
            base = 0.5 * ar["w"] / an + 0.5 * hr["l"] / hn
            side_ok = ar["w"] / an >= 0.4 - r

        score = min(base + 0.10, 0.99)  # winning one half is easier than winning the match
        thr = 0.60 - r
        ok = side_ok
    elif key == "dc_12":
        dh = h["all"]["d"] / max(h["all"]["n"], 1)
        da = a["all"]["d"] / max(a["all"]["n"], 1)
        score = 1 - (dh + da) / 2
        thr = 0.75 - r
        ok = max(dh, da) <= 0.35 + r
    elif key == "under35":
        score = 1 - (h["o35"] + a["o35"]) / 2
        thr = 0.75 - r
        ok = max(h["o35"], a["o35"]) <= 0.35 + r
    elif key == "ts_home":
        score = (h["scored"] + a["conceded"]) / 2
        thr = 0.85 - r
        ok = h["scored"] >= 0.8 - r and a["conceded"] >= 0.6 - r
    elif key == "ts_away":
        score = (a["scored"] + h["conceded"]) / 2
        thr = 0.85 - r
        ok = a["scored"] >= 0.8 - r and h["conceded"] >= 0.6 - r
    elif key in ("up1_home", "up1_away"):
        hr, _ = venue_record(h, "H")
        ar, _ = venue_record(a, "A")
        hn, an = max(hr["n"], 1), max(ar["n"], 1)
        o25avg = (h["o25"] + a["o25"]) / 2

        if key == "up1_home":
            strength = 0.5 * hr["w"] / hn + 0.5 * ar["l"] / an
            side_ok = hr["w"] / hn >= 0.4 - r and (odds is None or MIN_ODDS <= odds <= 2.60)
        else:
            strength = 0.5 * ar["w"] / an + 0.5 * hr["l"] / hn
            side_ok = ar["w"] / an >= 0.4 - r and (odds is None or MIN_ODDS <= odds <= 2.90)

        score = 0.6 * strength + 0.4 * o25avg
        thr = 0.55 - r
        ok = side_ok and min(h["o25"], a["o25"]) >= 0.4 - r and o25avg >= 0.5 - r
    else:
        hr, _ = venue_record(h, "H")  # home team's record at home
        ar, _ = venue_record(a, "A")  # away team's record away
        hn, an = max(hr["n"], 1), max(ar["n"], 1)

        if key == "win_home":
            score = 0.5 * hr["w"] / hn + 0.5 * ar["l"] / an
            thr = 0.60 - r
            ok = hr["w"] / hn >= 0.5 - r and (odds is None or MIN_ODDS <= odds <= 2.10)
        elif key == "win_away":
            score = 0.5 * ar["w"] / an + 0.5 * hr["l"] / hn
            thr = 0.60 - r
            ok = ar["w"] / an >= 0.5 - r and (odds is None or MIN_ODDS <= odds <= 2.40)
        elif key == "dc_1x":
            score = 0.5 * (hr["w"] + hr["d"]) / hn + 0.5 * (ar["d"] + ar["l"]) / an
            thr = 0.80 - r
            ok = (hr["w"] + hr["d"]) / hn >= 0.7 - r and (odds is None or odds >= MIN_ODDS)
        else:  # dc_x2
            score = 0.5 * (ar["w"] + ar["d"]) / an + 0.5 * (hr["d"] + hr["l"]) / hn
            thr = 0.80 - r
            ok = (ar["w"] + ar["d"]) / an >= 0.7 - r and (odds is None or odds >= MIN_ODDS)

    return {"score": score, "margin": score - thr, "strong": ok and score >= thr}


def reason_text(key, f, h, a):
    H, A = f["home_team"], f["away_team"]
    nh, na = h["n"], a["n"]

    if key == "gg":
        return (
            f"{H} scored in {h['sc']}/{nh} and conceded in {h['co']}/{nh} with BTTS in "
            f"{h['bt']}/{nh}; {A} scored in {a['sc']}/{na} and conceded in {a['co']}/{na} "
            f"with BTTS in {a['bt']}/{na}. Both sides score and concede regularly, "
            f"which supports GG."
        )

    if key == "over25":
        return (
            f"{H} had 3+ goals in {h['o25c']}/{nh} of their last matches and {A} in "
            f"{a['o25c']}/{na}. Both teams are involved in high-scoring games, "
            f"which supports Over 2.5."
        )

    if key == "over15":
        return (
            f"{H} had 2+ goals in {h['o15c']}/{nh} of their last matches and {A} in "
            f"{a['o15c']}/{na}. Both teams regularly play games with at least two goals, "
            f"which supports Over 1.5."
        )

    if key == "under35":
        return (
            f"{H} had 4+ goals in {h['o35c']}/{nh} of their last matches and {A} in "
            f"{a['o35c']}/{na}. Neither side plays very open games, which supports Under 3.5."
        )

    if key == "ts_home":
        return (
            f"{H} scored in {h['sc']}/{nh} of their last matches and {A} conceded in "
            f"{a['co']}/{na}, which supports {H} to score."
        )

    if key == "ts_away":
        return (
            f"{A} scored in {a['sc']}/{na} of their last matches and {H} conceded in "
            f"{h['co']}/{nh}, which supports {A} to score."
        )

    hr, hv = venue_record(h, "H")
    ar, av = venue_record(a, "A")
    hw = "home games" if hv else "games"
    aw = "away games" if av else "games"

    if key == "eh_home":
        return (
            f"{H} won {hr['w']}/{hr['n']} of their last {hw}, while {A} lost {ar['l']}/{ar['n']} of "
            f"their last {aw}. A stronger side usually wins at least one half, which supports {H} to win either half."
        )

    if key == "eh_away":
        return (
            f"{A} won {ar['w']}/{ar['n']} of their last {aw}, while {H} lost {hr['l']}/{hr['n']} of "
            f"their last {hw}. A stronger side usually wins at least one half, which supports {A} to win either half."
        )

    if key == "dc_12":
        return (
            f"Draws are rare for both sides ({H} {h['all']['d']}/{h['all']['n']}, "
            f"{A} {a['all']['d']}/{a['all']['n']} of their recent matches), which supports Home or Away."
        )

    if key == "up1_home":
        return (
            f"{H} won {hr['w']}/{hr['n']} of their last {hw}, while {A} lost "
            f"{ar['l']}/{ar['n']} of their last {aw}. Matches also reach 3+ goals often "
            f"({H} {h['o25c']}/{nh}, {A} {a['o25c']}/{na}), so {H} should take the lead at some point."
        )

    if key == "up1_away":
        return (
            f"{A} won {ar['w']}/{ar['n']} of their last {aw}, while {H} lost "
            f"{hr['l']}/{hr['n']} of their last {hw}. Matches also reach 3+ goals often "
            f"({H} {h['o25c']}/{nh}, {A} {a['o25c']}/{na}), so {A} should take the lead at some point."
        )

    if key == "win_home":
        return (
            f"{H} won {hr['w']}/{hr['n']} of their last {hw} (D{hr['d']} L{hr['l']}), while {A} "
            f"lost {ar['l']}/{ar['n']} of their last {aw}. A strong host against a "
            f"vulnerable visitor, which supports {H} going two goals up."
        )

    if key == "win_away":
        return (
            f"{A} won {ar['w']}/{ar['n']} of their last {aw} (D{ar['d']} L{ar['l']}), while {H} "
            f"lost {hr['l']}/{hr['n']} of their last {hw}. A strong visitor against a "
            f"weak host, which supports {A} going two goals up."
        )

    if key == "dc_1x":
        return (
            f"{H} did not lose {hr['w'] + hr['d']}/{hr['n']} of their last {hw}, and {A} "
            f"failed to win {ar['d'] + ar['l']}/{ar['n']} of their last {aw}. "
            f"That supports {H} or a draw."
        )

    return (
        f"{A} did not lose {ar['w'] + ar['d']}/{ar['n']} of their last {aw}, and {H} "
        f"failed to win {hr['d'] + hr['l']}/{hr['n']} of their last {hw}. "
        f"That supports {A} or a draw."
    )


def evaluate(f, h, a, market, ev=None, loose=False):
    """f = display dict (names, league, kickoff). ev = SportyBet event, if known."""

    best = None

    for k in GROUPS[market]:
        odds = None

        # when we know the SportyBet event, only use markets it actually lists
        # (1UP is checked against the plain 1X2 price, 2UP is booked from the event page later)
        if ev is not None and k not in PAGE_KEYS:
            p = sportybet.market_pick(ev, BASE_KEY.get(k, k))
            if not p:
                continue
            odds = p["odds"]

        r = score_market(k, h, a, loose, odds)

        if best is None or r["margin"] > best["margin"]:
            best = {**r, "key": k, "odds_est": odds}

    # every prediction must also pass the Over 1.5 check
    if best and best["strong"] and o15_ok(h, a, loose):
        return {"f": f, "h": h, "a": a, "ev": ev, **best}

    return None


def evaluate_all(f, h, a, market, ev=None, loose=False):
    """Every market that passes for this match (used by mixed tickets so they can be varied)."""

    out = []

    if not o15_ok(h, a, loose):
        return out

    for k in GROUPS[market]:
        odds = None

        if ev is not None and k not in PAGE_KEYS:
            p = sportybet.market_pick(ev, BASE_KEY.get(k, k))
            if not p:
                continue
            odds = p["odds"]

        r = score_market(k, h, a, loose, odds)

        if r["strong"]:
            out.append({"f": f, "h": h, "a": a, "ev": ev, **r, "key": k, "odds_est": odds})

    out.sort(key=lambda c: -c["margin"])
    return out


# =========================================================
# SPORTYBET: FALLBACK MARKET SEARCH (only if the list has no odds for a market)
# =========================================================

LABEL_KEYS = (
    "market", "market_name", "marketName", "name", "title", "desc",
    "description", "pick", "outcome", "label", "selection", "specifier"
)

BAD = re.compile(
    r"\b(1st half|2nd half|first half|second half|half|corners?|bookings?|cards?|"
    r"players?|exact|handicap|asian)\b|&|\band\b"
)


def walk(obj, ctx=""):
    """Yield (ancestor_text, own_text, selection) for every dict holding 'ref' and 'odds'."""

    if isinstance(obj, dict):
        own = " ".join(
            str(obj[k]) for k in LABEL_KEYS
            if isinstance(obj.get(k), (str, int, float)) and not isinstance(obj.get(k), bool)
        )
        full = (ctx + " " + own).strip()

        if "ref" in obj and "odds" in obj:
            yield ctx, own, obj

        for v in obj.values():
            if isinstance(v, (dict, list)):
                yield from walk(v, full)

    elif isinstance(obj, list):
        for v in obj:
            yield from walk(v, ctx)


def find_selection(markets, key):
    for ctx, own, sel in walk(markets):

        combined = (ctx + " " + own).lower()
        pick = (own or combined).lower()

        if BAD.search(combined):
            continue

        if key == "gg":
            if not re.search(r"both teams to score|gg\s*/\s*ng|\bbtts\b|\bgg\b", combined):
                continue
            p = re.sub(r"gg\s*/\s*ng", " ", pick)
            if re.search(r"\b(yes|gg)\b", p) and not re.search(r"\b(no|ng)\b", p):
                return sel

        else:
            line = "2.5" if key == "over25" else "1.5"
            if line not in combined:
                continue
            if not re.search(r"over\s*/\s*under|goals|total", combined):
                continue
            p = re.sub(r"over\s*/\s*under", " ", pick)
            if re.search(r"\bover\b", p) and not re.search(r"\bunder\b", p):
                return sel

    return None


def lookup_leg(c):
    """Fallback: ask SportyBet's event page for the selection. Returns (candidate, leg_or_None, why)."""

    f = c["f"]
    spec = MARKETS[c["key"]]

    if c["key"] not in ("gg", "over25", "over15"):
        return c, None, "market not listed on SportyBet"

    try:
        data = sportybet.get_markets(
            "football", f["home_team"], f["away_team"], spec["search"]
        )
    except Exception as e:
        return c, None, f"not available on SportyBet ({type(e).__name__})"

    sel = find_selection(data, c["key"])

    if not sel:
        print("NO SELECTION FOUND:", c["key"], f["home_team"], "v", f["away_team"], flush=True)
        return c, None, "market not found on SportyBet"

    try:
        odds = float(sel["odds"])
    except Exception:
        return c, None, "odds missing"

    return c, make_leg(c, {
        "ref": sel["ref"], "odds": odds,
        "market": spec["market"], "pick": spec["pick"], "show": spec["show"],
    }), ""


def extra_notes(c):
    """Text added to every pick: the Over 1.5 check, and the 2UP angle on a GG pick."""

    f, h, a = c["f"], c["h"], c["a"]
    parts = []

    if c["key"] != "over15":
        parts.append(
            f"Over 1.5 check passed: {f['home_team']} {h['o15c']}/{h['n']}, "
            f"{f['away_team']} {a['o15c']}/{a['n']} games with 2+ goals."
        )

    if c["key"] == "gg":
        best = None
        for k in ("win_home", "win_away"):
            r = score_market(k, h, a, False, None)
            if r["strong"] and (best is None or r["margin"] > best[1]["margin"]):
                best = (k, r)
        if best:
            team = f["home_team"] if best[0] == "win_home" else f["away_team"]
            parts.append(f"2UP angle: {team} is also strong enough for a 2UP.")

    return (" " + " ".join(parts)) if parts else ""


def make_leg(c, pick):
    """pick = {"ref", "odds", "market", "pick", "show"}"""

    f = c["f"]

    return {
        "home": f["home_team"],
        "away": f["away_team"],
        "kickoff": f.get("kickoff_utc", ""),
        "sport": "football",
        "ref": pick["ref"],
        "market": pick["market"],
        "pick": pick["pick"],
        "show": pick["show"],
        "odds": pick["odds"],
        "reason": reason_text(c["key"], f, c["h"], c["a"]) + extra_notes(c),
        "league": f.get("league_name", ""),
        "country": f.get("country", ""),
        "tournament": f.get("tournament", ""),
        "kickoff_label": kick_time(f),
        "kickoff_short": kick_short(f),
    }


def resolve_pick(c, allow_up_lookup=True):
    """Find the SportyBet selection (ref + odds) for a candidate.
    1UP / 2UP come from the event page; everything else from the match list.
    Returns (pick, why). pick is None when SportyBet does not offer it, and why says why."""

    key, ev, f = c["key"], c["ev"], c["f"]
    spec = MARKETS[key]

    if key in UP_KEYS:
        n, side = UP_KEYS[key]
        team = f["home_team"] if side == "home" else f["away_team"]

        p, why = None, ""

        if allow_up_lookup:
            try:
                p, why = sportybet.up_lookup(ev, n, side, UP_MIN_ODDS)
            except Exception as e:
                p, why = None, f"{n}UP lookup failed ({type(e).__name__})"
                print("UP LOOKUP ERROR:", f["home_team"], "v", f["away_team"], type(e).__name__, e, flush=True)
        else:
            why = "too many 1UP/2UP lookups for one request"

        if p:
            return {"ref": p["ref"], "odds": p["odds"], "market": p["market"],
                    "pick": p["pick"], "show": f"{team} {n}UP"}, ""

        if n == 2 and "below" not in why:
            # 2UP not usable: fall back to the plain win so the match is not lost
            sp = sportybet.market_pick(ev, key)
            if sp:
                return {"ref": sp["ref"], "odds": sp["odds"], "market": sp["market"],
                        "pick": sp["pick"], "show": f"{team} to win (2UP unavailable)"}, ""

        return None, why

    if key in EH_KEYS:
        side = EH_KEYS[key]
        team = f["home_team"] if side == "home" else f["away_team"]

        try:
            p, why = sportybet.either_half_lookup(ev, side, MIN_ODDS)
        except Exception as e:
            p, why = None, f"win either half lookup failed ({type(e).__name__})"
            print("EH LOOKUP ERROR:", f["home_team"], "v", f["away_team"], type(e).__name__, e, flush=True)

        if p:
            return {"ref": p["ref"], "odds": p["odds"], "market": p["market"],
                    "pick": p["pick"], "show": f"{team} to win either half"}, ""

        return None, why

    if key in PAGE_KEYS:
        try:
            p = sportybet.market_pick_any(ev, key)
        except Exception as e:
            p = None
            print("PAGE LOOKUP ERROR:", f["home_team"], "v", f["away_team"], type(e).__name__, e, flush=True)

        show = spec["show"]
        if key == "ts_home":
            show = f"{f['home_team']} to score"
        elif key == "ts_away":
            show = f"{f['away_team']} to score"

        if p:
            return {"ref": p["ref"], "odds": p["odds"], "market": p["market"],
                    "pick": p["pick"], "show": show}, ""

        return None, f"{spec['label']} is not offered on SportyBet for this match"

    p = sportybet.market_pick(ev, key)

    if p:
        return {"ref": p["ref"], "odds": p["odds"], "market": p["market"],
                "pick": p["pick"], "show": spec["show"]}, ""

    return None, "market not listed on SportyBet"


def warm_up_pages(cands, limit=10):
    """Load the SportyBet event pages of the first 1UP / 2UP / page-market candidates, gently:
    nothing at all during a SportyBet cooldown, 2 pages at a time, with a short pause."""

    if sportybet._cooling():
        return

    ids = []
    for c in cands:
        if (c["key"] in UP_KEYS or c["key"] in PAGE_KEYS) and c["ev"]["event_id"] not in ids:
            ids.append(c["ev"]["event_id"])
            if len(ids) >= limit:
                break

    if not ids:
        return

    def load(i):
        time.sleep(0.3)
        return sportybet.event_markets(i)

    ex = ThreadPoolExecutor(max_workers=2)
    futs = [ex.submit(load, i) for i in ids]
    wait(futs, timeout=MARKET_BUDGET)
    ex.shutdown(wait=False, cancel_futures=True)


def warm_sportybet():
    """Load SportyBet's match list once. Returns (status, message):
    ("ok", ""), ("timeout", msg) or ("error", msg)."""

    fn = getattr(sportybet, "_events", None)

    if fn is None:
        return "ok", ""

    ex = ThreadPoolExecutor(max_workers=1)
    fu = ex.submit(fn, "football")
    done, _ = wait([fu], timeout=EVENTS_BUDGET)
    ex.shutdown(wait=False)

    if not done:
        return "timeout", "SportyBet's match list is still loading"

    try:
        fu.result()
        return "ok", ""
    except Exception as e:
        return "error", (str(e) or type(e).__name__)


# =========================================================
# BUILDING A TICKET
# =========================================================

def book_legs(legs, s):
    r = sportybet.book(legs)
    item = {
        "code": r["code"],
        "games": len(legs),
        "odds": round(r.get("total_odds") or prod(legs), 2),
        "platform": "sportybet",
    }
    s["codes"].append(item)
    return item


def format_legs(legs):
    blocks = []

    for i, x in enumerate(legs, 1):
        when_txt = x.get("kickoff_short") or x.get("kickoff_label") or ""
        place = place_line(x, when_txt)
        shown = x.get("show") or f"{x.get('market', '')} {x.get('pick', '')}".strip()

        lines = [f"**{i}. {x['home']} vs {x['away']}**"]

        if place:
            lines.append(place)

        lines.append(f"🎯 **{shown} @{x['odds']:.2f}**")

        if x.get("reason"):
            lines.append(f"> {x['reason']}")

        blocks.append("\n".join(lines))

    return "\n\n".join(blocks)


def sa_fixtures(d):
    data = sa_get(f"/fixtures/date/{d.isoformat()}", sportapi.H1).get("data", [])
    return [f for f in data if f.get("status") == "Scheduled"]


def match_fixture(ev, fixtures):
    """Find the SportAPI fixture that is the same match as a SportyBet event."""

    best, best_score = None, 0.0

    for f in fixtures:
        ts = ts_of(f.get("kickoff_utc"))
        if ts is None or abs(ts * 1000 - ev["ms"]) > 30 * 60 * 1000:
            continue
        score = (sim(ev["home"], f["home_team"]) + sim(ev["away"], f["away_team"])) / 2
        if score > best_score:
            best, best_score = f, score

    return best if best_score >= 0.70 else None


def sb_window_events(d_from, d_to):
    """SportyBet football events kicking off in the window (Nigeria time), not started yet."""

    start = datetime.combine(d_from, datetime.min.time(), tzinfo=WAT).timestamp() * 1000
    end = datetime.combine(d_to + timedelta(days=1), datetime.min.time(), tzinfo=WAT).timestamp() * 1000
    now_ms = time.time() * 1000

    return [
        e for e in sportybet._events("football")
        if max(start, now_ms) <= e["ms"] < end
    ]


def rank_events(evs, market, limit):
    """Order the events by how promising SportyBet's own odds make them (no SportAPI calls)."""

    def lowest(ev, group):
        odds = [
            p["odds"]
            for p in (sportybet.market_pick(ev, BASE_KEY.get(k, k)) for k in GROUPS[group])
            if p
        ]
        return min(odds) if odds else None

    def proxy(ev, group):
        o = lowest(ev, group)
        if o:
            return o
        o25 = lowest(ev, "over25")  # high-scoring games are good for GG and Over 1.5 too
        return (o25 + 0.3) if o25 and group in ("gg", "over15") else 99

    groups = ["gg", "over25", "win", "up1"] if market == "auto" else [market]
    lists = [sorted(evs, key=lambda e, g=group: proxy(e, g)) for group in groups]

    out, seen = [], set()

    for i in range(max(len(x) for x in lists)):
        for lst in lists:
            if i < len(lst) and lst[i]["event_id"] not in seen:
                seen.add(lst[i]["event_id"])
                out.append(lst[i])
        if len(out) >= limit:
            break

    return out[:limit]


def enough(cands, count, target):
    by_event = {}

    for c in cands:
        by_event.setdefault(c["ev"]["event_id"], c.get("odds_est") or 1.5)

    if count:
        return len(by_event) >= count + 2

    if not by_event:
        return False

    # a target needs a bigger pool than the target itself, so a combination can land exactly on it
    return math.prod(by_event.values()) >= target * 3


def pick_subset(legs, target, tols=(0.05, 0.10, 0.20, 0.35)):
    """Choose legs (one per match) so the ticket lands on the target odds.
    It tries target up to +5% first and only widens if nothing fits. Among the tickets that fit,
    the one with the best combined stats score wins, so fewer and stronger legs are preferred.
    Returns (chosen_legs, odds, tolerance_used). tolerance_used is None when the target could not be
    reached; the closest ticket is returned instead."""

    step = 0.002
    max_idx = int(math.log(target * (1 + tols[-1])) / step) + 2
    states = {0: (0.0, [])}

    for leg in legs:
        w = math.log(max(min(leg.get("_p", 0.6), 0.99), 0.05))
        add = round(math.log(leg["odds"]) / step)
        new = dict(states)

        for idx, (sc, ch) in states.items():
            j = idx + add
            if j > max_idx:
                continue
            val = sc + w
            if j not in new or val > new[j][0]:
                new[j] = (val, ch + [leg])

        states = new

    for tol in tols:
        best = None
        for sc, ch in states.values():
            if not ch:
                continue
            o = math.prod(x["odds"] for x in ch)
            if target <= o <= target * (1 + tol) and (best is None or sc > best[0]):
                best = (sc, ch, o)
        if best:
            return best[1], round(best[2], 2), tol

    best = None
    for sc, ch in states.values():
        if not ch:
            continue
        o = math.prod(x["odds"] for x in ch)
        gap = abs(math.log(o / target))
        if best is None or gap < best[0] or (gap == best[0] and sc > best[1]):
            best = (gap, sc, ch, o)

    if best:
        return best[2], round(best[3], 2), None

    return [], 0, None


def display_fixture(ev):
    return {
        "home_team": ev["home"],
        "away_team": ev["away"],
        "league_name": ev["league"],
        "country": ev.get("country", ""),
        "tournament": ev.get("tournament", ""),
        "kickoff_utc": iso_from_ms(ev["ms"]),
    }


def build_ticket(t, s):
    t0 = time.time()

    d_from, d_to, when = parse_dates(t)
    market = parse_market(t) or "auto"
    count, target = parse_numbers(t)
    loose = bool(re.search(r"\b(risky|risk|loose|any|don'?t mind|dont mind)\b", t))

    if not count and not target:
        count = 5

    status, sb_msg = warm_sportybet()

    if status == "timeout":
        return (
            "SportyBet's match list is still loading (the first load after a restart takes "
            "up to a minute). Ask me again in a minute and it will answer fast."
        )

    if status == "error":
        return stats_only(t, d_from, d_to, when, market, count, 12, sb_msg)

    # ---- 1. SportyBet's own list, no SportAPI calls
    evs = sb_window_events(d_from, d_to)

    pseudo = [{"league_name": e["league"], "_ev": e} for e in evs]
    pseudo, league_label = pick_leagues(t, pseudo)
    evs = [p["_ev"] for p in pseudo]

    # matches sent earlier are NOT skipped any more: the same match can be used again
    sent = s.setdefault("sent", set())
    excluded_n = 0

    if not evs:
        return (
            f"SportyBet has no {'' if league_label == 'all leagues' else league_label + ' '}matches for {when}. "
            f"Try another day or league, for example: "
            f"\"Give me 5 GG matches from tomorrow's Premier League\"."
        )

    total_found = len(evs)
    ranked = rank_events(evs, market, 1000)  # best-looking first, by SportyBet's own odds

    # ---- 2. SportAPI fixtures for those days (1 call per day, remembered)
    dates = sorted({datetime.fromtimestamp(e["ms"] / 1000, timezone.utc).date() for e in ranked})

    fixtures = []
    for d in dates:
        try:
            fixtures += sa_fixtures(d)
        except Exception as e:
            if "limit" in str(e).lower():
                return f"Both stats APIs have reached their daily limit. It resets at 00:00 UTC. ({e})"
            print("FIXTURES ERROR:", d, e, flush=True)

    # keep only matches the stats provider knows (free: no API calls), still in ranked order
    pairs_all, unmatched = [], 0

    for ev in ranked:
        fx = match_fixture(ev, fixtures)
        if fx:
            pairs_all.append((ev, fx))
        else:
            unmatched += 1

    if not pairs_all:
        return (
            f"None of the {len(ranked)} best-looking {league_label} matches for {when} are covered by "
            f"my stats provider ({len(fixtures)} fixtures loaded), so I cannot check their form. "
            f"Try naming a league, for example \"Premier League\" or \"Europa League\"."
        )

    covered = len(pairs_all)

    # ---- 3. check form in rounds, stop as soon as there are enough strong matches
    cands, checked_pairs, checked, no_stats, unfinished = [], [], 0, 0, 0
    pairs_all = pairs_all[:MAX_ANALYSE]

    for i in range(0, len(pairs_all), BATCH):
        remaining = TOTAL_BUDGET - (time.time() - t0)

        if i > 0 and remaining < 15:
            break

        pairs = pairs_all[i:i + BATCH]

        forms, unf = load_forms([fx for _, fx in pairs], max(8, min(FORM_BUDGET, remaining - 8)))
        unfinished += unf

        for ev, fx in pairs:
            h, a = forms.get(fx["home_id"]), forms.get(fx["away_id"])
            if not h or not a:
                no_stats += 1
                continue
            checked += 1
            checked_pairs.append((ev, h, a))

            if market == "auto":
                cands.extend(evaluate_all(display_fixture(ev), h, a, market, ev, loose))
            else:
                c = evaluate(display_fixture(ev), h, a, market, ev, loose)
                if c:
                    cands.append(c)

        if enough(cands, count, target):
            break

    cands.sort(key=lambda c: -c["margin"])

    # ---- 4. build the ticket with the odds from SportyBet
    legs, skipped, used = [], [], set()
    state = {"gg": 0, "fb": (count or 8) + 3, "up": (count or 8) + 8}

    # "I want 2 odds": collect a pool of good legs first, then choose the combination that hits the number
    target_mode = bool(target and not count)

    def done():
        if count and len(legs) >= count:
            return True
        if target_mode:
            return bool(legs) and (prod(legs) >= target * 3 or len(legs) >= 30)
        if target and legs and prod(legs) >= target:
            return True
        return False

    def try_add(c, relaxed):
        """Try to put one candidate on the ticket. True if it was added."""

        eid = c["ev"]["event_id"]

        if eid in used:
            return False

        # GG must not be too much in a mixed ticket: at most GG_MAX_SHARE of the legs (always room for 1)
        if market == "auto" and c["key"] == "gg" and state["gg"] >= max(1, int((len(legs) + 1) * GG_MAX_SHARE)):
            return False

        # stop the SportyBet lookups if the request is running out of time
        if time.time() - t0 > TOTAL_BUDGET + 25:
            return False

        f = c["f"]
        name = f"{f['home_team']} vs {f['away_team']}"
        needs_page = c["key"] in UP_KEYS or c["key"] in PAGE_KEYS

        pick, why = resolve_pick(c, allow_up_lookup=(state["up"] > 0))

        if needs_page and state["up"] > 0:
            state["up"] -= 1

        if pick and pick["odds"] < MIN_ODDS:
            skipped.append(f"{name}: odds {pick['odds']:.2f} are below {MIN_ODDS:g}")
            return False

        leg = make_leg(c, pick) if pick else None

        if not leg and not needs_page and state["fb"] > 0:
            state["fb"] -= 1
            _, leg, why = lookup_leg(c)

            if leg and leg["odds"] < MIN_ODDS:
                skipped.append(f"{name}: odds {leg['odds']:.2f} are below {MIN_ODDS:g}")
                return False

        if not leg:
            skipped.append(f"{name}: {why}")
            return False

        leg["relaxed"] = relaxed
        leg["_p"] = min(max(c["score"], 0.05), 0.99)
        legs.append(leg)
        used.add(eid)

        if c["key"] == "gg":
            state["gg"] += 1

        return True

    def fill(cand_list, relaxed):
        warm_up_pages(cand_list)

        if market != "auto":
            for c in cand_list:
                if done():
                    break
                try_add(c, relaxed)
            return

        # mixed ticket: take one pick from each market family in turn
        fams = {}
        for c in cand_list:
            fams.setdefault(FAMILY[c["key"]], []).append(c)

        order = [f for f in FAM_ORDER if f in fams]
        progress = True

        while progress and not done():
            progress = False

            for fam in order:
                if done():
                    break

                lst = fams[fam]

                while lst:
                    if try_add(lst.pop(0), relaxed):
                        progress = True
                        break

    fill(cands, loose)

    relaxed_n = 0
    hit = None

    if target_mode:
        chosen, odds_, tol = pick_subset(legs, target)

        # target not reached with the strict picks? add relaxed picks from the SAME loaded data and try again
        if tol is None and not loose:
            extra = []

            for ev, h, a in checked_pairs:
                if ev["event_id"] in used:
                    continue

                if market == "auto":
                    extra.extend(evaluate_all(display_fixture(ev), h, a, market, ev, True))
                else:
                    c = evaluate(display_fixture(ev), h, a, market, ev, True)
                    if c:
                        extra.append(c)

            extra.sort(key=lambda c: -c["margin"])
            fill(extra, True)
            chosen, odds_, tol = pick_subset(legs, target)

        legs[:] = chosen
        relaxed_n = sum(1 for x in legs if x.get("relaxed"))
        hit = (odds_, tol)

        for x in legs:
            x.pop("_p", None)

    # not enough? use the SAME loaded form data with a relaxed check (no extra API calls)
    elif not done() and not loose:
        extra = []

        for ev, h, a in checked_pairs:
            if ev["event_id"] in used:
                continue

            if market == "auto":
                extra.extend(evaluate_all(display_fixture(ev), h, a, market, ev, True))
            else:
                c = evaluate(display_fixture(ev), h, a, market, ev, True)
                if c:
                    extra.append(c)

        extra.sort(key=lambda c: -c["margin"])

        before = len(legs)
        fill(extra, True)
        relaxed_n = len(legs) - before

    if not legs:
        return (
            f"I checked the form of {checked} {league_label} matches for {when} "
            f"({total_found} on SportyBet; only {covered} have stats data, {no_stats} had no usable form), "
            f"but none passed the stats checks.\n"
            + "\n".join(skipped[:5])
        )

    s["ticket"][:] = legs
    s["slips"] = []
    s["fresh"] = True
    sent.update(used)

    # ---- 5. book it
    title = TITLES.get(market, "Ticket")
    total = prod(legs)

    short = bool((count and len(legs) < count) or (target and total < target * 0.9))

    if count and len(legs) < count:
        head = f"🎟 **{title} — {len(legs)} of {count} {when}**"
    else:
        head = f"🎟 **{title} — {len(legs)} legs, {total} odds**"

    try:
        item = book_legs(legs, s)
        code_line = f"📋 Code: [[code:{item['code']}|sportybet]] — {item['games']} games, {item['odds']} odds."
    except Exception as e:
        code_line = (
            f"Ticket built, but SportyBet booking failed: {type(e).__name__}: {e}\n"
            f"Total odds {total}"
        )

    notes = []

    for x in legs:
        x.pop("_p", None)

    if hit:
        if hit[1] is not None:
            notes.append(f"Built to your target: {total} odds for {target:g}.")
        else:
            notes.append(
                f"I could only reach {total} odds, not {target:g}: not enough picks passed the checks. "
                f"I do not lower the standard to hit a number."
            )

    if relaxed_n:
        notes.append(
            f"{relaxed_n} pick{'s' if relaxed_n != 1 else ''} used a relaxed stats check to get closer to what you asked for."
        )

    if short:
        notes.append(
            f"Only {covered} of the {total_found} SportyBet matches for {when} have stats data "
            f"({checked} could be form-checked), and only {len(legs)} passed the checks, "
            f"so this ticket reaches {total} odds."
        )

    if unfinished:
        notes.append(
            f"The stats server was slow, so {unfinished} teams were not checked in time. "
            f"Ask again in a minute: what was loaded is remembered, so it will be faster."
        )

    parts = [head, code_line]

    if notes:
        parts.append("\n".join(notes))

    parts.append("📊 **Picks**\n" + format_legs(legs))

    reply = "\n\n".join(parts)

    if skipped and short:
        reply += "\n\nSkipped:\n" + "\n".join(skipped[:5])

    return reply


WARM_PREFETCH = os.getenv("WARM_PREFETCH", "0") == "1"
WARM_MAX = int(os.getenv("WARM_MAX", "60"))
WARM_EVERY = int(os.getenv("WARM_EVERY", "3600"))


def warm_forms_once():
    """Load team form for today's and tomorrow's matches ahead of time, so tickets build fast."""

    d1 = today()

    for d in (d1, d1 + timedelta(days=1)):
        evs = sb_window_events(d, d)

        if not evs:
            continue

        ranked = rank_events(evs, "auto", 1000)

        try:
            fixtures = sa_fixtures(d)
        except Exception as e:
            print("WARM fixtures error:", e, flush=True)
            continue

        pairs = []
        for ev in ranked:
            fx = match_fixture(ev, fixtures)
            if fx:
                pairs.append(fx)

        pairs = pairs[:WARM_MAX]

        for i in range(0, len(pairs), 12):
            load_forms(pairs[i:i + 12], 60)

        print(f"WARM: {len(pairs)} matches loaded for {d}", flush=True)


def warm_loop():
    time.sleep(90)  # let SportyBet's match list load first

    while True:
        try:
            warm_forms_once()
        except Exception as e:
            print("WARM ERROR:", type(e).__name__, e, flush=True)
        time.sleep(WARM_EVERY)


def stats_only(t, d_from, d_to, when, market, count, k, why):
    """SportyBet is unavailable: still show the stats-based picks (no odds, no code)."""

    fixtures = []
    d = d_from
    while d <= d_to:
        try:
            fixtures += sa_fixtures(d)
        except Exception as e:
            print("FIXTURES ERROR:", d, e, flush=True)
        d += timedelta(days=1)

    fixtures, league_label = pick_leagues(t, fixtures)

    if not fixtures:
        return f"I found no scheduled {league_label} matches for {when}."

    fixtures.sort(key=lambda f: f.get("kickoff_utc", ""))
    fixtures = fixtures[:k]

    forms, _ = load_forms(fixtures)

    cands = []

    for f in fixtures:
        h, a = forms.get(f["home_id"]), forms.get(f["away_id"])
        if not h or not a:
            continue
        c = evaluate(f, h, a, market)
        if c:
            cands.append(c)

    cands.sort(key=lambda c: -c["margin"])

    if not cands:
        return (
            f"SportyBet is not answering ({why}), and none of the {len(fixtures)} matches "
            f"I checked passed the stats check."
        )

    shown = cands[: (count or 8)]

    picks = []
    for i, c in enumerate(shown, 1):
        f = c["f"]
        picks.append(
            f"{i}. {f['home_team']} vs {f['away_team']}\n"
            f"   {f.get('league_name', '')} · {kick_time(f)}\n"
            f"   Market: {MARKETS[c['key']]['label']}\n"
            f"   {reason_text(c['key'], f, c['h'], c['a'])}{extra_notes(c)}"
        )

    return (
        "SportyBet did not answer, so I cannot make a booking code right now. "
        "These matches passed the stats check:\n\n"
        + "\n\n".join(picks)
        + "\n\nQuick list to add by hand in the SportyBet app:\n"
        + "\n".join(
            f"• {c['f']['home_team']} v {c['f']['away_team']} - "
            f"{MARKETS[c['key']]['market']}: {MARKETS[c['key']]['pick']}"
            for c in shown
        )
        + f"\n\nWhy no code: {why}"
    )


# =========================================================
# CODES: READ, CONVERT, BOOK, EDIT
# =========================================================

def describe(out):
    lines = []
    for k, v in out.items():
        if isinstance(v, (str, int, float)) and not isinstance(v, bool):
            lines.append(f"{k}: {v}")
        elif isinstance(v, list) and v and all(isinstance(i, str) for i in v):
            lines.append(f"{k}:\n  " + "\n  ".join(v[:15]))
    return "\n".join(lines)


def do_read(code, s, platform=None):
    """Read a booking code and list its games. `platform` is the bookmaker key when we know it
    (the user named it, or BetOracle made that code), which also fixes the SportyBet / MSport mix-up."""

    try:
        out = router.read_for_chat(code, platform)
    except Exception as e:
        return f"I could not read code {code}: {type(e).__name__}: {e}"

    if out.get("needs_confirmation"):
        return out["message"].replace(
            "Ask the user which bookmaker it is from.",
            f'Tell me which one, e.g. "read {code} on msport".'
        )

    legs = out.pop("legs_list", None)

    if legs:
        s["ticket"][:] = legs
        s["slips"] = []

        # which bookmaker the code belongs to (for the logo)
        pkey = None
        try:
            pkey = bookmakers.canon(out.get("platform"))
        except Exception:
            pkey = None
        pkey = pkey or norm(out.get("platform") or "")

        # logo + code + copy button, then the games inside the code
        return f"[[code:{code}|{pkey}]]\n\n" + "\n".join(
            f"{i}. {x['home']} vs {x['away']}: {x['market']} {x['pick']} @ {x['odds']}"
            for i, x in enumerate(legs, 1)
        )

    reply = f"Loaded code {code}."

    extra = describe(out)

    if extra:
        reply += "\n\n" + extra

    reply += "\n\nTell me where to send it, e.g. \"convert to Bet9ja\"."

    return reply


def do_convert(code, target, s):
    try:
        out = router.convert_for_chat(code, None, target, False)
    except Exception as e:
        return f"Conversion failed: {type(e).__name__}: {e}"

    if "ticket" in out:
        s["ticket"][:] = out.pop("ticket")
        s["slips"] = []

    new = out.pop("new_code", None)

    label = bookmakers.BOOKMAKERS.get(target, {}).get("label", target)

    if new:
        # remember which bookmaker this new code belongs to, so pasting it later reads it correctly
        base = new if isinstance(new, dict) else {"code": new, "games": len(s["ticket"]), "odds": prod(s["ticket"])}
        s["codes"].append({**base, "platform": target})
        shown = new.get("code") if isinstance(new, dict) else new
        # success: only the bookmaker logo + code + copy button (the page draws the card)
        reply = f"[[code:{shown}|{target}]]"

        # matches the target bookmaker does not offer were skipped: say which
        for m in out.get("skipped_unavailable") or []:
            reply += f"\nNOTE: {m} isn't available on {label}, so it was skipped."

        return reply

    if out.get("note"):
        # e.g. a SportyBet code sent to "convert to SportyBet": only the note
        return f"NOTE: {out['note']}"

    reply = f"I could not create a {label} code."

    extra = describe(out)

    if extra:
        reply += "\n\n" + extra

    return reply


def do_book(s):
    legs = s["ticket"]

    if not legs:
        return "Your ticket is empty. Ask me for matches first, e.g. \"Give me 5 GG matches today\"."

    try:
        item = book_legs(legs, s)
    except Exception as e:
        return f"SportyBet booking failed: {type(e).__name__}: {e}"

    s["fresh"] = True

    return f"📋 Code: [[code:{item['code']}|sportybet]] — {item['games']} games, {item['odds']} odds."


def do_remove(t, s):
    legs = s["ticket"]

    if not legs:
        return "Your ticket is empty."

    gone = 0

    m = re.search(r"(?:below|under|less than|lower than)\s*(\d+(?:\.\d+)?)", t)

    if m:
        lim = float(m.group(1))
        keep = [x for x in legs if x["odds"] >= lim]
        gone = len(legs) - len(keep)
        legs[:] = keep
    else:
        idx = {int(n) - 1 for n in re.findall(r"\b\d{1,2}\b", t)}
        keep = [x for i, x in enumerate(legs) if i not in idx]
        gone = len(legs) - len(keep)
        legs[:] = keep

    if not gone:
        return "I did not remove anything. Say e.g. \"remove leg 3\" or \"remove odds below 1.2\"."

    if not legs:
        return "Removed. Your ticket is now empty."

    return (
        f"Removed {gone} leg(s). {len(legs)} games left, total odds {prod(legs)}.\n\n"
        + format_legs([{**x, "league": x.get("league", ""), "kickoff_label": x.get("kickoff_label", "")} for x in legs])
        + "\n\nSay \"book this ticket\" for a new code."
    )


def help_text(lead=""):
    names = ", ".join(v.get("label", k) for k, v in bookmakers.BOOKMAKERS.items())
    return (
        (lead + "\n\n" if lead else "")
        + "I build tickets from real form stats and give you the booking code. Try:\n\n"
        "• Give me 10 2UP matches today (2UP replaces straight win)\n"
        "• 5 1UP matches tomorrow (home or away goes 1 up, with Over 2.5 form)\n"
        "• Give me 10 matches that can play GG from today's European competitions\n"
        "• Double chance 5 matches tomorrow\n"
        "• Under 3.5, team to score, win either half, home or draw, draw or away\n"
        "• Over 2.5 picks for the weekend\n"
        "• Give me your best 10 odds (mixes every market I know, at most 1 GG)\n"
        "• Add \"risky\" to relax the stats check\n"
        "• receipt (makes the shareable image of your ticket)\n"
        "• Paste a booking code to read it, or: convert this to Bet9ja\n"
        "• remove leg 3 / remove odds below 1.2 / book this ticket\n\n"
        "Every pick also has to pass an Over 1.5 check.\n"
        "Markets I can build from stats right now: 2UP, 1UP, GG, Over 1.5, Over 2.5, Under 3.5, team to score, win either half, double chance.\n"
        "No pick with odds below 1.20 is ever used.\n"
        f"Bookmakers: {names}"
    )


# =========================================================
# ROUTING: WHAT DOES THE USER WANT?
# =========================================================

def handle(msg, s):
    text = (msg or "").strip()
    t = text.lower()

    if not t or re.match(r"^(hi+|hello|hey|yo|help|start|menu)\b", t) or "what can you do" in t:
        return help_text("Hi! I'm BetOracle.")

    code = detect_code(text)
    bk = detect_bookmaker(t)
    conv = re.search(r"\b(convert|change|move|switch|transfer|send|put)\b", t)
    readw = re.search(r"\b(read|check|load|open|show|see|view|code|booking)\b", t)

    # 1. a booking code was pasted
    if code and (conv or bk or readw or norm(text) == norm(code)):
        # "read B2R6F7Q on msport": the user names the bookmaker the code is FROM
        if bk and not conv and re.search(r"\b(read|load|open|view|show)\b", t):
            return do_read(code, s, bk)

        if bk:
            return do_convert(code, bk, s)

        # a code BetOracle made earlier: we know which bookmaker it belongs to
        known = next((c.get("platform") for c in reversed(s["codes"]) if c.get("code") == code), None)
        return do_read(code, s, known)

    # 2. "convert this to Bet9ja" with no code: use the last code
    if bk and conv:
        if s["codes"]:
            return do_convert(s["codes"][-1]["code"], bk, s)
        return "Paste the booking code you want to convert, or ask me for a ticket first."

    # 3a. forget the matches already sent
    if re.search(r"\b(reset|forget|clear)\s+(the\s+|my\s+)?(matches|history)\b", t):
        s.setdefault("sent", set()).clear()
        return "Done. I will use any match again, including the ones I already sent."

    # 3. clear
    if re.search(r"\b(clear|reset|empty|start over)\b", t):
        s["ticket"].clear()
        s["slips"] = []
        return "Ticket cleared."

    # 4. remove legs
    if re.search(r"\b(remove|delete|drop)\b", t) and s["ticket"]:
        return do_remove(t, s)

    market = parse_market(t)
    count, target = parse_numbers(t)

    # 5. book the current ticket
    if (
        re.search(r"\bbook\b", t)
        and re.search(r"\b(this|it|that|ticket|slip|now)\b", t)
        and not market
        and not re.search(r"\d", t)
    ):
        return do_book(s)

    # 6. build a new ticket
    if market or count or target or mentions_league(t) or re.search(
        r"\b(match|matches|game|games|pick|picks|odds?|ticket|slip|tips?|predict\w*|banker|safe|book|today|tomorrow|weekend|tonight)\b", t
    ):
        return build_ticket(t, s)

    return help_text("I did not catch that.")


# =========================================================
# FASTAPI APPLICATION
# =========================================================

class Chat(BaseModel):
    session: str
    message: str


app = FastAPI()


@app.on_event("startup")
def preload_sportybet():
    """Load SportyBet's match list in the background so the first request is fast."""

    def go():
        try:
            sportybet._events("football")
            print("SportyBet match list preloaded", flush=True)
        except Exception as e:
            print("Preload failed:", e, flush=True)

    threading.Thread(target=go, daemon=True).start()

    if WARM_PREFETCH:
        threading.Thread(target=warm_loop, daemon=True).start()


@app.post("/api/chat")
def chat(c: Chat):

    s = SESSIONS.setdefault(
        c.session,
        {"ticket": [], "slips": [], "codes": [], "sent": set()}
    )

    try:
        reply = handle(c.message, s)

    except Exception as e:
        traceback.print_exc()
        reply = f"Something went wrong: {type(e).__name__}: {e}"

    return {
        "reply": reply,
        "ticket": s["ticket"],
        "codes": s["codes"],
        "fresh": s.pop("fresh", False)
    }


@app.get("/api/debug-markets")
def debug_markets(home: str, away: str, search: str = ""):
    """Shows the raw SportyBet market data for a match. Use it to fix market matching."""

    t0 = time.time()

    try:
        data = sportybet.get_markets("football", home, away, search or None)
        return {"seconds": round(time.time() - t0, 1), "type": type(data).__name__, "data": data}
    except Exception as e:
        return {"seconds": round(time.time() - t0, 1), "error": f"{type(e).__name__}: {e}"}


@app.get("/api/debug-up")
def debug_up(home: str, away: str, n: int = 2, side: str = "home"):
    """Checks that 1UP / 2UP is found for a match. Example:
    /api/debug-up?home=Arsenal&away=Chelsea&n=2&side=home"""

    t0 = time.time()

    try:
        ev = sportybet._find("football", home, away)
        names = sorted({
            str(m.get("desc"))
            for m in sportybet.event_markets(ev["event_id"])
            if "up" in str(m.get("desc", "")).lower()
        })
        pick = sportybet.up_pick(ev, n, side, 0)
        return {
            "seconds": round(time.time() - t0, 1),
            "event": f"{ev['home']} v {ev['away']}",
            "markets_with_up_in_name": names,
            "pick": pick,
        }
    except Exception as e:
        return {"seconds": round(time.time() - t0, 1), "error": f"{type(e).__name__}: {e}"}


@app.get("/api/debug-match")
def debug_match():
    """Shows why SportyBet matches are (not) paired with the stats provider's fixtures."""

    d = today()

    try:
        raw = sa_get(f"/fixtures/date/{d.isoformat()}", sportapi.H1).get("data", [])
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}

    statuses = {}
    for f in raw:
        k = str(f.get("status"))
        statuses[k] = statuses.get(k, 0) + 1

    fx = [f for f in raw if f.get("status") == "Scheduled"]
    evs = sb_window_events(d, d)

    rows = []
    for ev in evs[:12]:
        best = None
        for f in fx:
            sc = (sim(ev["home"], f["home_team"]) + sim(ev["away"], f["away_team"])) / 2
            if best is None or sc > best[0]:
                ts = ts_of(f.get("kickoff_utc"))
                diff = round((ts * 1000 - ev["ms"]) / 60000) if ts else None
                best = (round(sc, 2), f["home_team"], f["away_team"], diff)
        rows.append({"sporty": f"{ev['home']} v {ev['away']}", "closest": best})

    return {
        "backup_active_today": sportapi._LIMIT["day"] == sportapi._utc_day(),
        "raw_fixtures": len(raw),
        "statuses": statuses,
        "scheduled": len(fx),
        "sporty_events": len(evs),
        "sample": raw[:2],
        "rows": rows,
    }


def calls_today():
    """How many real SportAPI calls were made today (read only, does not add to the count)."""

    try:
        day = time.strftime("calls:%Y-%m-%d", time.gmtime())

        if getattr(cache, "URL", None):
            return int(cache._redis("GET", day) or 0)

        row = cache._db.execute("select v from c where k=?", (day,)).fetchone()
        return int(row[0]) if row else 0

    except Exception:
        return -1


@app.get("/api/usage")
def usage():
    return {
        "sportapi_calls_today": calls_today(),
        "cache": "Upstash Redis (survives restarts)" if getattr(cache, "URL", None)
        else "local file (wiped on every Render restart or deploy)",
    }


@app.get("/api/bookmakers")
def bookmaker_status():
    return {
        k: {"label": v["label"], **bookmakers.caps(k)}
        for k, v in bookmakers.BOOKMAKERS.items()
    }


@app.get("/health")
def health():
    return {"ok": True, "mode": "rule-based (no AI)"}


app.mount(
    "/",
    StaticFiles(
        directory=os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "static"
        ),
        html=True
    )
)


# Run locally:
#   uvicorn app:app --reload


# =========================================================
# ADDED: market capture link (/api/capture?sport=...&key=ADMIN_KEY)
# ADDED: accounts (/api/auth/...: sign up, sign in, forgot / reset password), see auth.py
# Kept at the very end so the new routes are placed before the website files.
# =========================================================

import capture_markets
import auth
_n = len(app.router.routes)
app.include_router(capture_markets.router)
app.include_router(auth.router)
_new = app.router.routes[_n:]
del app.router.routes[_n:]
app.router.routes[0:0] = _new


# =========================================================
# ADDED: odds-only matcher for basketball, hockey and extra football markets
# =========================================================

import generic_market
generic_market.install(globals())


# =========================================================
# ADDED: the "matches already sent" rule is OFF.
# generic_market.py (basketball, hockey, extra football stats) still has its own
# skip-already-sent filter, so the list is emptied before every message.
# This wrapper must stay LAST, after generic_market.install(...).
# =========================================================

_handle_before_sent_fix = handle


def handle(msg, s):
    s["sent"] = set()
    return _handle_before_sent_fix(msg, s)
