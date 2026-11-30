"""Football predictions for shots, shots on target, fouls, tackles and yellow cards.

Data (real, from SportAPI via sportapi.team_history): each team's last 6 finished matches, with that match's
statistic FOR the team and AGAINST it. SportyBet's real board supplies the lines and odds.

Method, in plain words (for one statistic):
  projected home figure = average of (home team's average FOR, away team's average AGAINST)
  projected away figure = average of (away team's average FOR, home team's average AGAINST)
  match total = home + away
  chance of Over/Under a real SportyBet line: Poisson for small figures (under 8), normal curve otherwise,
  with spread taken from the teams' recent matches (never smaller than a count's natural spread).
A selection is only returned when
  model chance >= 60%  AND  odds >= 1.20  AND  model chance beats SportyBet's implied chance by 2 points.
Confidence = model chance x data coverage (matches with stats / 6). Fewer than 4 usable matches for either
team: no prediction.

Yellow cards: the data counts yellow cards only. SportyBet's "Bookings" markets also count a red card as
2 cards, so the figure can run a little low. Not in the model: lineups, injuries, referee, weather.
Only full-match totals (match, home team, away team) are judged. Half-time markets are not, because the
data has no half-time split.
"""
import math
import statistics
from concurrent.futures import ThreadPoolExecutor, wait

import sportapi
from market_catalogue import classify, line_param

N_MATCHES = 6
MIN_ROWS = 4
MIN_P = 0.60
MIN_EDGE = 0.02
MIN_ODDS = 1.20

# SportyBet statistic -> key in the stats API
API_KEY = {"shots": "shots", "shots_on_target": "shots_on_target", "fouls": "fouls",
           "tackles": "tackles", "bookings": "yellow_cards"}
LABEL = {"shots": "shots", "shots_on_target": "shots on target", "fouls": "fouls",
         "tackles": "tackles", "bookings": "yellow cards"}
DISCLAIMER = ("Based on each team's last matches' statistics only (no lineups, injuries or referee). "
              "Confidence = model chance x matches of data used / 6.")


