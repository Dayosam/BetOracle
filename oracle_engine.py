"""
oracle_engine.py - BetOracle's stats and prediction engine for SportyTips.

One separate file. It does NOT change smart_ticket.py, main.py or your ticket rules.
app.py calls try_handle(text) first. If the message asks for a prediction or stats
for a match or a team, this file answers it. Anything else returns None and
SportyTips carries on exactly as before.

Examples:
    predict Arsenal vs Chelsea
    stats Liverpool v Man City
    analyse Barcelona vs Real Madrid
    form Napoli                (their next match in the next 7 days)

The answer is STATS FIRST: goals, form, shots, fouls, tackles, cards, table and
head to head as numbers. Picks come after, each with one short line of numbers.

Environment variables (Render -> Environment):
    SPORTAPI_KEY           sportapi.ai key (main data source)
    GOALAPI_KEY            goal-api.com key (backup, used when sportapi says "limit reached")
    FORCE_BACKUP=1         (optional) test the backup even when sportapi still works
    ORACLE_STATS_MATCHES   (optional) how many recent matches to load shots/fouls/etc. for
                           (default 5, set 0 to switch the shots/fouls/tackles/cards lines off)

No extra Python packages are needed. Everything is remembered in memory to save calls.
"""

import json
import os
import re
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


BASE = "https://sportapi.ai/api"
H1, H6, D7, D30 = 1800, 21600, 604800, 2592000   # memory lifetimes in seconds
FIN = ("FT", "AET", "PENS", "AOT")               # finished match statuses
FORM_N = 10                                      # last N finished matches per team
MIN_FORM = 6                                     # need at least this many matches of data
DAYS_AHEAD = 7                                   # how far ahead to look for the match
WAT = timezone(timedelta(hours=1))               # Nigeria time

try:
    STATS_N = int(os.getenv("ORACLE_STATS_MATCHES", "5"))
except ValueError:
    STATS_N = 5

E_CRYSTAL = "\U0001F52E"
E_CHART = "\U0001F4CA"
E_TARGET = "\U0001F3AF"


class LimitReached(RuntimeError):
    pass


class NotFound(LookupError):
    def __init__(self, msg, code=0):
        super().__init__(msg)
        self.code = code


# =========================================================
# BACKUP API: goal-api.com
# Used automatically when sportapi.ai says "limit reached" (HTTP 429).
# It only supports fixtures, team results and league tables. Head to head and
# the shots/fouls/tackles/cards lines are skipped while the backup is in use.
# =========================================================

GOAL_BASE = "https://api.goal-api.com/v1"
GOAL_FIN = ("FINISHED", "AFTER_ET", "AFTER_PEN")

_LIMIT = {"day": None}      # UTC day on which sportapi said "limit reached"
_ID_BY_SLUG = {}            # team slug -> goal-api team id (filled when fixtures are loaded)

try:
    from zoneinfo import ZoneInfo
    _BERLIN = ZoneInfo("Europe/Berlin")   # goal-api's matchDate / matchTime are in this timezone
except Exception:
    _BERLIN = None


def _utc_day():
    return time.strftime("%Y-%m-%d", time.gmtime())


def _slug(name):
    s = unicodedata.normalize("NFKD", str(name or "")).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def _gget(path, params=None):
    key = os.getenv("GOALAPI_KEY", "").strip()

    if not key:
        raise RuntimeError("The main stats provider is unavailable and no backup key is set (add GOALAPI_KEY).")

    url = GOAL_BASE + path + ("?" + urlencode(params) if params else "")
    req = Request(
        url,
        headers={"Authorization": "Bearer " + key, "Accept": "application/json", "User-Agent": "SportyTips/1.0"},
    )

    try:
        with urlopen(req, timeout=25) as response:
            return json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        if exc.code == 429:
            raise LimitReached("both stats providers reached their daily limit")
        raise NotFound(f"backup HTTP {exc.code}", exc.code)


