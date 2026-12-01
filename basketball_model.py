"""Basketball predictions from recent final scores (SportAPI), compared with SportyBet's real odds.

What it uses (all real data, nothing invented):
  - each team's last 10 finished games: points scored and points allowed (SportAPI)
  - SportyBet's real market board for the match: totals, winner and handicap, all INCLUDING overtime
    (every line SportyBet lists is looked at, so safer alternative lines are found, not only the main 50/50 line)

The method, in plain words:
  projected home points = average of (home points scored, away points allowed)
  projected away points = average of (away points scored, home points allowed)
  projected total / margin -> a normal-curve chance for each real SportyBet line
  that chance is pulled 15% towards 50% (the model is simple, so it is never allowed to be over-sure)

A selection is only returned when ALL of these hold:
  - model chance >= 68%                      (BB_MIN_P)
  - odds between 1.20 and 1.55               (BB_MIN_ODDS / BB_MAX_ODDS): a higher price means a lower chance
  - the model chance is not below SportyBet's implied chance (no negative edge)
Of the selections that pass, the MOST LIKELY one is chosen for each market family, not the highest-priced one.
Confidence = model chance x data coverage (games used / 10). If a team has fewer than 6 finished games,
the match is skipped: no data, no prediction.

Not in the model: injuries, lineups, rest days, home-court boost. The API's final scores are assumed to
include overtime, which is why only the "incl. overtime" markets are judged.
"""
import math
import os
import re
import statistics
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor, wait

import sportapi
from market_catalogue import classify, line_param

N_GAMES = 10
MIN_GAMES = 6
MIN_P = float(os.getenv("BB_MIN_P", "0.68"))          # model chance must be at least this (after the safety shrink)
MIN_EDGE = 0.0                                        # model chance must not be below SportyBet's implied chance
MIN_ODDS = float(os.getenv("BB_MIN_ODDS", "1.20"))    # no pick below this price
MAX_ODDS = float(os.getenv("BB_MAX_ODDS", "1.55"))    # no pick above this price: higher price = lower chance
RELAX_ODDS = 0.25                                     # "risky" lets the ceiling rise by this much
SHRINK = 0.85                                         # how much of the model's lean over 50% is trusted
SD_TOTAL_FLOOR = 8.0
SD_MARGIN_FLOOR = 7.0
DISCLAIMER = ("Based on final scores only (no injuries, lineups or rest days). "
              "Chances are pulled towards 50% for safety. "
              "Confidence = model chance x games of data used / 10.")