def _phi(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def _poisson_cdf(k, mu):
    if k < 0:
        return 0.0
    term = math.exp(-mu)
    total = term
    for i in range(1, int(k) + 1):
        term *= mu / i
        total += term
    return min(total, 1.0)


# ------------------------------------------------------------------
# data
# ------------------------------------------------------------------

def load_histories(pairs, budget=45):
    """pairs = [(sportybet_event, sportapi_fixture)].
    Returns (histories, problems): histories = {team_id: history} for teams that loaded;
    problems = {"timeout": [team names still loading], "errors": ["Team: reason", ...]}.
    Teams still loading keep loading in the background and are remembered, so asking again is faster."""
    jobs, names = {}, {}
    for _, fx in pairs:
        jobs.setdefault(fx["home_id"], fx["league_id"])
        jobs.setdefault(fx["away_id"], fx["league_id"])
        names[fx["home_id"]] = fx.get("home_team") or str(fx["home_id"])
        names[fx["away_id"]] = fx.get("away_team") or str(fx["away_id"])
    pool = ThreadPoolExecutor(max_workers=8)
    futs = {pool.submit(sportapi.team_history, tid, lg, N_MATCHES): tid for tid, lg in jobs.items()}
    wait(list(futs), timeout=budget)
    pool.shutdown(wait=False, cancel_futures=True)
    out, problems = {}, {"timeout": [], "errors": []}
    for fu, tid in futs.items():
        if not fu.done():
            problems["timeout"].append(names[tid])
            continue
        try:
            out[tid] = fu.result()
        except Exception as e:
            problems["errors"].append(f"{names[tid]}: {type(e).__name__}: {str(e)[:90]}")
            print("FOOTBALL HISTORY ERROR:", tid, type(e).__name__, e, flush=True)
    return out, problems


def usable_history(h):
    return bool(h) and len(h.get("matches") or []) >= MIN_ROWS


def explain(problems, loaded, asked):
    """One short paragraph saying why match statistics are missing."""
    bits = []
    if problems["timeout"]:
        bits.append(f"{len(problems['timeout'])} of {asked} teams were still loading (the stats server is slow). "
                    f"Ask again in a minute: what finished is remembered, so it will be faster.")
    if problems["errors"]:
        errs = problems["errors"]
        text = " ".join(errs).lower()
        if "limit" in text:
            bits.append("The stats API says its daily request limit is reached. It resets at 00:00 UTC.")
        bits.append(f"{len(errs)} team(s) failed. First reasons: " + " | ".join(errs[:3]))
    if not bits:
        bits.append("The stats API returned no per-match statistics for these teams (it only has them for some leagues).")
    return " ".join(bits)


def _series(hist, key, which):
    return [r[f"{key}_{which}"] for r in (hist.get("matches") or []) if r.get(f"{key}_{which}") is not None]


def projection(h_hist, a_hist, stat, scope):
    key = API_KEY[stat]
    hf, hg = _series(h_hist, key, "for"), _series(h_hist, key, "against")
    af, ag = _series(a_hist, key, "for"), _series(a_hist, key, "against")
    n = min(len(hf), len(hg), len(af), len(ag))
    if n < MIN_ROWS:
        return None
    mean = lambda x: sum(x) / len(x)
    mu_h, mu_a = (mean(hf) + mean(ag)) / 2, (mean(af) + mean(hg)) / 2
    if scope == "home":
        mu, vals = mu_h, hf + ag
    elif scope == "away":
        mu, vals = mu_a, af + hg
    else:
        mu = mu_h + mu_a
        vals = [f + g for f, g in zip(hf, hg)] + [f + g for f, g in zip(af, ag)]
    sd = max(statistics.pstdev(vals) if len(vals) > 1 else 0.0, math.sqrt(max(mu, 0.1)))
    return {"stat": stat, "scope": scope, "n": n, "mu": mu, "sd": sd,
            "h_for": mean(hf), "h_against": mean(hg), "a_for": mean(af), "a_against": mean(ag),
            "h_name": h_hist.get("team", "Home"), "a_name": a_hist.get("team", "Away")}


def p_over(proj, line):
    """Chance the figure ends above a .5 line."""
    if proj["mu"] < 8:
        return 1 - _poisson_cdf(math.floor(line), proj["mu"])
    return 1 - _phi((line - proj["mu"]) / proj["sd"])


def confidence(proj, p):
    return round(100 * p * min(1.0, proj["n"] / N_MATCHES))


def note(proj, side, line, p, odds=None):
    lab = LABEL[proj["stat"]]
    who = {"match": "match total", "home": f"{proj['h_name']} figure", "away": f"{proj['a_name']} figure"}[proj["scope"]]
    imp = f" vs SportyBet's implied {1 / odds:.0%}" if odds else ""
    extra = (" Counts yellow cards only; SportyBet also counts a red card as 2, so this can run a little low."
             if proj["stat"] == "bookings" else "")
    return (f"{proj['h_name']} average {proj['h_for']:.1f} {lab} for / {proj['h_against']:.1f} against, "
            f"{proj['a_name']} {proj['a_for']:.1f} / {proj['a_against']:.1f} over their last {proj['n']} matches. "
            f"Projected {who}: {proj['mu']:.1f} {lab}. Model chance of {side} {line:g}: {p:.0%}{imp}. "
            f"Confidence {confidence(proj, p)}%.{extra} {DISCLAIMER}")


# ------------------------------------------------------------------
# real SportyBet board -> candidates
# ------------------------------------------------------------------

def candidates_for_event(ev, h_hist, a_hist, markets, stats_wanted, relaxed=False, diag=None):
    min_p = MIN_P - 0.05 if relaxed else MIN_P
    min_edge = -0.02 if relaxed else MIN_EDGE
    cache, out = {}, []
    for m in markets:
        if m.get("status") not in (None, 0):
            continue
        outs = m.get("outcomes") or []
        labels = [str(o.get("desc") or "").strip().lower() for o in outs]
        if not (any(x.startswith("over") for x in labels) and any(x.startswith("under") for x in labels)):
            continue
        spec = m.get("specifier") or ""
        sd = line_param(spec)
        line = sd.get("total")
        if not isinstance(line, float) or abs(line - round(line)) < 1e-9:
            continue
        c = classify("football", m.get("desc"), ev["home"], ev["away"], [o.get("id") for o in outs])
        if c["player_market"] or c["combined"] or c["period"] != "full" or c["scope"] not in ("match", "home", "away"):
            continue
        if c["stat"] not in API_KEY or c["stat"] not in stats_wanted:
            continue
        k = (c["stat"], c["scope"])
        if k not in cache:
            cache[k] = projection(h_hist, a_hist, c["stat"], c["scope"])
        proj = cache[k]
        d = diag.setdefault(c["stat"], {"lines": 0, "no_data": 0, "judged": 0, "passed": 0}) if diag is not None else None
        if d is not None:
            d["lines"] += 1
        if not proj:
            if d is not None:
                d["no_data"] += 1
            continue
        if d is not None:
            d["judged"] += 1
        for o, lab in zip(outs, labels):
            if o.get("isActive") in (False, 0) or not lab.startswith(("over", "under")):
                continue
            try:
                odds = float(o["odds"])
            except Exception:
                continue
            side = "over" if lab.startswith("over") else "under"
            po = p_over(proj, line)
            p = po if side == "over" else 1 - po
            if odds < MIN_ODDS or p < min_p or p - 1 / odds < min_edge:
                continue
            if d is not None:
                d["passed"] += 1
            out.append({
                "family": c["stat"], "p": p, "odds": odds, "ev": p * odds - 1,
                "leg": {
                    "home": ev["home"], "away": ev["away"], "sport": "football", "model_p": round(p, 4),
                    "kickoff": _iso(ev["ms"]),
                    "ref": f'{ev["event_id"]}|{m.get("id")}|{spec}|{o.get("id")}',
                    "market": str(m.get("desc") or ""), "pick": str(o.get("desc") or ""),
                    "show": f'{m.get("desc")}: {o.get("desc")}', "odds": odds,
                    "reason": note(proj, side, line, p, odds),
                    "league": ev.get("league", ""), "country": ev.get("country", ""),
                    "tournament": ev.get("tournament", ""),
                },
            })
    return out


def _iso(ms):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat()


def best_per_stat(cands):
    best = {}
    for c in cands:
        if c["family"] not in best or c["ev"] > best[c["family"]]["ev"]:
            best[c["family"]] = c
    return best


def diag_text(diag, wanted):
    """Per statistic: how many SportyBet lines were seen, how many had data behind them, how many passed."""
    rows = []
    for stat in wanted:
        d = diag.get(stat)
        lab = LABEL[stat]
        if not d or d["lines"] == 0:
            rows.append(f"- {lab}: SportyBet does not list a full-match {lab} total for these matches")
        elif d["judged"] == 0:
            rows.append(f"- {lab}: {d['lines']} SportyBet lines found, but the stats API has no usable {lab} "
                        f"figures for these teams, so I cannot judge them")
        elif d["passed"] == 0:
            rows.append(f"- {lab}: {d['judged']} lines judged, none passed the checks")
        else:
            rows.append(f"- {lab}: {d['passed']} selections passed")
    return "\n".join(rows)


def classify_stat(leg):
    """Which of the five statistics a finished leg belongs to (from its SportyBet market name)."""
    c = classify("football", leg.get("market"), leg.get("home", ""), leg.get("away", ""), [])
    return c["stat"]