def _gpages(path, params, size=100, max_pages=12):
    out, off = [], 0

    for _ in range(max_pages):
        j = _gget(path, {**params, "limit": size, "offset": off})
        rows = j.get("data") or []
        out += rows

        if not rows or not (j.get("pagination") or {}).get("hasMore"):
            break

        off += size

    return out


def _kick_utc(f):
    if f.get("kickoffUtc"):
        return f["kickoffUtc"]

    d, t = f.get("matchDate"), f.get("matchTime")

    if not d or not t:
        return ""

    try:
        dt = datetime.fromisoformat(f"{d}T{t}:00")
        dt = dt.replace(tzinfo=_BERLIN if _BERLIN else timezone(timedelta(hours=2)))
        return dt.astimezone(timezone.utc).isoformat()
    except Exception:
        return ""


def _gscore(f, side):
    v = f.get(f"{side}TeamFtScore")

    if v in (None, ""):
        v = f.get(f"{side}TeamScore")

    try:
        return int(v)
    except Exception:
        return None


def _goal_fixtures(day):
    d = date.fromisoformat(day)
    params = {"from": d.isoformat(), "to": (d + timedelta(days=1)).isoformat()}

    try:
        rows = _gpages("/fixtures", {**params, "status": "SCHEDULED"})
    except NotFound:
        rows = _gpages("/fixtures", params)

    out = []

    for f in rows:
        if f.get("matchStatus") != "SCHEDULED":
            continue

        ko = _kick_utc(f)

        if not ko or ko[:10] != day:
            continue

        hn, an = f.get("homeTeamName") or "", f.get("awayTeamName") or ""
        _ID_BY_SLUG[_slug(hn)] = f.get("homeTeamId")
        _ID_BY_SLUG[_slug(an)] = f.get("awayTeamId")

        out.append({
            "id": f.get("id"), "status": "Scheduled", "kickoff_utc": ko,
            "home_team": hn, "away_team": an,
            "home_id": f.get("homeTeamId"), "away_id": f.get("awayTeamId"),
            "league_id": f.get("leagueId"), "league_name": f.get("leagueName") or "",
        })

    return {"data": out}


def _goal_team_id(slug):
    tid = _ID_BY_SLUG.get(slug)

    if tid:
        return tid

    rows = _gget("/teams", {"search": slug.replace("-", " "), "limit": 10}).get("data") or []
    best = [r for r in rows if _slug(r.get("name")) == slug] or rows

    if not best:
        raise NotFound(f"backup: team '{slug}' not found", 404)

    return best[0]["id"]


def _goal_results(slug):
    tid = _goal_team_id(slug)
    rows = _gget(f"/teams/{tid}/results", {"limit": 15}).get("data") or []
    out = []

    for m in rows:
        if m.get("matchStatus") not in GOAL_FIN:
            continue

        hs, as_ = _gscore(m, "home"), _gscore(m, "away")

        if hs is None or as_ is None:
            continue

        hn, an = m.get("homeTeamName") or "", m.get("awayTeamName") or ""
        out.append({
            "status": "FT", "date": m.get("matchDate") or "",
            "home_team": hn, "away_team": an,
            "home_slug": _slug(hn), "away_slug": _slug(an),
            "home_score": hs, "away_score": as_,
        })

    return {"results": out}


def _goal_standings(league_id):
    if str(league_id).isdigit():
        raise NotFound("backup: league id belongs to the other provider", 404)

    rows = _gget(f"/leagues/{league_id}/standings").get("data") or []
    data = []

    for r in rows:
        name = r.get("teamName") or ""
        _ID_BY_SLUG[_slug(name)] = r.get("teamId")
        data.append({"team": {"id": r.get("teamId"), "slug": _slug(name), "name": name}})

    return {"data": data}


def _goal_get(path):
    m = re.match(r"^/fixtures/date/(\d{4}-\d{2}-\d{2})$", path)
    if m:
        return _goal_fixtures(m.group(1))

    m = re.match(r"^/teams/slug/(.+)$", path)
    if m:
        return _goal_results(m.group(1))

    m = re.match(r"^/standings/(.+)$", path)
    if m:
        return _goal_standings(m.group(1))

    raise NotFound(f"backup does not support {path}", 404)


