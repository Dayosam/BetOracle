"""BetOracle accounts: sign up with a 6-digit email code, sign in, forgot / reset password,
change password. Users now live in kvstore.py (Upstash Redis), so they survive every Render deploy.

Environment variables (set them on Render):
  AUTH_SECRET     long random text used to sign tokens (required in production)
  BREVO_API_KEY   your Brevo API key (v3). Without it, emails are printed to the log instead.
  MAIL_FROM       a sender address you verified in Brevo
  SITE_URL        https://betoracle.onrender.com
  UPSTASH_REDIS_REST_URL / UPSTASH_REDIS_REST_TOKEN   where users are stored (see kvstore.py)
  ADMIN_EMAILS    comma separated; these accounts get unlimited free access
                  (default: Adedayo3436@gmail.com, Yolamide649@gmail.com)
"""
import os, time, hmac, hashlib, base64, json, sqlite3, threading, secrets, urllib.request

from fastapi import APIRouter, HTTPException, Header
from fastapi.responses import RedirectResponse
from pydantic import BaseModel

import kvstore as kv

router = APIRouter(prefix="/api/auth")

SECRET = os.getenv("AUTH_SECRET", "change-this-secret").encode()
SITE = os.getenv("SITE_URL", "https://betoracle.onrender.com").rstrip("/")
BREVO_KEY = os.getenv("BREVO_API_KEY", "")
MAIL_FROM = os.getenv("MAIL_FROM", "")
ADMINS = {e.strip().lower() for e in
          os.getenv("ADMIN_EMAILS", "adedayo3436@gmail.com,yolamide649@gmail.com").split(",") if e.strip()}

CODE_TTL = 600        # a code works for 10 minutes
CODE_TRIES = 5        # wrong guesses allowed per code
RESEND_WAIT = 30      # seconds between emails to the same address

_ucache = {}          # email -> (time, user): saves storage calls, always refreshed when a user is saved
_ulock = threading.Lock()
UCACHE_TTL = 20


# ---------- storage helpers ----------

def _busy(e):
    print("STORAGE ERROR:", type(e).__name__, e, flush=True)
    raise HTTPException(503, "The account service is busy. Try again in a moment.")


def _get(key):
    try:
        return kv.get(key)
    except Exception as e:
        _busy(e)


def _set(key, value, ex=None):
    try:
        kv.set(key, value, ex)
    except Exception as e:
        _busy(e)


def _del(key):
    try:
        kv.delete(key)
    except Exception as e:
        _busy(e)


def load_user(email):
    """The user record (a dict) or None."""
    now = time.time()
    with _ulock:
        hit = _ucache.get(email)
    if hit and now - hit[0] < UCACHE_TTL:
        return dict(hit[1]) if hit[1] else None
    u = _get(f"user:{email}")
    with _ulock:
        _ucache[email] = (now, u)
    return dict(u) if u else None


def save_user(u):
    _set(f"user:{u['email']}", u)
    with _ulock:
        _ucache[u["email"]] = (time.time(), dict(u))


def _import_old_users():
    """One time: copy users from the old users.db file into the new store (only the ones not there yet)."""
    try:
        path = os.getenv("DB_PATH", "users.db")
        if not os.path.exists(path):
            return
        old = sqlite3.connect(path)
        rows = old.execute("select email,name,pw,verified,created from users").fetchall()
        n = 0
        for email, name, pw, verified, created in rows:
            if kv.get(f"user:{email}") is None:
                kv.set(f"user:{email}", {"email": email, "name": name, "pw": pw, "verified": int(verified or 0),
                                         "created": created, "premium_until": 0, "plan": "", "free_day": ""})
                n += 1
        if n:
            print(f"AUTH: moved {n} user(s) from {path} into the new store", flush=True)
    except Exception as e:
        print("AUTH import skipped:", type(e).__name__, e, flush=True)


threading.Thread(target=_import_old_users, daemon=True).start()


# ---------- helpers ----------

def hash_pw(p):
    salt = os.urandom(16)
    return salt.hex() + ":" + hashlib.scrypt(p.encode(), salt=salt, n=2**14, r=8, p=1).hex()


def check_pw(p, stored):
    try:
        salt, h = stored.split(":")
        return hmac.compare_digest(hashlib.scrypt(p.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1).hex(), h)
    except Exception:
        return False


def make_token(kind, email, ttl, extra=""):
    body = base64.urlsafe_b64encode(json.dumps({"k": kind, "e": email, "x": int(time.time() + ttl), "h": extra}).encode()).decode()
    return body + "." + hmac.new(SECRET, body.encode(), hashlib.sha256).hexdigest()