def _phi(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def _shrink(p):
    """The model is simple, so only part of its lean away from 50% is trusted."""
    return 0.5 + (p - 0.5) * SHRINK


def _norm(s):
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


FILLER = {"bc", "bk", "sk", "fc", "kk", "bbc", "basket", "basketball", "basketbol", "basketbal", "baloncesto", "basquet",
          "club", "team", "the", "de", "ud", "cb", "ca", "sad", "bb", "bsk", "kb"}


def _tokens(s):
    return {w for w in re.sub(r"[^a-z0-9 ]", " ", str(s or "").lower()).split() if w and w not in FILLER}


def _same(a, b):
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return False
    # a women's / youth side is never the men's side
    for tag in ("women", "w", "u18", "u19", "u20", "u21", "u23", "ii", "2"):
        if (tag in ta) != (tag in tb):
            return False
    if ta <= tb or tb <= ta:
        return True
    # soft word match: "Konya" ~ "Konyaspor" (one word starts with the other, 4+ letters)
    soft = sum(1 for x in ta if any(x == y or (len(x) >= 4 and len(y) >= 4 and (x.startswith(y) or y.startswith(x))) for y in tb))
    if soft == min(len(ta), len(tb)) or soft / max(len(ta), len(tb)) >= 0.6:
        return True
    from difflib import SequenceMatcher
    return SequenceMatcher(None, "".join(sorted(ta)), "".join(sorted(tb))).ratio() >= 0.8


def _ts(raw):
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


# ------------------------------------------------------------------
# data: SportAPI games and each team's recent results
# ------------------------------------------------------------------

def find_games(evs, report=None):
    """SportyBet event_id -> (home_team_id, away_team_id) on SportAPI, matched by kickoff time and team names."""
    dates = sorted({datetime.fromtimestamp(e["ms"] / 1000, timezone.utc).date().isoformat() for e in evs})
    games = []
    for d in dates:
        try:
            rows = sportapi.get(f"/basketball/games/date/{d}", sportapi.H1).get("data", [])
            games += [g for g in rows if g.get("status") == "NS"]
        except Exception as e:
            print("BASKETBALL GAMES ERROR:", d, type(e).__name__, e, flush=True)
            if report is not None:
                report.setdefault("errors", []).append(f"games {d}: {type(e).__name__}: {str(e)[:80]}")
    if report is not None:
        report["games_loaded"] = len(games)
    mapping, unmatched = {}, []
    for e in evs:
        found, swapped = None, False
        for g in games:
            ts = _ts(g.get("start"))
            if ts is None:
                continue
            gap = abs(ts * 1000 - e["ms"])
            hs, as_ = _same(e["home"], g["home"]["name"]), _same(e["away"], g["away"]["name"])
            if (gap <= 60 * 60 * 1000 and hs and as_) or (gap <= 15 * 60 * 1000 and (hs or as_)):
                found = g
                break
            hs2, as2 = _same(e["home"], g["away"]["name"]), _same(e["away"], g["home"]["name"])
            if gap <= 60 * 60 * 1000 and hs2 and as2:        # same game, teams listed the other way round
                found, swapped = g, True
                break
        if found:
            mapping[e["event_id"]] = ((found["away"]["id"], found["home"]["id"]) if swapped
                                      else (found["home"]["id"], found["away"]["id"]))
        else:
            unmatched.append(f"{e['home']} v {e['away']}")
            if report is not None:
                # nearest game in the stats provider by kickoff time: shows a spelling difference vs a missing game
                best = None
                for g in games:
                    ts = _ts(g.get("start"))
                    if ts is None:
                        continue
                    gap = abs(ts * 1000 - e["ms"]) / 60000
                    if gap <= 120 and (best is None or gap < best[0]):
                        best = (gap, g)
                if best:
                    g = best[1]
                    report.setdefault("near", []).append(
                        f"{e['home']} v {e['away']} <-> {g['home']['name']} v {g['away']['name']} ({best[0]:.0f} min apart)")
                else:
                    report.setdefault("near", []).append(
                        f"{e['home']} v {e['away']} <-> nothing within 2 hours of its kickoff")
    if report is not None:
        report["matched"] = len(mapping)
        report["unmatched"] = unmatched
    return mapping


STATUS_SEEN = {}      # team id -> Counter of the statuses the API returned (explains "0 games")
NOT_FINISHED = ("ns", "scheduled", "not started", "live", "inprogress", "in progress", "postponed", "canceled",
                "cancelled", "suspended", "interrupted", "abandoned", "delayed")


def _finished(g):
    """A game counts when the API says it is finished, or when it is in the past with both scores filled in."""
    if g.get("status") in sportapi.FIN:
        return True
    if str(g.get("status") or "").strip().lower() in NOT_FINISHED:
        return False
    ts = _ts(g.get("start"))
    return bool(ts and ts < time.time() and (g.get("home") or {}).get("score") is not None
                and (g.get("away") or {}).get("score") is not None)


def team_games(tid):
    data = sportapi.get(f"/basketball/teams/{tid}/games?limit=30", sportapi.H6).get("data", [])
    STATUS_SEEN[tid] = Counter(str(g.get("status")) for g in data)
    rows = []
    for g in data:
        if not _finished(g):
            continue
        hs, as_ = (g.get("home") or {}).get("score"), (g.get("away") or {}).get("score")
        if hs is None or as_ is None:
            continue
        home = g["home"]["id"] == tid
        pf, pa = (hs, as_) if home else (as_, hs)
        rows.append({"date": str(g.get("start") or ""), "pf": pf, "pa": pa})
    rows.sort(key=lambda r: r["date"], reverse=True)
    return rows[:N_GAMES]


def status_text(tid):
    c = STATUS_SEEN.get(tid)
    return ", ".join(f"{k} x{v}" for k, v in c.most_common(4)) if c else "no games returned"


HISTORY_DAYS = 45
_IDX = {"t": 0.0, "data": None, "complete": False}


def build_index(report=None, days=HISTORY_DAYS, budget=45):
    """team_id -> that team's finished games from the last `days` days, read from the per-date game lists.
    One request per day covers every team at once, and past days never change, so they are cached for a week.
    (The per-team 'games' endpoint returns UPCOMING games for teams that are in season, so it cannot be used alone.)"""
    now = time.time()
    if _IDX["data"] is not None and _IDX["complete"] and now - _IDX["t"] < 3600:
        if report is not None:
            report["history_days"] = f"{days}/{days}"
            report["history_games"] = sum(len(v) for v in _IDX["data"].values()) // 2
        return _IDX["data"]
    # an incomplete index is never reused: days that already loaded come back from the cache instantly,
    # so trying again only fetches the days that are still missing
    today = datetime.now(timezone.utc).date()
    dates = [today - timedelta(days=i) for i in range(1, days + 1)]

    def load(d):
        ttl = sportapi.H1 if (today - d).days <= 2 else sportapi.D7
        return sportapi.get(f"/basketball/games/date/{d.isoformat()}", ttl).get("data", [])

    pool = ThreadPoolExecutor(max_workers=8)
    futs = [pool.submit(load, d) for d in dates]
    wait(futs, timeout=budget)
    pool.shutdown(wait=False, cancel_futures=True)
    idx, loaded, errors, total = {}, 0, [], 0
    for fu in futs:
        if not fu.done():
            continue
        try:
            rows = fu.result()
        except Exception as e:
            errors.append(f"{type(e).__name__}: {str(e)[:70]}")
            continue
        loaded += 1
        for g in rows:
            hs, as_ = (g.get("home") or {}).get("score"), (g.get("away") or {}).get("score")
            if not _finished(g) or hs is None or as_ is None:
                continue
            total += 1
            start = str(g.get("start") or "")
            idx.setdefault(g["home"]["id"], []).append({"date": start, "pf": hs, "pa": as_})
            idx.setdefault(g["away"]["id"], []).append({"date": start, "pf": as_, "pa": hs})
    for rows in idx.values():
        rows.sort(key=lambda r: r["date"], reverse=True)
    _IDX.update(t=now, data=idx, complete=(loaded == days))
    if report is not None:
        report["history_days"] = f"{loaded}/{days}"
        report["history_games"] = total
        if errors:
            report.setdefault("failed", []).extend(errors[:2])
    return idx


def projection(h_rows, a_rows, h_name, a_name):
    n = min(len(h_rows), len(a_rows))
    if n < MIN_GAMES:
        return None
    mean = lambda rows, k: sum(r[k] for r in rows) / len(rows)
    h_pf, h_pa, a_pf, a_pa = mean(h_rows, "pf"), mean(h_rows, "pa"), mean(a_rows, "pf"), mean(a_rows, "pa")
    mu_h, mu_a = (h_pf + a_pa) / 2, (a_pf + h_pa) / 2
    totals = [r["pf"] + r["pa"] for r in h_rows + a_rows]
    margins = [r["pf"] - r["pa"] for r in h_rows + a_rows]
    return {
        "n": n, "h_name": h_name, "a_name": a_name,
        "h_pf": h_pf, "h_pa": h_pa, "a_pf": a_pf, "a_pa": a_pa,
        "mu_total": mu_h + mu_a, "mu_margin": mu_h - mu_a,
        "sd_total": max(statistics.pstdev(totals), SD_TOTAL_FLOOR),
        "sd_margin": max(statistics.pstdev(margins), SD_MARGIN_FLOOR),
    }


def project_events(evs, budget=40, report=None):
    """event_id -> projection, only for matches where both teams have enough finished games.
    If a report dict is given it is filled with counts that explain every match that was left out."""
    mapping = find_games(evs, report)
    ids = sorted({t for pair in mapping.values() for t in pair})
    idx = build_index(report)
    rows = {t: list(idx.get(t, []))[:N_GAMES] for t in ids}

    # a team still short of games: also ask its own endpoint (it helps for teams that are out of season)
    need = [t for t in ids if len(rows[t]) < MIN_GAMES]
    slow, failed = 0, []
    if need:
        pool = ThreadPoolExecutor(max_workers=8)
        futs = {pool.submit(team_games, t): t for t in need}
        wait(list(futs), timeout=budget)
        pool.shutdown(wait=False, cancel_futures=True)
        for fu, t in futs.items():
            if not fu.done():
                slow += 1
                continue
            try:
                have = {(r["date"][:10], r["pf"], r["pa"]) for r in rows[t]}
                rows[t] += [r for r in fu.result() if (r["date"][:10], r["pf"], r["pa"]) not in have]
                rows[t].sort(key=lambda r: r["date"], reverse=True)
                rows[t] = rows[t][:N_GAMES]
            except Exception as e:
                failed.append(f"{type(e).__name__}: {str(e)[:70]}")
                print("BASKETBALL TEAM ERROR:", t, type(e).__name__, e, flush=True)

    out, short = {}, []
    for e in evs:
        pair = mapping.get(e["event_id"])
        if not pair:
            continue
        p = projection(rows[pair[0]], rows[pair[1]], e["home"], e["away"])
        if p:
            out[e["event_id"]] = p
        else:
            short.append(f"{e['home']} v {e['away']} ({len(rows[pair[0]])}/{len(rows[pair[1]])} games; "
                         f"own endpoint returned: {status_text(pair[0])})")
    if report is not None:
        report["slow"] = slow
        report.setdefault("failed", []).extend(failed)
        report["short"] = short
    return out


# ------------------------------------------------------------------
# chances (each one pulled towards 50% by SHRINK)
# ------------------------------------------------------------------

def p_total(proj, line, side):
    p_over = 1 - _phi((line - proj["mu_total"]) / proj["sd_total"])
    return _shrink(p_over if side == "over" else 1 - p_over)


def p_winner(proj, side):
    p_home = _phi(proj["mu_margin"] / proj["sd_margin"])
    return _shrink(p_home if side == "home" else 1 - p_home)


def p_handicap(proj, side, h):
    m = proj["mu_margin"] if side == "home" else -proj["mu_margin"]
    return _shrink(_phi((m + h) / proj["sd_margin"]))


def confidence(proj, p):
    return round(100 * p * min(1.0, proj["n"] / N_GAMES))


def _lead(proj):
    return (f"{proj['h_name']} average {proj['h_pf']:.0f} scored / {proj['h_pa']:.0f} allowed, "
            f"{proj['a_name']} {proj['a_pf']:.0f} / {proj['a_pa']:.0f} over their last {proj['n']} games.")


def note_total(proj, side, line, p, odds=None):
    imp = f" vs SportyBet's implied {1 / odds:.0%}" if odds else ""
    return (f"{_lead(proj)} Projected total {proj['mu_total']:.1f} (give or take {proj['sd_total']:.0f}). "
            f"Model chance of {side} {line:g}: {p:.0%}{imp}. Confidence {confidence(proj, p)}%. {DISCLAIMER}")


# ------------------------------------------------------------------
# real SportyBet board -> candidates
# ------------------------------------------------------------------

def candidates_for_event(ev, proj, markets, relaxed=False):
    """Every line on the board is judged. Only likely, low-priced selections are kept."""
    min_p = MIN_P - 0.05 if relaxed else MIN_P
    min_edge = -0.03 if relaxed else MIN_EDGE
    max_odds = MAX_ODDS + (RELAX_ODDS if relaxed else 0)
    out = []
    for m in markets:
        if m.get("status") not in (None, 0):
            continue
        outs = m.get("outcomes") or []
        labels = [str(o.get("desc") or "").strip().lower() for o in outs]
        c = classify("basketball", m.get("desc"), ev["home"], ev["away"], [o.get("id") for o in outs])
        if c["player_market"] or c["combined"] or c["period"] != "full" or c["scope"] != "match" or c["includes_ot"] is not True:
            continue
        spec = m.get("specifier") or ""
        sd = line_param(spec)
        for o, lab in zip(outs, labels):
            if o.get("isActive") in (False, 0):
                continue
            try:
                odds = float(o["odds"])
            except Exception:
                continue
            if odds < MIN_ODDS or odds > max_odds:      # price check first: saves the maths for prices we never use
                continue
            fam = p = None
            if isinstance(sd.get("total"), float) and (lab.startswith("over") or lab.startswith("under")):
                side = "over" if lab.startswith("over") else "under"
                fam, p = "total", p_total(proj, sd["total"], side)
                why = note_total(proj, side, sd["total"], p, odds)
            elif c["kind"] == "winner" and set(labels) == {"home", "away"}:
                fam, p = "winner", p_winner(proj, lab)
                team = proj["h_name"] if lab == "home" else proj["a_name"]
                why = (f"{_lead(proj)} Projected margin {proj['mu_margin']:+.1f} for {proj['h_name']}. "
                       f"Model chance {team} win (incl. overtime): {p:.0%} vs SportyBet's implied {1 / odds:.0%}. "
                       f"Confidence {confidence(proj, p)}%. {DISCLAIMER}")
            elif c["kind"] == "handicap" and lab.startswith(("home", "away")):
                mm = re.search(r"\(([+-]?\d+(?:\.\d+)?)\)", lab)
                if not mm:
                    continue
                side, h = ("home" if lab.startswith("home") else "away"), float(mm.group(1))
                fam, p = "handicap", p_handicap(proj, side, h)
                team = proj["h_name"] if side == "home" else proj["a_name"]
                why = (f"{_lead(proj)} Projected margin {proj['mu_margin']:+.1f} for {proj['h_name']}. "
                       f"Model chance {team} cover {h:+g} (incl. overtime): {p:.0%} vs SportyBet's implied {1 / odds:.0%}. "
                       f"Confidence {confidence(proj, p)}%. {DISCLAIMER}")
            if fam is None or p < min_p or p - 1 / odds < min_edge:
                continue
            out.append({
                "family": fam, "p": p, "odds": odds, "ev": p * odds - 1,
                "leg": {
                    "home": ev["home"], "away": ev["away"],
                    "kickoff": datetime.fromtimestamp(ev["ms"] / 1000, timezone.utc).isoformat(),
                    "sport": "basketball", "model_p": round(p, 4),
                    "ref": f'{ev["event_id"]}|{m.get("id")}|{spec}|{o.get("id")}',
                    "market": str(m.get("desc") or ""), "pick": str(o.get("desc") or ""),
                    "show": f'{m.get("desc")}: {o.get("desc")}', "odds": odds, "reason": why,
                    "league": ev.get("league", ""), "country": ev.get("country", ""), "tournament": ev.get("tournament", ""),
                },
            })
    return out


def best_per_family(cands):
    """The MOST LIKELY candidate for each family of one match (ties go to the lower price).
    This used to pick the highest expected value, which favours big prices around 2.00 and low chances."""
    best = {}
    for c in cands:
        cur = best.get(c["family"])
        if cur is None or (c["p"], -c["odds"]) > (cur["p"], -cur["odds"]):
            best[c["family"]] = c
    return best