# =========================================================
# SPORTAPI.AI (main) WITH A MEMORY, BACKUP WHEN THE LIMIT IS REACHED
# =========================================================

_MEM = {}


def _fetch(path):
    key = os.getenv("SPORTAPI_KEY", "").strip()
    use_primary = bool(key) and _LIMIT["day"] != _utc_day() and os.getenv("FORCE_BACKUP") != "1"

    if use_primary:
        req = Request(
            BASE + path,
            headers={"X-Api-Key": key, "Accept": "application/json", "User-Agent": "SportyTips/1.0"},
        )

        try:
            with urlopen(req, timeout=20) as response:
                return json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            if exc.code != 429:
                raise NotFound(f"HTTP {exc.code}", exc.code)

            _LIMIT["day"] = _utc_day()
            print("ORACLE: main stats limit reached, switching to the backup provider", flush=True)

    return _goal_get(path)


def _get(path, ttl):
    hit = _MEM.get(path)

    if hit and time.time() - hit[0] < hit[1]:
        if hit[2] is None:
            raise NotFound("remembered: not found")
        return hit[2]

    try:
        data = _fetch(path)
    except LimitReached:
        raise
    except NotFound as exc:
        _MEM[path] = (time.time(), 86400 if exc.code == 404 else 900, None)
        raise

    if len(_MEM) > 4000:
        _MEM.clear()

    _MEM[path] = (time.time(), ttl, data)
    return data


# =========================================================
# NAMES
# =========================================================

def _tn(name):
    n = unicodedata.normalize("NFKD", str(name or "")).encode("ascii", "ignore").decode().lower()
    n = re.sub(r"[^a-z0-9 ]", " ", n)
    n = re.sub(r"\b(fc|cf|sc|afc|ac|as|fk|sk|club|de|the)\b", " ", n)
    return re.sub(r"\s+", " ", n).strip()


def _hit(query, name):
    """How well a typed team name matches a fixture's team name (0 to 1)."""
    q, n = _tn(query), _tn(name)

    if not q or not n:
        return 0.0

    if q == n:
        return 1.0

    if len(q) >= 4 and (q in n or n in q):
        return 0.9

    return SequenceMatcher(None, q, n).ratio()


# =========================================================
# FINDING THE MATCH
# =========================================================

def _find_fixture(q1, q2=None):
    today = datetime.now(WAT).date()

    for n in range(DAYS_AHEAD):
        day = (today + timedelta(days=n)).isoformat()

        try:
            rows = [
                f for f in _get(f"/fixtures/date/{day}", H1).get("data", [])
                if f.get("status") == "Scheduled"
            ]
        except LimitReached:
            raise
        except Exception:
            continue

        best = None

        for f in rows:
            h1, a1 = _hit(q1, f["home_team"]), _hit(q1, f["away_team"])

            if q2:
                h2, a2 = _hit(q2, f["home_team"]), _hit(q2, f["away_team"])
                s = max(min(h1, a2), min(a1, h2))
            else:
                s = max(h1, a1)

            if s < 0.75:
                continue

            if best is None or s > best[0] or (
                s == best[0] and f.get("kickoff_utc", "") < best[1].get("kickoff_utc", "")
            ):
                best = (s, f)

        if best:
            return best[1]

    return None


# =========================================================
# TEAM FORM (last 10 finished matches)
# =========================================================

def _slug_from_table(fx, team_id):
    try:
        rows = _get(f"/standings/{fx['league_id']}", H6).get("data", [])

        for r in rows:
            if r["team"]["id"] == team_id:
                return r["team"]["slug"]
    except LimitReached:
        raise
    except Exception:
        pass

    return None


def _results(slug):
    try:
        return _get(f"/teams/slug/{slug}", H6).get("results", [])
    except LimitReached:
        raise
    except Exception:
        return []


