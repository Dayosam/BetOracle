"""Booking codes: always write out the matches, and never show a raw error.

  - Every code BetOracle makes (a ticket, or a conversion) keeps its matches in the session. Pasting that
    code later lists them straight away, without asking the bookmaker again (MSport often returns
    nothing for a code that was just created).
  - If a code really cannot be opened, the reply is one short plain sentence, not "LookupError: ...".

Hook (2 lines at the very end of app.py, after everything else):
    import codes_patch
    codes_patch.install(globals())
"""
import re

FAIL_READ = re.compile(r"^\s*(I could not read code|I could not create)", re.I)
FAIL_CONVERT = re.compile(r"^\s*(Conversion failed|SportyBet booking failed)", re.I)


def install(g):
    orig_book = g["book_legs"]
    orig_convert = g["do_convert"]
    orig_read = g["do_read"]

    def snap(legs):
        return [dict(x) for x in (legs or []) if isinstance(x, dict)]

    def book_legs(legs, s):
        item = orig_book(legs, s)
        try:
            if isinstance(item, dict):
                item["legs"] = snap(legs)
        except Exception:
            pass
        return item

    def do_convert(code, target, s):
        before = len(s["codes"])
        out = orig_convert(code, target, s)
        try:
            for item in s["codes"][before:]:
                if isinstance(item, dict) and not item.get("legs"):
                    item["legs"] = snap(s["ticket"])
        except Exception:
            pass
        if FAIL_CONVERT.match(str(out)) or FAIL_READ.match(str(out)):
            return ("I couldn't convert that code right now. It may have expired, or the bookmaker didn't "
                    "answer. Check the code and try again in a minute.")
        return out

    def do_read(code, s, platform=None):
        for c in reversed(s.get("codes", [])):
            if c.get("code") == code and c.get("legs"):
                legs = c["legs"]
                s["ticket"][:] = snap(legs)
                s["slips"] = []
                pkey = c.get("platform") or "sportybet"
                return f"[[code:{code}|{pkey}]]\n\n" + "\n".join(
                    f"{i}. {x['home']} vs {x['away']}: {x.get('market', '')} {x.get('pick', '')} @ {x['odds']}".replace("  ", " ")
                    for i, x in enumerate(legs, 1))
        try:
            out = orig_read(code, s, platform)
        except Exception:
            out = ""
        if not out or FAIL_READ.match(str(out)):
            hint = f' If you know the bookmaker, say it, for example: "read {code} on msport".'
            return (f"I couldn't open code {code} right now. It may have expired, or the bookmaker didn't "
                    f"answer. Try again in a minute." + hint)
        return out

    g["book_legs"] = book_legs
    g["do_convert"] = do_convert
    g["do_read"] = do_read
    print("codes_patch installed", flush=True)
