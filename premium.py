"""BetOracle premium.

  - Free plan: ONE ticket a day, built to about 2 odds (FREE_ODDS). The next one is ready the next day
    (midnight, Nigeria time). Converting and reading booking codes stays free.
    Free accounts do NOT get the match list ("are there matches today?"): that is premium only.
  - Premium (Paystack): unlimited tickets at any odds, and the match list. Monthly / 3 months / yearly.
  - Admins (ADMIN_EMAILS in auth.py): always unlimited, free. Checked on the server only.

Environment variables (Render):
  PAYSTACK_SECRET_KEY   your Paystack secret key (sk_live_... or sk_test_...)
  PRICE_MONTHLY / PRICE_QUARTERLY / PRICE_YEARLY   in naira (defaults 5000 / 13500 / 48000)
  FREE_ODDS             odds of the free daily ticket (default 2)
  SITE_URL              https://betoracle.onrender.com

In the Paystack dashboard (Settings > API Keys & Webhooks) set the webhook URL to:
  https://betoracle.onrender.com/api/pay/webhook

Hook (2 lines at the very end of app.py, after everything else):
    import premium
    premium.install(globals())

IMPORTANT: in generic_market.py the add-ons must be installed in this order, so the match-list gate
below wraps match_list from the outside:
    for _name in ("codes_patch", "match_list", "premium"):
"""
import os
import re
import hmac
import time
import json
import hashlib
import secrets
import contextvars
import urllib.request
import urllib.error
import urllib.parse
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException, Header, Request
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

import auth
import kvstore as kv

PAYSTACK_KEY = os.getenv("PAYSTACK_SECRET_KEY", "").strip()
SITE = auth.SITE
FREE_ODDS = float(os.getenv("FREE_ODDS", "2"))

PLANS = {
    "monthly": {"label": "Monthly", "naira": int(os.getenv("PRICE_MONTHLY", "5000")), "days": 30},
    "quarterly": {"label": "3 months", "naira": int(os.getenv("PRICE_QUARTERLY", "13500")), "days": 90},
    "yearly": {"label": "Yearly", "naira": int(os.getenv("PRICE_YEARLY", "48000")), "days": 365},
}

WAT = timezone(timedelta(hours=1))
router = APIRouter(prefix="/api/pay")
_free = contextvars.ContextVar("bo_free_mode", default=False)

LIMIT_MSG = ("You've used today's free ticket. A new one is ready tomorrow, "
             "or go premium for unlimited tickets at any odds.\n\n[[upgrade]]")
BUSY_MSG = "I couldn't check your plan just now. Try again in a moment."
MATCH_LIST_MSG = ("The match list is for premium members. The free plan gives you one ticket a day at about "
                  f"{FREE_ODDS:g} odds. Go premium to see every match on SportyBet and build tickets at any odds.\n\n"
                  "[[upgrade]]")

# ---------- match-list questions (free accounts do not get these) ----------

_LIST_WORD = re.compile(r"\b(matches|match|games|game|fixtures?)\b")
_LIST_ASK = re.compile(
    r"\b(are|is)\s+there\b|\bhow\s+many\b|\bshow\b|\blist\b|\bany\b|\bwhat\b|\bwhich\b|"
    r"\btoday\b|\btomorrow\b|\btonight\b|\btonite\b|\ball\s+(the\s+)?(matches|games)\b")
# anything that makes it a ticket request: numbers, odds, codes, markets
_TICKET_WORD = re.compile(
    r"\d|\b(gg|ng|ggs|btts|both\s+teams|over|under|odds?|codes?|tickets?|slips?|accumulators?|acca|"
    r"win|wins|draw|corners?|cards?|goals?|shots?|fouls?|handicap|double\s+chance|dc|1x2|risky|safe|"
    r"sure|best|banker|predictions?|picks?|book|convert|remove|reset)\b")


def looks_like_match_list(msg, g=None):
    """True when match_list.py would answer this message. Uses match_list's own rules, so the gate and the
    answer can never disagree. If match_list cannot be imported, a built-in copy of the rules is used."""
    text = (msg or "").strip()
    t = text.lower()
    if not t or len(t) > 120:
        return False
    try:
        import match_list as ml
        if g is not None and g["detect_code"](text):
            return False
        if ml.TICKET.search(t):
            return False
        return bool(ml.SUBJECT.search(t) and any(re.search(p, t) for p in ml.ASK))
    except Exception:
        if _TICKET_WORD.search(t):
            return False
        return bool(_LIST_WORD.search(t) and _LIST_ASK.search(t))


def today_wat():
    return datetime.now(WAT).date().isoformat()


# ---------- plan status ----------