def _form(fx, side):
    tid, name = fx.get(f"{side}_id"), fx.get(f"{side}_team")

    slug = _slug(name)
    res = _results(slug)

    if not res:
        s2 = _slug_from_table(fx, tid)

        if s2:
            res = _results(s2)
            slug = s2 if res else None

    if not res:
        return None

    fin = [
        m for m in res
        if m.get("status") in FIN and m.get("home_score") is not None and m.get("away_score") is not None
    ]
    fin.sort(key=lambda m: m.get("date", ""), reverse=True)

    rows, used = [], []

    for m in fin[:FORM_N]:
        home = m.get("home_slug") == slug or m.get("home_team") == name
        away = m.get("away_slug") == slug or m.get("away_team") == name

        if not (home or away):
            continue

        gf, ga = (m["home_score"], m["away_score"]) if home else (m["away_score"], m["home_score"])
        rows.append((gf, ga, "H" if home else "A"))
        used.append(m)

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
        "n": n, "sc": sc, "co": co, "bt": bt, "o15c": o15, "o25c": o25, "o35c": o35,
        "scored": sc / n, "conceded": co / n, "btts": bt / n,
        "o15": o15 / n, "o25": o25 / n, "o35": o35 / n,
        "gf": sum(r[0] for r in rows) / n, "ga": sum(r[1] for r in rows) / n,
        "last5": "".join("W" if gf > ga else "D" if gf == ga else "L" for gf, ga, _ in rows[:5]),
        "all": wdl(rows),
        "H": wdl([r for r in rows if r[2] == "H"]),
        "A": wdl([r for r in rows if r[2] == "A"]),
        "slug": slug, "name": name, "fin": used,
    }


def _venue(form, v):
    r = form[v]
    return (r, True) if r["n"] >= 3 else (form["all"], False)


# =========================================================
# SHOTS, SHOTS ON TARGET, FOULS, TACKLES, YELLOW CARDS
# Finished matches never change, so each one is remembered for 30 days.
# =========================================================

STAT_KEYS = (
    ("shots", "Shots"),
    ("shots_on_target", "Shots on target"),
    ("fouls", "Fouls"),
    ("tackles", "Tackles"),
    ("yellow_cards", "Yellow cards"),
)


def _one_stat(name, slug, m):
    st = _get(f"/fixtures/{m['id']}/stats", D30)

    if not st.get("available"):
        return None

    home = m.get("home_slug") == slug or m.get("home_team") == name
    return st["data"]["home" if home else "away"]


def _extra_stats(h, a):
    if STATS_N <= 0:
        return None, None

    ex = ThreadPoolExecutor(max_workers=6)
    jobs = {"h": [], "a": []}

    for tag, form in (("h", h), ("a", a)):
        for m in form["fin"][:STATS_N]:
            jobs[tag].append(ex.submit(_one_stat, form["name"], form["slug"], m))

    wait(jobs["h"] + jobs["a"], timeout=25)
    ex.shutdown(wait=False, cancel_futures=True)

    def avg(futs):
        rows = []

        for fu in futs:
            if not fu.done():
                continue

            try:
                r = fu.result()
            except Exception:
                r = None

            if r:
                rows.append(r)

        if not rows:
            return None

        out = {"n": len(rows)}

        for k, _ in STAT_KEYS:
            vals = [r[k] for r in rows if isinstance(r.get(k), (int, float))]
            out[k] = round(sum(vals) / len(vals), 1) if vals else None

        return out

    return avg(jobs["h"]), avg(jobs["a"])


# =========================================================
# PREDICTIONS (same rules as BetOracle)
# =========================================================

LABELS = {
    "over15": "Over 1.5 Goals",
    "over25": "Over 2.5 Goals",
    "gg": "Both Teams To Score (GG)",
    "under35": "Under 3.5 Goals",
    "win_home": "{H} to win",
    "win_away": "{A} to win",
    "dc_1x": "{H} or Draw",
    "dc_x2": "Draw or {A}",
    "dc_12": "{H} or {A} (no draw)",
}


