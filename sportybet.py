"""SportyBet Nigeria adapter for BetOracle.

SportyBet has no public API: this talks to the same JSON endpoints its own website uses.
They are unofficial and can change.

This version sends requests EXACTLY the way the working SportyTips provider does:
- Python's built-in urllib (no httpx) with the same headers: Android Chrome user agent
  plus the clientid / operid / platform headers SportyBet's own web app sends.
- The same parameters for the event list and event pages.
- HTTP 202 (SportyBet's bot-protection answer) fails immediately with a clear message.
- Optional SPORTYBET_PROXY environment variable (http://user:pass@host:port).
- The event list is fetched under a lock, so parallel requests do not hammer SportyBet.
- The event list (with the GG and Over/Under odds that come with it) is also kept in this
  process's own memory for 30 minutes, and each event page for 5 minutes, so repeat requests
  cost nothing even if cache.py does not keep them.

NEW: 1UP / 2UP markets ("1X2 - 1UP", "1X2 - 2UP"). They are not in the event list, so
up_pick() reads them from the event page by NAME (same method as the SportyTips provider).

FIX: a selection reference is 'eventId|marketId|specifier|outcomeId', but a specifier can itself
contain '|' (quarter and period markets, e.g. 'total=31.5|quarternr=1'). split_ref() reads it safely.

NEW (rate limit): on bizCode 19411 the adapter does NOT retry. It starts a cooldown
(SPORTYBET_COOLDOWN seconds, default 300) during which it makes no SportyBet calls at all.
If a refresh of the event list fails, the last good list is served instead (stale beats nothing).

NEW (relay): every SportyBet call goes through a Cloudflare Worker relay (BASE below) and
carries the x-relay-key header, so SportyBet sees Cloudflare's IP instead of Render's.
"""
import os, re, json, time, threading
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen, build_opener, ProxyHandler
from datetime import datetime, timezone, timedelta
from difflib import SequenceMatcher
from cache import cached

# EDIT 1: calls go to the Cloudflare Worker relay, not straight to SportyBet
BASE = "https://sbrelay.adedayo3436.workers.dev/api/ng"

HEAD = {
    "User-Agent": "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/120 Mobile Safari/537.36",
    "Accept": "application/json",
    "Content-Type": "application/json",
    "clientid": "web",
    "operid": "2",
    "platform": "web",
    "x-relay-key": "adedayo3436",   # EDIT 2: must match the key inside the Worker
}

SPORTS = {"football": "sr:sport:1", "basketball": "sr:sport:2", "baseball": "sr:sport:3", "ice hockey": "sr:sport:4", "tennis": "sr:sport:5",
          "handball": "sr:sport:6", "rugby": "sr:sport:12", "snooker": "sr:sport:19", "table tennis": "sr:sport:20",
          "cricket": "sr:sport:21", "darts": "sr:sport:22", "volleyball": "sr:sport:23"}

MAIN_IDS = "1,18,10,11,29,16,225,219"      # markets shown by default in get_markets
LIST_IDS = "1,10,18,29"                    # markets requested for the event list (same as SportyTips)
LAGOS = timezone(timedelta(hours=1))
TIMEOUT = 20

PROXY = os.getenv("SPORTYBET_PROXY") or None
_OPEN = build_opener(ProxyHandler({"http": PROXY, "https": PROXY})).open if PROXY else urlopen
VIRTUAL_RE = re.compile(
    r"\bsrl\b|simulated|virtual|e-?soccer|e-?football|cyber|volta|battle\s*-?\s*\d+\s*min", re.I)
_EV_LOCK = threading.Lock()
EVENTS_TTL = int(os.getenv("SPORTYBET_EVENTS_TTL", "1800"))   # seconds the event list is reused
MAX_PAGES = int(os.getenv("SPORTYBET_MAX_PAGES", "15"))       # SportyTips uses 15; fewer pages = fewer requests
PAGE_PAUSE = float(os.getenv("SPORTYBET_PAGE_PAUSE", "0.4"))  # seconds between pages, so it is not one fast burst
_EV_MEM = {}      # sport -> (time, events)
_MK_MEM = {}      # event id -> (time, event page data)

