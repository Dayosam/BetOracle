"""Tiny key-value store for accounts, plans and payments.

Uses Upstash Redis (UPSTASH_REDIS_REST_URL and UPSTASH_REDIS_REST_TOKEN, the same ones cache.py uses)
so the data survives every Render deploy. Without them it falls back to a local file, which Render
wipes on every deploy, and prints a warning in the log.

Unlike cache.py, errors are NOT swallowed here: a user record must never be silently "missing".
"""
import os
import json
import time
import sqlite3
import threading

import httpx

URL = os.getenv("UPSTASH_REDIS_REST_URL")
TOKEN = os.getenv("UPSTASH_REDIS_REST_TOKEN")
PERSISTENT = bool(URL and TOKEN)

_lock = threading.Lock()

if not PERSISTENT:
    print("WARNING: kvstore is using a local file. Accounts and plans are LOST on every Render deploy. "
          "Set UPSTASH_REDIS_REST_URL and UPSTASH_REDIS_REST_TOKEN.", flush=True)
    _db = sqlite3.connect(os.getenv("KV_DB", "kv.db"), check_same_thread=False)
    _db.execute("create table if not exists kv(k text primary key, v text, exp real)")
    _db.commit()


def _redis(*cmd):
    last = None
    for _ in range(2):
        try:
            r = httpx.post(URL, json=list(cmd), headers={"Authorization": f"Bearer {TOKEN}"}, timeout=10)
            r.raise_for_status()
            data = r.json()
            if isinstance(data, dict) and data.get("error"):
                raise RuntimeError(str(data["error"])[:200])
            return data.get("result")
        except Exception as e:
            last = e
            time.sleep(0.4)
    raise last


def get(key):
    if PERSISTENT:
        v = _redis("GET", key)
        return json.loads(v) if v is not None else None
    with _lock:
        row = _db.execute("select v from kv where k=? and (exp is null or exp>?)", (key, time.time())).fetchone()
    return json.loads(row[0]) if row else None


def set(key, value, ex=None):
    s = json.dumps(value, default=str)
    if PERSISTENT:
        if ex:
            _redis("SET", key, s, "EX", int(ex))
        else:
            _redis("SET", key, s)
        return
    with _lock:
        _db.execute("insert or replace into kv(k,v,exp) values(?,?,?)",
                    (key, s, time.time() + ex if ex else None))
        _db.commit()


def setnx(key, value, ex=None):
    """Store only if the key does not exist yet. True when this call stored it (used to stop double payments)."""
    s = json.dumps(value, default=str)
    if PERSISTENT:
        cmd = ["SET", key, s, "NX"]
        if ex:
            cmd += ["EX", int(ex)]
        return _redis(*cmd) == "OK"
    with _lock:
        row = _db.execute("select 1 from kv where k=? and (exp is null or exp>?)", (key, time.time())).fetchone()
        if row:
            return False
        _db.execute("insert or replace into kv(k,v,exp) values(?,?,?)",
                    (key, s, time.time() + ex if ex else None))
        _db.commit()
        return True


def delete(key):
    if PERSISTENT:
        _redis("DEL", key)
        return
    with _lock:
        _db.execute("delete from kv where k=?", (key,))
        _db.commit()