def _score(key, h, a):
    if key == "gg":
        est = ((h["scored"] + a["conceded"]) / 2) * ((a["scored"] + h["conceded"]) / 2)
        score = 0.5 * est + 0.5 * ((h["btts"] + a["btts"]) / 2)
        thr, ok = 0.55, min(h["btts"], a["btts"]) >= 0.5
    elif key == "over25":
        score = (h["o25"] + a["o25"]) / 2
        thr, ok = 0.60, min(h["o25"], a["o25"]) >= 0.5
    elif key == "over15":
        score = (h["o15"] + a["o15"]) / 2
        thr, ok = 0.80, min(h["o15"], a["o15"]) >= 0.7
    elif key == "under35":
        score = 1 - (h["o35"] + a["o35"]) / 2
        thr, ok = 0.75, max(h["o35"], a["o35"]) <= 0.35
    elif key == "dc_12":
        dh = h["all"]["d"] / max(h["all"]["n"], 1)
        da = a["all"]["d"] / max(a["all"]["n"], 1)
        score = 1 - (dh + da) / 2
        thr, ok = 0.75, max(dh, da) <= 0.35
    else:
        hr, _ = _venue(h, "H")
        ar, _ = _venue(a, "A")
        hn, an = max(hr["n"], 1), max(ar["n"], 1)

        if key == "win_home":
            score = 0.5 * hr["w"] / hn + 0.5 * ar["l"] / an
            thr, ok = 0.60, hr["w"] / hn >= 0.5
        elif key == "win_away":
            score = 0.5 * ar["w"] / an + 0.5 * hr["l"] / hn
            thr, ok = 0.60, ar["w"] / an >= 0.5
        elif key == "dc_1x":
            score = 0.5 * (hr["w"] + hr["d"]) / hn + 0.5 * (ar["d"] + ar["l"]) / an
            thr, ok = 0.80, (hr["w"] + hr["d"]) / hn >= 0.7
        else:  # dc_x2
            score = 0.5 * (ar["w"] + ar["d"]) / an + 0.5 * (hr["d"] + hr["l"]) / hn
            thr, ok = 0.80, (ar["w"] + ar["d"]) / an >= 0.7

    return {"key": key, "score": score, "margin": score - thr, "strong": ok and score >= thr}


def _basis(key, H, A, h, a):
    """One short line of numbers behind a pick (no long analysis)."""
    nh, na = h["n"], a["n"]
    hr, hv = _venue(h, "H")
    ar, av = _venue(a, "A")
    hw = "home" if hv else "overall"
    aw = "away" if av else "overall"

    if key == "gg":
        return f"Both teams scored: {H} {h['bt']}/{nh} \u00B7 {A} {a['bt']}/{na}"
    if key == "over25":
        return f"3+ goals: {H} {h['o25c']}/{nh} \u00B7 {A} {a['o25c']}/{na}"
    if key == "over15":
        return f"2+ goals: {H} {h['o15c']}/{nh} \u00B7 {A} {a['o15c']}/{na}"
    if key == "under35":
        return f"3 goals or fewer: {H} {nh - h['o35c']}/{nh} \u00B7 {A} {na - a['o35c']}/{na}"
    if key == "dc_12":
        return f"Draws: {H} {h['all']['d']}/{h['all']['n']} \u00B7 {A} {a['all']['d']}/{a['all']['n']}"
    if key == "win_home":
        return f"{H} won {hr['w']}/{hr['n']} ({hw}) \u00B7 {A} lost {ar['l']}/{ar['n']} ({aw})"
    if key == "win_away":
        return f"{A} won {ar['w']}/{ar['n']} ({aw}) \u00B7 {H} lost {hr['l']}/{hr['n']} ({hw})"
    if key == "dc_1x":
        return f"{H} unbeaten {hr['w'] + hr['d']}/{hr['n']} ({hw}) \u00B7 {A} did not win {ar['d'] + ar['l']}/{ar['n']} ({aw})"

    return f"{A} unbeaten {ar['w'] + ar['d']}/{ar['n']} ({aw}) \u00B7 {H} did not win {hr['d'] + hr['l']}/{hr['n']} ({hw})"


# =========================================================
# TABLE AND HEAD TO HEAD
# =========================================================

