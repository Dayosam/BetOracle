"""BetOracle accounts: sign up with a 6-digit email code, sign in, forgot / reset password,
change password. Needs no extra packages (hashing, tokens and Brevo calls use the standard library).

Environment variables (set them on Render):
  AUTH_SECRET     long random text used to sign tokens (required in production)
  BREVO_API_KEY   your Brevo API key (v3). Without it, emails are printed to the log instead.
  MAIL_FROM       a sender address you verified in Brevo
  SITE_URL        https://betoracle.onrender.com
  DB_PATH         where users are stored (default users.db). Render wipes local files on every
                  deploy, so point this at a persistent disk or move users to a hosted database.
"""
import os, time, hmac, hashlib, base64, json, sqlite3, threading, secrets, urllib.request

from fastapi import APIRouter, HTTPException, Header
from fastapi.responses import RedirectResponse
from pydantic import BaseModel

router = APIRouter(prefix="/api/auth")

SECRET = os.getenv("AUTH_SECRET", "change-this-secret").encode()
SITE = os.getenv("SITE_URL", "https://betoracle.onrender.com").rstrip("/")
BREVO_KEY = os.getenv("BREVO_API_KEY", "")
MAIL_FROM = os.getenv("MAIL_FROM", "")

CODE_TTL = 600        # a code works for 10 minutes
CODE_TRIES = 5        # wrong guesses allowed per code
RESEND_WAIT = 30      # seconds between emails to the same address

_db = sqlite3.connect(os.getenv("DB_PATH", "users.db"), check_same_thread=False)
_db.execute("create table if not exists users(email text primary key, name text, pw text, verified int default 0, created real)")
_db.execute("create table if not exists codes(email text primary key, h text, exp real, tries int default 0, sent real)")
_lock = threading.Lock()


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


def get_user(email):
    with _lock:
        return _db.execute("select email,name,pw,verified from users where email=?", (email,)).fetchone()


def clean(email):
    return (email or "").strip().lower()


def code_hash(email, code):
    return hmac.new(SECRET, f"code:{email}:{code}".encode(), hashlib.sha256).hexdigest()


def issue_and_mail_code(email):
    """Create a fresh 6-digit code (replacing any old one) and email it."""
    code = f"{secrets.randbelow(10**6):06d}"
    with _lock:
        _db.execute("insert or replace into codes(email,h,exp,tries,sent) values(?,?,?,0,?)",
                    (email, code_hash(email, code), time.time() + CODE_TTL, time.time()))
        _db.commit()
    link = f"{SITE}/api/auth/verify?token={make_token('verify', email, 86400 * 3)}"
    send_mail(email, f"{code} is your BetOracle code", code_mail(code, link))


def session_user(authorization):
    """Return the signed-in user row, or 401."""
    try:
        d = read_token(authorization.replace("Bearer ", "").strip(), "session")
    except HTTPException:
        raise HTTPException(401, "Your session has expired. Sign in again.")
    u = get_user(d["e"])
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

    u = get_user(email)

    if u and u[3]:
        raise HTTPException(400, "An account with this email already exists. Sign in instead.")

    # an unverified account with this email is simply replaced, so fixing a typo and signing up again works
    with _lock:
        _db.execute("insert or replace into users(email,name,pw,verified,created) values(?,?,?,0,?)",
                    (email, b.name.strip()[:60], hash_pw(b.password), time.time()))
        _db.commit()

    try:
        issue_and_mail_code(email)
    except Exception as e:
        print("MAIL ERROR:", type(e).__name__, e, flush=True)
        raise HTTPException(502, "Your account was created but the verification email could not be sent. Try again in a minute.")

    return {"ok": True}