# cooldown after a rate limit (bizCode 19411): no SportyBet calls until this time
_COOL = {"until": 0}
COOLDOWN = int(os.getenv("SPORTYBET_COOLDOWN", "300"))
RATE_MSG = "SportyBet is rate limiting this server. Wait a few minutes and retry."

BLOCKED_MSG = ("SportyBet bot protection (HTTP 202) is blocking this server's connection. "
               "Run BetOracle from your own computer, or set SPORTYBET_PROXY.")


class _Retry(Exception):
    """Temporary problem (rate limit, network, bad JSON): worth trying again."""


def split_ref(ref):
    """'eventId|marketId|specifier|outcomeId' -> (eventId, marketId, specifier, outcomeId).
    The specifier may contain '|' (e.g. 'total=31.5|quarternr=1'); event, market and outcome ids never do."""
    event_id, market_id, rest = str(ref).split("|", 2)
    specifier, outcome_id = rest.rsplit("|", 1)
    return event_id, market_id, specifier, outcome_id


def _start_cooldown(why):
    _COOL["until"] = time.time() + COOLDOWN
    print(f"SPORTYBET COOLDOWN {COOLDOWN}s ({why})", flush=True)


def _cooling():
    return time.time() < _COOL["until"]


def _http(method, path, params=None, body=None):
    url = BASE + path + ("?" + urlencode(params) if params else "")
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = Request(url, data=data, headers=HEAD, method=method)

    try:
        with _OPEN(req, timeout=TIMEOUT) as resp:
            status = resp.status
            raw = resp.read().decode("utf-8", "replace")
    except HTTPError as e:
        if e.code == 429:
            _start_cooldown("HTTP 429")
            raise RuntimeError(RATE_MSG)
        if e.code == 403:
            print("RELAY ERROR: HTTP 403 forbidden - the x-relay-key does not match the Worker", flush=True)
            raise RuntimeError("The relay refused the request (403). Check that the key in the Worker and in sportybet_provider.py match exactly.")
        print(f"SPORTYBET ERROR: HTTP {e.code} on {path}", flush=True)
        raise RuntimeError(f"SportyBet answered HTTP {e.code} on {path}")
    except (URLError, OSError) as e:
        raise _Retry(f"network error: {e}")

    if status == 202 or not raw.strip():
        print("SPORTYBET BLOCKED: HTTP 202 / empty body (bot protection)", flush=True)
        raise RuntimeError(BLOCKED_MSG)

    try:
        return json.loads(raw)
    except ValueError:
        raise _Retry(f"invalid JSON: {raw[:200]}")


def _get(path, params=None, ttl=300):
    def call():
        if _cooling():
            raise RuntimeError(RATE_MSG)
        last = ""
        for wait in (0, 4, 10):
            time.sleep(wait)
            try:
                j = _http("GET", path, params)
            except _Retry as e:
                last = str(e)
                print(f"SPORTYBET RETRY: {last}", flush=True)
                continue

            if j.get("bizCode") == 19411:
                # do not retry a rate limit: it only keeps the limiter tripped
                print("SPORTYBET BIZCODE 19411 (Rate Limit)", flush=True)
                _start_cooldown("bizCode 19411")
                raise RuntimeError(RATE_MSG)

            if j.get("bizCode") not in (None, 10000):
                print(f"SPORTYBET BIZCODE ERROR: {j.get('bizCode')} - {j.get('message')}", flush=True)
                raise RuntimeError(f"SportyBet answered {j.get('bizCode')}: {j.get('message')}")

            return j.get("data")

        raise RuntimeError(f"SportyBet is unreachable ({last}). Wait a few minutes and retry.")
    if ttl <= 0:      # kept in this process's memory by the caller, not in cache.py / Upstash
        return call()
    return cached("sb:" + path + repr(sorted((params or {}).items())), ttl, call)