def _table_line(fx, H, A):
    try:
        rows = _get(f"/standings/{fx['league_id']}", H6).get("data", [])
    except LimitReached:
        raise
    except Exception:
        return ""

    out = []

    for tid, name in ((fx["home_id"], H), (fx["away_id"], A)):
        r = next((r for r in rows if (r.get("team") or {}).get("id") == tid), None)

        if r and r.get("position") is not None:
            out.append(
                f"{name} #{r['position']} ({r.get('won', '?')}W {r.get('draw', '?')}D {r.get('lost', '?')}L, "
                f"goals {r.get('goals_for', '?')}-{r.get('goals_against', '?')})"
            )

    return " | ".join(out)


def _h2h_lines(fx):
    try:
        rows = _get(f"/fixtures/h2h/{fx['home_id']}/{fx['away_id']}", D7).get("data", [])[:5]
    except LimitReached:
        raise
    except Exception:
        return []

    return [
        f"{m['home_team']} {m['home_score']}-{m['away_score']} {m['away_team']} ({str(m.get('date', ''))[:10]})"
        for m in rows
        if m.get("home_score") is not None
    ]


# =========================================================
# BUILD THE ANSWER
# =========================================================

def _kick(fx):
    try:
        dt = datetime.fromisoformat(str(fx.get("kickoff_utc", "")).replace("Z", "+00:00"))

        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)

        return dt.astimezone(WAT).strftime("%a %d %b, %I:%M %p").replace(" 0", " ")
    except Exception:
        return ""


def _pair(label, hv, av, H, A, suffix=""):
    return f"\u2022 {label}: {H} {hv}{suffix} \u00B7 {A} {av}{suffix}"


def predict(fx):
    H, A = fx["home_team"], fx["away_team"]

    h, a = _form(fx, "home"), _form(fx, "away")

    if not h or not a:
        missing = H if not h else A
        return (
            f"{E_CRYSTAL} {H} vs {A} found, but I don't have enough recent results for {missing} "
            f"to show reliable stats."
        )

    nh, na = h["n"], a["n"]
    hs, as_ = _extra_stats(h, a)

    lines = [f"**{E_CRYSTAL} {H} vs {A}**"]
    lines.append(" \u00B7 ".join(x for x in (fx.get("league_name", ""), _kick(fx)) if x))
    lines.append("")
    lines.append(f"{E_CHART} **Stats** (last {nh} matches)" if nh == na else f"{E_CHART} **Stats** (recent matches)")

    lines.append(_pair("Goals scored per game", f"{h['gf']:.1f}", f"{a['gf']:.1f}", H, A))
    lines.append(_pair("Goals conceded per game", f"{h['ga']:.1f}", f"{a['ga']:.1f}", H, A))
    lines.append(_pair("Scored in", f"{h['sc']}/{nh}", f"{a['sc']}/{na}", H, A))
    lines.append(_pair("Conceded in", f"{h['co']}/{nh}", f"{a['co']}/{na}", H, A))
    lines.append(_pair("Both teams scored", f"{h['bt']}/{nh}", f"{a['bt']}/{na}", H, A))
    lines.append(_pair("Over 1.5 goals", f"{h['o15c']}/{nh}", f"{a['o15c']}/{na}", H, A))
    lines.append(_pair("Over 2.5 goals", f"{h['o25c']}/{nh}", f"{a['o25c']}/{na}", H, A))
    lines.append(_pair("Over 3.5 goals", f"{h['o35c']}/{nh}", f"{a['o35c']}/{na}", H, A))
    lines.append(_pair("Last 5 (latest first)", h["last5"], a["last5"], H, A))

    hr, hv = _venue(h, "H")
    ar, av = _venue(a, "A")
    lines.append(
        f"\u2022 Record: {H} {'at home' if hv else 'overall'} W{hr['w']} D{hr['d']} L{hr['l']} \u00B7 "
        f"{A} {'away' if av else 'overall'} W{ar['w']} D{ar['d']} L{ar['l']}"
    )

    if hs or as_:
        n_used = max((x or {}).get("n", 0) for x in (hs, as_))

        for k, label in STAT_KEYS:
            hv_, av_ = (hs or {}).get(k), (as_ or {}).get(k)

            if hv_ is None and av_ is None:
                continue

            lines.append(_pair(f"{label} per game", "-" if hv_ is None else hv_, "-" if av_ is None else av_, H, A))

        lines.append(f"  (shots, fouls, tackles and cards: average of the last {n_used} matches)")

    table = _table_line(fx, H, A)

    if table:
        lines.append(f"\u2022 Table: {table}")

    for row in _h2h_lines(fx)[:3]:
        lines.append(f"\u2022 Head to head: {row}")

    cands = [_score(k, h, a) for k in LABELS]
    cands.sort(key=lambda c: -c["margin"])

    picks = [c for c in cands if c["strong"]][:4]
    lean = False

    if not picks:
        picks, lean = cands[:2], True

    lines.append("")
    lines.append(
        f"{E_TARGET} **Closest leans** (none passed the strong-pick checks)" if lean
        else f"{E_TARGET} **Picks**"
    )

    for i, c in enumerate(picks, 1):
        label = LABELS[c["key"]].format(H=H, A=A)
        pct = min(round(c["score"] * 100), 99)
        lines.append("")
        lines.append(f"**{i}. {label}** \u2014 stats score {pct}%")
        lines.append(f"> {_basis(c['key'], H, A, h, a)}")

    lines.append("")
    lines.append("Based on recent form, not a guarantee. Please bet responsibly.")

    return "\n".join(lines)