@router.post("/verify-code")
def verify_code(b: VerifyCode):
    email, code = clean(b.email), b.code.strip()
    u = get_user(email)

    with _lock:
        row = _db.execute("select h,exp,tries from codes where email=?", (email,)).fetchone()

    if not u or not row:
        raise HTTPException(400, "That code is wrong or has expired. Tap Resend code.")

    if row[1] < time.time() or row[2] >= CODE_TRIES:
        raise HTTPException(400, "That code has expired or had too many tries. Tap Resend code.")

    if not hmac.compare_digest(row[0], code_hash(email, code)):
        with _lock:
            _db.execute("update codes set tries=tries+1 where email=?", (email,))
            _db.commit()
        raise HTTPException(400, "That code isn't right. Check it and try again.")

    with _lock:
        _db.execute("update users set verified=1 where email=?", (email,))
        _db.execute("delete from codes where email=?", (email,))
        _db.commit()

    return {"token": make_token("session", u[0], 86400 * 30), "name": u[1]}


@router.post("/resend")
def resend(b: Resend):
    email = clean(b.email)
    u = get_user(email)

    if u and not u[3]:
        with _lock:
            row = _db.execute("select sent from codes where email=?", (email,)).fetchone()

        if row and time.time() - row[0] < RESEND_WAIT:
            raise HTTPException(429, "Wait a few seconds before asking for another code.")

        try:
            issue_and_mail_code(email)
        except Exception as e:
            print("MAIL ERROR:", type(e).__name__, e, flush=True)
            raise HTTPException(502, "The email could not be sent. Try again in a minute.")

    return {"ok": True}  # same answer whether or not the email exists


@router.get("/verify")
def verify(token: str):
    """Kept so the 'tap here' link in the email still works."""
    email = read_token(token, "verify")["e"]

    with _lock:
        _db.execute("update users set verified=1 where email=?", (email,))
        _db.execute("delete from codes where email=?", (email,))
        _db.commit()

    return RedirectResponse("/?verified=1")


@router.post("/signin")
def signin(b: SignIn):
    u = get_user(clean(b.email))

    if not u or not check_pw(b.password, u[2]):
        raise HTTPException(401, "Wrong email or password.")

    if not u[3]:
        raise HTTPException(403, "Verify your email first. Enter the code we sent you.")

    return {"token": make_token("session", u[0], 86400 * 30), "name": u[1]}


@router.post("/forgot")
def forgot(b: Forgot):
    u = get_user(clean(b.email))

    if u and u[3]:
        link = f"{SITE}/?reset={make_token('reset', u[0], 3600, u[2][-8:])}"
        try:
            send_mail(u[0], "Reset your BetOracle password", mail_body("Reset your password", "Tap the button to choose a new password. The link works for one hour.", link, "Choose new password"))
        except Exception as e:
            print("MAIL ERROR:", type(e).__name__, e, flush=True)

    return {"ok": True}  # same answer whether or not the email exists


@router.post("/reset")
def reset(b: Reset):
    if len(b.password) < 8:
        raise HTTPException(400, "Use at least 8 characters for your password.")

    d = read_token(b.token, "reset")
    u = get_user(d["e"])

    if not u or u[2][-8:] != d["h"]:  # the link stops working once the password has changed
        raise HTTPException(400, "This link is invalid or has expired.")

    with _lock:
        _db.execute("update users set pw=? where email=?", (hash_pw(b.password), u[0]))
        _db.commit()

    return {"ok": True}


@router.post("/change-password")
def change_password(b: ChangePw, authorization: str = Header("")):
    u = session_user(authorization)

    if len(b.new_password) < 8:
        raise HTTPException(400, "Use at least 8 characters for your new password.")

    if not check_pw(b.current_password, u[2]):
        raise HTTPException(400, "Your current password is wrong.")

    if b.current_password == b.new_password:
        raise HTTPException(400, "Choose a password that is different from your current one.")

    with _lock:
        _db.execute("update users set pw=? where email=?", (hash_pw(b.new_password), u[0]))
        _db.commit()

    return {"ok": True}


@router.get("/me")
def me(authorization: str = Header("")):
    u = session_user(authorization)
    return {"email": u[0], "name": u[1]}