def read_token(tok, kind):
    try:
        body, sig = tok.split(".")
        if not hmac.compare_digest(sig, hmac.new(SECRET, body.encode(), hashlib.sha256).hexdigest()):
            raise ValueError
        d = json.loads(base64.urlsafe_b64decode(body))
        if d["k"] != kind or d["x"] < time.time():
            raise ValueError
        return d
    except Exception:
        raise HTTPException(400, "This link is invalid or has expired.")


def send_mail(to, subject, html):
    if not BREVO_KEY or not MAIL_FROM:
        print("MAIL (Brevo not configured):", to, subject, html, flush=True)
        return
    req = urllib.request.Request(
        "https://api.brevo.com/v3/smtp/email",
        data=json.dumps({"sender": {"name": "BetOracle", "email": MAIL_FROM}, "to": [{"email": to}],
                         "subject": subject, "htmlContent": html}).encode(),
        headers={"api-key": BREVO_KEY, "content-type": "application/json", "accept": "application/json"},
    )
    urllib.request.urlopen(req, timeout=15)


def mail_body(title, text, url, button):
    return (
        '<div style="font-family:-apple-system,Segoe UI,Arial,sans-serif;max-width:480px;margin:auto;padding:24px;color:#0B1F3A">'
        f'<h2 style="margin:0 0 8px">{title}</h2><p style="color:#667286">{text}</p>'
        f'<p><a href="{url}" style="display:inline-block;background:#E63A2E;color:#fff;text-decoration:none;'
        f'padding:12px 22px;border-radius:99px;font-weight:700">{button}</a></p>'
        '<p style="color:#667286;font-size:13px">If you did not ask for this, you can ignore this email.</p></div>'
    )


def code_mail(code, link):
    return (
        '<div style="font-family:-apple-system,Segoe UI,Arial,sans-serif;max-width:480px;margin:auto;padding:24px;color:#0B1F3A">'
        '<h2 style="margin:0 0 8px">Your BetOracle code</h2>'
        '<p style="color:#667286">Enter this code to verify your email. It works for 10 minutes.</p>'
        f'<p style="font:800 36px ui-monospace,Menlo,monospace;letter-spacing:.3em;margin:18px 0">{code}</p>'
        f'<p style="color:#667286;font-size:14px">Or <a href="{link}" style="color:#E63A2E;font-weight:700">tap here to verify</a> instead.</p>'
        '<p style="color:#667286;font-size:13px">If you did not ask for this, you can ignore this email.</p></div>'
    )


def clean(email):
    return (email or "").strip().lower()


def code_hash(email, code):
    return hmac.new(SECRET, f"code:{email}:{code}".encode(), hashlib.sha256).hexdigest()


def issue_and_mail_code(email):
    """Create a fresh 6-digit code (replacing any old one) and email it."""
    code = f"{secrets.randbelow(10**6):06d}"
    _set(f"code:{email}", {"h": code_hash(email, code), "exp": time.time() + CODE_TTL, "tries": 0, "sent": time.time()},
         ex=CODE_TTL + 120)
    link = f"{SITE}/api/auth/verify?token={make_token('verify', email, 86400 * 3)}"
    send_mail(email, f"{code} is your BetOracle code", code_mail(code, link))


def session_user(authorization):
    """Return the signed-in user record (dict), or 401."""
    try:
        d = read_token(authorization.replace("Bearer ", "").strip(), "session")
    except HTTPException:
        raise HTTPException(401, "Your session has expired. Sign in again.")
    u = load_user(d["e"])
    if not u:
        raise HTTPException(401, "Your session has expired. Sign in again.")
    return u


# ---------- request shapes ----------

class SignUp(BaseModel):
    name: str
    email: str
    password: str


class SignIn(BaseModel):
    email: str
    password: str


class VerifyCode(BaseModel):
    email: str
    code: str


class Resend(BaseModel):
    email: str


class Forgot(BaseModel):
    email: str


class Reset(BaseModel):
    token: str
    password: str


class ChangePw(BaseModel):
    current_password: str
    new_password: str


# ---------- routes ----------