# =========================================================
# DOES THIS MESSAGE ASK FOR STATS / A PREDICTION? (app.py calls this)
# =========================================================

_TRIGGER = re.compile(
    r"\b(predict\w*|stats?|statistics|analy[sz]e\w*|analysis|preview|h2h|head to head|form|who will win|chances?)\b",
    re.I,
)

# ticket requests belong to SportyTips' own ticket builder
_TICKETISH = re.compile(
    r"\b(tickets?|slips?|acca|accumulator|code|odds?|legs?|picks?|bankers?|matches|games|straight|daily|today'?s|tomorrow'?s)\b|\d",
    re.I,
)

_FILLER = re.compile(
    r"\b(please|pls|give|me|show|the|match|game|fixture|between|for|on|of|about|next|upcoming|can|you|what|is|are|how|will|win|who|does|do|look|like|to|a)\b",
    re.I,
)


def _extract_teams(text):
    s = _TRIGGER.sub(" ", text)
    parts = re.split(r"\s+(?:vs\.?|v\.?|versus|against|and|x)\s+", s.strip(), flags=re.I)
    parts = [re.sub(r"\s+", " ", _FILLER.sub(" ", p)).strip(" .,-?!") for p in parts]
    parts = [p for p in parts if p]

    if len(parts) == 2:
        return parts[0], parts[1]

    if len(parts) == 1 and len(parts[0]) >= 3:
        return parts[0], None

    return None


LIMIT_TEXT = (
    "Both stats providers have reached their daily limit. "
    "It resets at 00:00 UTC. Please try again later."
)


def try_handle(text):
    """Returns the answer text, or None if this is not a stats / prediction request."""
    t = str(text or "").strip()

    if not t or not _TRIGGER.search(t) or _TICKETISH.search(t):
        return None

    teams = _extract_teams(t)

    if not teams:
        return None

    q1, q2 = teams

    try:
        fx = _find_fixture(q1, q2)
    except LimitReached:
        return LIMIT_TEXT
    except Exception as exc:
        print(f"oracle_engine find error: {type(exc).__name__}: {exc}")
        return None if q2 is None else "I could not reach the stats provider right now. Please try again in a moment."

    if fx is None:
        if q2 is None:
            return None  # not a team name: let SportyTips handle the message as usual

        return (
            f"I could not find {q1} vs {q2} in the next {DAYS_AHEAD} days. "
            f"Check the spelling, or try just one team name."
        )

    try:
        return predict(fx)
    except LimitReached:
        return LIMIT_TEXT
    except Exception as exc:
        print(f"oracle_engine predict error: {type(exc).__name__}: {exc}")
        return "I could not build that right now. Please try again in a moment."