def _events_locked(sport):
    sid = SPORTS.get(sport.lower())
    if not sid: raise ValueError(f"Unknown sport '{sport}'. Known: {', '.join(SPORTS)}")
    out, page = [], 1
    while page <= MAX_PAGES:
        d = _get("/factsCenter/pcUpcomingEvents",
                 {"sportId": sid, "marketId": LIST_IDS, "pageSize": 100, "pageNum": page, "todayGames": "false"}, 0) or {}
        for t in d.get("tournaments") or []:
            for e in t.get("events") or []:
                if VIRTUAL_RE.search(" ".join(str(x or "") for x in (
                        e.get("homeTeamName"), e.get("awayTeamName"), t.get("name"), t.get("categoryName")))):
                    continue          # virtual / e-soccer games have no real form
                out.append({"event_id": e["eventId"], "home": e["homeTeamName"], "away": e["awayTeamName"],
                            "ms": e["estimateStartTime"], "league": f'{t.get("categoryName", "")} {t.get("name", "")}'.strip(),
                            "country": t.get("categoryName", "") or "", "tournament": t.get("name", "") or "",
                            "markets": e.get("markets") or []})
        if page * 100 >= d.get("totalNum", 0) or not d.get("tournaments"): break
        page += 1
        time.sleep(PAGE_PAUSE)
    return out


def _events(sport):
    # one thread at a time: the first call fills the cache, the others reuse it
    with _EV_LOCK:
        hit = _EV_MEM.get(sport.lower())
        if hit and time.time() - hit[0] < EVENTS_TTL:
            return hit[1]
        try:
            data = _events_locked(sport)
        except Exception as e:
            if hit:
                # refresh failed (rate limit, network): an old list is better than no list
                print(f"SPORTYBET: refresh failed ({str(e)[:80]}), serving the older list", flush=True)
                return hit[1]
            raise
        _EV_MEM[sport.lower()] = (time.time(), data)
        return data


# ids from the SportyTips provider (all verified there)
PICK_SPECS = {
    "gg":     ("29", "",           "74", "GG/NG",         "Yes"),
    "over25": ("18", "total=2.5",  "12", "Over/Under 2.5", "Over 2.5"),
    "over15": ("18", "total=1.5",  "12", "Over/Under 1.5", "Over 1.5"),
    "win_home": ("1",  "",  "1",  "1X2",          "Home"),
    "win_away": ("1",  "",  "3",  "1X2",          "Away"),
    "dc_1x":    ("10", "",  "9",  "Double Chance", "Home or Draw"),
    "dc_x2":    ("10", "",  "11", "Double Chance", "Draw or Away"),
    "dc_12":    ("10", "",  "10", "Double Chance", "Home or Away"),
    # these may only be on the event page, not in the match list: use market_pick_any()
    "under35":  ("18", "total=3.5", "13", "Over/Under 3.5", "Under 3.5"),
    "ts_home":  ("19", "total=0.5", "12", "Home Team Goals 0.5", "Home Over 0.5"),
    "ts_away":  ("20", "total=0.5", "12", "Away Team Goals 0.5", "Away Over 0.5"),
}


def market_pick(ev, key):
    """Odds + ref for GG / Over 2.5 / Over 1.5 / 1X2 / DC straight from the event list. None if not listed."""
    if key not in PICK_SPECS:          # e.g. win-either-half is read from the event page, not the list
        return None

    mid, spec, oid, mname, pname = PICK_SPECS[key]
    for m in ev.get("markets") or []:
        if str(m.get("id")) != mid or (m.get("specifier") or "") != spec:
            continue
        if m.get("status") not in (None, 0):
            continue
        for o in m.get("outcomes") or []:
            if str(o.get("id")) != oid or o.get("isActive") in (False, 0):
                continue
            try:
                odds = float(o["odds"])
            except Exception:
                continue
            return {"odds": odds, "market": mname, "pick": pname,
                    "ref": f'{ev["event_id"]}|{mid}|{spec}|{oid}'}
    return None


def market_pick_any(ev, key):
    """Like market_pick, but if the match list does not carry the market, read it from the event page."""
    p = market_pick(ev, key)
    if p:
        return p

    mid, spec, oid, mname, pname = PICK_SPECS[key]

    for m in event_markets(ev["event_id"]):
        if str(m.get("id")) != mid or (m.get("specifier") or "") != spec:
            continue
        if m.get("status") not in (None, 0):
            continue
        for o in m.get("outcomes") or []:
            if str(o.get("id")) != oid or o.get("isActive") in (False, 0):
                continue
            try:
                odds = float(o["odds"])
            except Exception:
                continue
            return {"odds": odds, "market": mname, "pick": pname,
                    "ref": f'{ev["event_id"]}|{mid}|{spec}|{oid}'}
    return None