def status_of(u):
    if u["email"] in auth.ADMINS:
        return {"plan": "admin", "unlimited": True, "until": 0}
    until = float(u.get("premium_until") or 0)
    if until > time.time():
        return {"plan": "premium", "unlimited": True, "until": until}
    return {"plan": "free", "unlimited": False, "until": until}


def plan_list():
    base = PLANS["monthly"]["naira"]
    out = []
    for pid, p in PLANS.items():
        full = base * p["days"] / 30
        save = round((1 - p["naira"] / full) * 100) if full else 0
        out.append({"id": pid, "label": p["label"], "naira": p["naira"], "days": p["days"], "save": max(save, 0)})
    return out


def status_payload(u):
    st = status_of(u)
    return {"plan": st["plan"], "until": st["until"] if st["plan"] == "premium" else 0,
            "free_used_today": u.get("free_day") == today_wat(), "free_odds": FREE_ODDS,
            "plans": plan_list(), "payments": bool(PAYSTACK_KEY)}


# ---------- Paystack ----------

def paystack(method, path, body=None):
    if not PAYSTACK_KEY:
        raise HTTPException(503, "Payments are not open yet.")
    req = urllib.request.Request(
        "https://api.paystack.co" + path,
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
        headers={"Authorization": "Bearer " + PAYSTACK_KEY, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("message", "")
        except Exception:
            msg = ""
        print("PAYSTACK ERROR:", e.code, msg, flush=True)
        raise HTTPException(502, f"Paystack said: {msg}" if msg else "Paystack could not process that. Try again.")
    except Exception as e:
        print("PAYSTACK NETWORK ERROR:", type(e).__name__, e, flush=True)
        raise HTTPException(502, "Couldn't reach Paystack. Try again in a moment.")


def activate(reference, only_email=None):
    """Check a payment with Paystack and switch premium on. Safe to call twice for the same payment."""
    res = paystack("GET", "/transaction/verify/" + urllib.parse.quote(str(reference), safe=""))
    d = res.get("data") or {}
    if d.get("status") != "success":
        raise HTTPException(400, "That payment is not complete yet.")
    md = d.get("metadata") or {}
    plan_id = md.get("plan")
    plan = PLANS.get(plan_id)
    payer = auth.clean(md.get("email") or (d.get("customer") or {}).get("email"))
    if not plan or not payer:
        raise HTTPException(400, "That payment does not match a BetOracle plan.")
    if only_email and payer != only_email:
        raise HTTPException(403, "That payment belongs to another account.")
    if int(d.get("amount") or 0) < plan["naira"] * 100 or str(d.get("currency") or "NGN").upper() != "NGN":
        raise HTTPException(400, "That payment amount does not match the plan.")
    u = auth.load_user(payer)
    if not u:
        raise HTTPException(404, "No account found for that payment.")

    claim = f"pay:{d.get('reference') or reference}"
    if not kv.setnx(claim, {"email": payer, "plan": plan_id, "at": time.time()}):
        return auth.load_user(payer) or u        # already counted (webhook and page both arrived)
    try:
        u = auth.load_user(payer) or u
        start = max(time.time(), float(u.get("premium_until") or 0))
        u["premium_until"] = start + plan["days"] * 86400
        u["plan"] = plan_id
        auth.save_user(u)
    except Exception:
        kv.delete(claim)                          # let the next try count it
        raise
    print(f"PREMIUM ON: {payer} {plan_id} until {u['premium_until']:.0f}", flush=True)
    return u


class Init(BaseModel):
    plan: str


class Verify(BaseModel):
    reference: str


@router.get("/status")
def status(authorization: str = Header("")):
    return status_payload(auth.session_user(authorization))


@router.post("/init")
def init(b: Init, authorization: str = Header("")):
    u = auth.session_user(authorization)
    plan = PLANS.get(b.plan)
    if not plan:
        raise HTTPException(400, "Choose a plan.")
    if u["email"] in auth.ADMINS:
        raise HTTPException(400, "Your account already has free unlimited access.")
    ref = "bo_" + secrets.token_hex(8)
    res = paystack("POST", "/transaction/initialize", {
        "email": u["email"], "amount": plan["naira"] * 100, "currency": "NGN", "reference": ref,
        "callback_url": SITE + "/", "metadata": {"plan": b.plan, "email": u["email"]}})
    url = (res.get("data") or {}).get("authorization_url")
    if not url:
        raise HTTPException(502, "Paystack did not return a payment page. Try again.")
    return {"url": url, "reference": ref}


@router.post("/verify")
def verify(b: Verify, authorization: str = Header("")):
    u = auth.session_user(authorization)
    return status_payload(activate(b.reference.strip(), only_email=u["email"]))


@router.post("/webhook")
async def webhook(request: Request):
    raw = await request.body()
    sig = request.headers.get("x-paystack-signature", "")
    good = hmac.new(PAYSTACK_KEY.encode(), raw, hashlib.sha512).hexdigest() if PAYSTACK_KEY else ""
    if not good or not hmac.compare_digest(sig, good):
        raise HTTPException(401, "Bad signature.")
    try:
        ev = json.loads(raw)
    except Exception:
        return {"ok": True}
    if ev.get("event") == "charge.success":
        ref = (ev.get("data") or {}).get("reference")
        if ref:
            try:
                await run_in_threadpool(activate, ref)
            except HTTPException as e:
                print("WEBHOOK not applied:", e.detail, flush=True)
    return {"ok": True}


# ---------- hook into app.py ----------

def install(g):
    app = g["app"]
    Chat = g["Chat"]
    orig_chat = g["chat"]
    SESSIONS = g["SESSIONS"]

    # free users get ONE ticket of about FREE_ODDS odds: the odds / count they asked for are replaced
    orig_parse = g["parse_numbers"]

    def parse_numbers(t):
        if _free.get():
            return None, FREE_ODDS
        return orig_parse(t)

    g["parse_numbers"] = parse_numbers

    # free users get ONE day only: a range like "today to Friday" is cut to its first day.
    # Several days in one ticket is a premium feature.
    orig_dates = g["parse_dates"]

    def parse_dates(t):
        d_from, d_to, when = orig_dates(t)
        if _free.get() and d_to != d_from:
            now = g["today"]()
            if d_from == now:
                when = "today"
            elif d_from == now + timedelta(days=1):
                when = "tomorrow"
            else:
                when = d_from.strftime("%A")
            return d_from, d_from, when
        return d_from, d_to, when

    g["parse_dates"] = parse_dates

    orig_days_asked = g.get("days_asked")
    if orig_days_asked:
        # a free user is never told "3 days at most": they only ever get one day
        g["days_asked"] = lambda t: 1 if _free.get() else orig_days_asked(t)

    def gated(fn):
        def wrapper(t, s, *a, **k):
            email = s.get("_email")
            if not email:
                return fn(t, s, *a, **k)
            try:
                u = auth.load_user(email)
            except Exception:
                return BUSY_MSG
            if not u:
                return fn(t, s, *a, **k)
            if status_of(u)["unlimited"]:
                return fn(t, s, *a, **k)
            if u.get("free_day") == today_wat():
                return LIMIT_MSG
            tok = _free.set(True)
            try:
                reply = fn(t, s, *a, **k)
            finally:
                _free.reset(tok)
            if "[[code:" in str(reply):          # only a ticket that really got a code uses up the day
                try:
                    u = auth.load_user(email) or u
                    u["free_day"] = today_wat()
                    auth.save_user(u)
                except Exception as e:
                    print("FREE DAY not saved:", type(e).__name__, e, flush=True)
                reply = str(reply) + "\n\n[[upgrade]]"
            return reply
        wrapper.__name__ = getattr(fn, "__name__", "gated")
        return wrapper

    g["build_ticket"] = gated(g["build_ticket"])
    import generic_market
    generic_market.build = gated(generic_market.build)

    # match list ("are there matches today?"): premium and admins only. Free accounts get an upgrade
    # message, and it does NOT use up their free ticket. This wraps the handler last, so it sees the
    # message before match_list does (generic_market installs match_list before premium).
    orig_handle = g["handle"]

    def handle_gate(msg, s):
        if looks_like_match_list(msg, g):
            email = s.get("_email")
            if email:
                try:
                    u = auth.load_user(email)
                except Exception:
                    return BUSY_MSG
                if u and not status_of(u)["unlimited"]:
                    return MATCH_LIST_MSG
        return orig_handle(msg, s)

    g["handle"] = handle_gate

    # /api/chat now needs a signed-in user, so the plan can be checked
    def chat2(c: Chat, authorization: str = Header("")):
        u = auth.session_user(authorization)
        s = SESSIONS.setdefault(c.session, {"ticket": [], "slips": [], "codes": [], "sent": set()})
        s["_email"] = u["email"]
        return orig_chat(c)

    # routes go in front of the website files, like the other hooks in app.py
    n = len(app.router.routes)
    app.include_router(router)
    app.add_api_route("/api/chat", chat2, methods=["POST"])
    new = app.router.routes[n:]
    del app.router.routes[n:]
    app.router.routes[0:0] = new
    print("premium installed", "(payments ON)" if PAYSTACK_KEY else "(PAYSTACK_SECRET_KEY missing: payments OFF)", flush=True)