@router.post("/signup")
def signup(b: SignUp):
    email = clean(b.email)

    if "@" not in email or len(b.password) < 8 or not b.name.strip():
        raise HTTPException(400, "Enter your name, a valid email and a password of at least 8 characters.")

    u = load_user(email)

    if u and u.get("verified"):
        raise HTTPException(400, "An account with this email already exists. Sign in instead.")

    # an unverified account with this email is simply replaced, so fixing a typo and signing up again works
    save_user({"email": email, "name": b.name.strip()[:60], "pw": hash_pw(b.password), "verified": 0,
               "created": time.time(), "premium_until": 0, "plan": "", "free_day": ""})

    try:
        issue_and_mail_code(email)
    except HTTPException:
        raise
    except Exception as e:
        print("MAIL ERROR:", type(e).__name__, e, flush=True)
        raise HTTPException(502, "Your account was created but the verification email could not be sent. Try again in a minute.")

    return {"ok": True}


@router.post("/verify-code")
def verify_code(b: VerifyCode):
    email, code = clean(b.email), b.code.strip()
    u = load_user(email)
    row = _get(f"code:{email}")

    if not u or not row:
        raise HTTPException(400, "That code is wrong or has expired. Tap Resend code.")

    if row["exp"] < time.time() or row["tries"] >= CODE_TRIES:
        raise HTTPException(400, "That code has expired or had too many tries. Tap Resend code.")

    if not hmac.compare_digest(row["h"], code_hash(email, code)):
        row["tries"] += 1
        _set(f"code:{email}", row, ex=CODE_TTL + 120)
        raise HTTPException(400, "That code isn't right. Check it and try again.")

    u["verified"] = 1
    save_user(u)
    _del(f"code:{email}")

    return {"token": make_token("session", u["email"], 86400 * 30), "name": u["name"]}


@router.post("/resend")
def resend(b: Resend):
    email = clean(b.email)
    u = load_user(email)

    if u and not u.get("verified"):
        row = _get(f"code:{email}")

        if row and time.time() - row["sent"] < RESEND_WAIT:
            raise HTTPException(429, "Wait a few seconds before asking for another code.")

        try:
            issue_and_mail_code(email)
        except HTTPException:
            raise
        except Exception as e:
            print("MAIL ERROR:", type(e).__name__, e, flush=True)
            raise HTTPException(502, "The email could not be sent. Try again in a minute.")

    return {"ok": True}  # same answer whether or not the email exists


@router.get("/verify")
def verify(token: str):
    """Kept so the 'tap here' link in the email still works."""
    email = read_token(token, "verify")["e"]
    u = load_user(email)

    if u:
        u["verified"] = 1
        save_user(u)
        _del(f"code:{email}")

    return RedirectResponse("/?verified=1")


@router.post("/signin")
def signin(b: SignIn):
    u = load_user(clean(b.email))

    if not u or not check_pw(b.password, u["pw"]):
        raise HTTPException(401, "Wrong email or password.")

    if not u.get("verified"):
        raise HTTPException(403, "Verify your email first. Enter the code we sent you.")

    return {"token": make_token("session", u["email"], 86400 * 30), "name": u["name"]}


@router.post("/forgot")
def forgot(b: Forgot):
    u = load_user(clean(b.email))

    if u and u.get("verified"):
        link = f"{SITE}/?reset={make_token('reset', u['email'], 3600, u['pw'][-8:])}"
        try:
            send_mail(u["email"], "Reset your BetOracle password", mail_body("Reset your password", "Tap the button to choose a new password. The link works for one hour.", link, "Choose new password"))
        except Exception as e:
            print("MAIL ERROR:", type(e).__name__, e, flush=True)

    return {"ok": True}  # same answer whether or not the email exists


@router.post("/reset")
def reset(b: Reset):
    if len(b.password) < 8:
        raise HTTPException(400, "Use at least 8 characters for your password.")

    d = read_token(b.token, "reset")
    u = load_user(d["e"])

    if not u or u["pw"][-8:] != d["h"]:  # the link stops working once the password has changed
        raise HTTPException(400, "This link is invalid or has expired.")

    u["pw"] = hash_pw(b.password)
    save_user(u)

    return {"ok": True}


@router.post("/change-password")
def change_password(b: ChangePw, authorization: str = Header("")):
    u = session_user(authorization)

    if len(b.new_password) < 8:
        raise HTTPException(400, "Use at least 8 characters for your new password.")

    if not check_pw(b.current_password, u["pw"]):
        raise HTTPException(400, "Your current password is wrong.")

    if b.current_password == b.new_password:
        raise HTTPException(400, "Choose a password that is different from your current one.")

    u["pw"] = hash_pw(b.new_password)
    save_user(u)

    return {"ok": True}


@router.get("/me")
def me(authorization: str = Header("")):
    u = session_user(authorization)
    return {"email": u["email"], "name": u["name"], "admin": u["email"] in ADMINS}