# =========================================================
# 1UP / 2UP  ("1X2 - 1UP", "1X2 - 2UP")
# Not part of the event list, so they are read from the event page by NAME
# (same method as the working SportyTips provider).
# =========================================================

OUT_1X2 = {"home": "1", "draw": "2", "away": "3"}
UP_MIN_ODDS_DEFAULT = 1.20


def event_markets(event_id):
    """All markets of one event (event page, kept 5 minutes in memory and in cache.py)."""
    hit = _MK_MEM.get(event_id)
    if hit and time.time() - hit[0] < 300:
        return hit[1].get("markets") or []
    d = _get("/factsCenter/event", {"eventId": event_id, "productId": 3}, 300) or {}
    _MK_MEM[event_id] = (time.time(), d)
    return d.get("markets") or []


def up_lookup(ev, n, side, min_odds=UP_MIN_ODDS_DEFAULT):
    """Odds + ref for '1X2 - nUP' (n = 1 or 2), side = 'home' or 'away'.
    Returns (pick, why): pick is None when it cannot be used and why says exactly why."""
    if n not in (1, 2) or side not in ("home", "away"):
        return None, "bad request"

    pattern = re.compile(r"\b" + str(n) + r"\s*-?\s*up\b", re.I)
    wrong = re.compile(r"handicap|total|corner|card|half|over|under|goal", re.I)
    why = f"no {n}UP market on SportyBet's page for this match"

    for m in event_markets(ev["event_id"]):
        text = f"{m.get('desc') or ''} {m.get('name') or ''}"
        if not pattern.search(text) or wrong.search(text):
            continue
        if m.get("status") not in (None, 0):
            why = f"{n}UP is suspended right now"
            continue
        spec = m.get("specifier") or ""
        for o in m.get("outcomes") or []:
            label = str(o.get("desc") or o.get("name") or "").strip().lower()
            if not (label == side or str(o.get("id")) == OUT_1X2[side]):
                continue
            if o.get("isActive") in (False, 0):
                why = f"{n}UP {side} is suspended right now"
                continue
            try:
                odds = float(o["odds"])
            except Exception:
                continue
            if odds < (min_odds or 0):
                why = f"{n}UP odds {odds:.2f} are below the {min_odds:g} minimum"
                continue
            return {"odds": odds, "market": f"1X2 - {n}UP", "pick": "Home" if side == "home" else "Away",
                    "ref": f'{ev["event_id"]}|{m.get("id")}|{spec}|{o.get("id")}'}, ""
    return None, why


def up_pick(ev, n, side, min_odds=UP_MIN_ODDS_DEFAULT):
    return up_lookup(ev, n, side, min_odds)[0]


def either_half_lookup(ev, side, min_odds=UP_MIN_ODDS_DEFAULT):
    """'Win either half' for home or away (found by NAME on the event page, like the SportyTips provider).
    Returns (pick, why)."""
    if side not in ("home", "away"):
        return None, "bad request"

    why = "win either half is not on SportyBet's page for this match"

    for m in event_markets(ev["event_id"]):
        text = f"{m.get('desc') or ''} {m.get('name') or ''}".lower()
        if "either half" not in text or "both" in text or "1st" in text or "2nd" in text:
            continue
        if m.get("status") not in (None, 0):
            why = "win either half is suspended right now"
            continue
        spec = m.get("specifier") or ""
        for o in m.get("outcomes") or []:
            label = str(o.get("desc") or o.get("name") or "").strip().lower()
            if not (side in label or (side in text and label == "yes")):
                continue
            if o.get("isActive") in (False, 0):
                why = "win either half is suspended right now"
                continue
            try:
                odds = float(o["odds"])
            except Exception:
                continue
            if odds < (min_odds or 0):
                why = f"win either half odds {odds:.2f} are below the {min_odds:g} minimum"
                continue
            return {"odds": odds, "market": "Win Either Half", "pick": "Home" if side == "home" else "Away",
                    "ref": f'{ev["event_id"]}|{m.get("id")}|{spec}|{o.get("id")}'}, ""
    return None, why


def list_events(sport, date_from, date_to, league=None):
    out = []
    for e in _events(sport):
        t = datetime.fromtimestamp(e["ms"] / 1000, LAGOS)
        if date_from <= t.strftime("%Y-%m-%d") <= date_to and (not league or league.lower() in e["league"].lower()):
            out.append({"home": e["home"], "away": e["away"], "kickoff": t.strftime("%Y-%m-%d %H:%M") + " WAT", "league": e["league"]})
    return sorted(out, key=lambda x: x["kickoff"])[:120]


def _norm(s): return re.sub(r"[^a-z0-9 ]", "", s.lower())


def _find(sport, home, away):
    score = lambda e: (SequenceMatcher(None, _norm(home), _norm(e["home"])).ratio() + SequenceMatcher(None, _norm(away), _norm(e["away"])).ratio()) / 2
    best = max(_events(sport), key=score, default=None)
    if not best or score(best) < 0.6: raise LookupError(f"{home} v {away} not found on SportyBet")
    return best


def get_markets(sport, home, away, search=None):
    ev = _find(sport, home, away)
    d = {"markets": event_markets(ev["event_id"])}
    main, rows = set(MAIN_IDS.split(",")), []
    for m in d.get("markets") or []:
        if m.get("status") != 0: continue
        name = m["desc"] + (f' ({m["specifier"]})' if m.get("specifier") else "")
        for o in m.get("outcomes") or []:
            if o.get("isActive", True):
                rows.append({"market": name, "pick": o["desc"], "odds": float(o["odds"]), "mid": str(m["id"]),
                             "ref": f'{ev["event_id"]}|{m["id"]}|{m.get("specifier") or ""}|{o["id"]}'})
    if search:
        kws = [k.strip().lower() for k in search.split(",") if k.strip()]
        shown = [r for r in rows if any(k in r["market"].lower() for k in kws)][:80]
    else:
        shown = [r for r in rows if r["mid"] in main][:80]
    names = sorted({r["market"].split(" (")[0] for r in rows})[:150]
    for r in shown: r.pop("mid")
    return {"event": f'{ev["home"]} v {ev["away"]}', "markets": shown, "all_market_names": names}


def book(selections):
    refs = [s.get("ref") for s in selections]
    if not refs or not all(refs): raise ValueError("Every selection needs the ref returned by get_markets.")
    if len(refs) > 50: raise ValueError("SportyBet allows at most 50 legs per code. Split the ticket first.")
    if _cooling():
        raise RuntimeError(RATE_MSG)
    items = []
    for ref in refs:
        eid, mid, spec, oid = split_ref(ref)
        items.append({"eventId": eid, "marketId": mid, "specifier": spec, "outcomeId": oid})

    last = ""
    for wait in (0, 4):
        time.sleep(wait)
        try:
            j = _http("POST", "/orders/share", None, {"selections": items})
            break
        except _Retry as e:
            last = str(e)
    else:
        raise RuntimeError(f"SportyBet booking failed ({last}). Wait a minute and try again.")

    if j.get("bizCode") == 19411:
        _start_cooldown("bizCode 19411 on booking")
        raise RuntimeError(RATE_MSG)
    if j.get("bizCode") not in (None, 10000): raise RuntimeError(f"SportyBet refused the booking ({j.get('bizCode')}: {j.get('message')}).")
    d = j.get("data") or {}
    if d.get("unavailableOutcomes"): raise RuntimeError(f'{len(d["unavailableOutcomes"])} leg(s) are unavailable (suspended or already started). Replace them and book again.')
    code = d.get("shareCode") or d.get("code")
    if not code: raise RuntimeError("SportyBet did not return a booking code.")
    outs = d.get("outcomes")
    return {"code": code, "total_odds": None, "url": d.get("shareURL"), "deadline": d.get("deadline"),
            "legs_confirmed": len(outs) if isinstance(outs, list) else None}


def read_code(code):
    """Load the legs of an existing SportyBet booking code."""
    d = _get(f"/orders/share/{code}", None, 60) or {}
    legs = []
    for o in d.get("outcomes") or []:
        mk = (o.get("markets") or [{}])[0]; oc = (mk.get("outcomes") or [{}])[0]
        legs.append({"home": o.get("homeTeamName"), "away": o.get("awayTeamName"), "market": mk.get("desc"), "pick": oc.get("desc"),
                     "odds": float(oc.get("odds") or 0), "ref": f'{o.get("eventId")}|{mk.get("id")}|{mk.get("specifier") or ""}|{oc.get("id")}',
                     "reason": "Loaded from an existing booking code.", "sport": "loaded"})
    return legs
