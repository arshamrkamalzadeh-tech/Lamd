"""
گردونه شانس - Lucky wheel on top of the Seller API (Vercel + Turso edition).

Win : the config volume is multiplied (POST /configs/:id/extend).
Loss: the config is deleted and revived with the SAME id and link but less volume
      (DELETE /configs/:id, then POST /configs/:id/revive).

Env vars:
  SELLER_API_KEY       (required) sk_live_...
  TURSO_DATABASE_URL   optional (built-in default is used if unset) libsql://your-db-name.turso.io
  TURSO_AUTH_TOKEN     optional (built-in default is used if unset) Turso database token
  SELLER_API_BASE      default https://su.randomatic.ir/api/v1
  BANDS                "upTo%:multiplier,..."  Default: 5:2.0,10:1.85,20:1.7,30:1.55,40:1.4,55:1.25,75:1.1,85:1.05,92:1.02,100:1.0
                       The customer picks any whole win chance 1-100; the band gives the prize. The loss % of every
                       chance is computed automatically so the average return is the same for ALL chances.
  EDGE_PCT             default 2    (average % of the volume the shop keeps; same for every win chance)
  MAX_LOSS_PCT         default 40   (a loss never takes more than this % of the volume)
  SPIN_COOLDOWN_HOURS  default 24   (wait between two spins of the same config)
  MIN_GB               default 0.2  (configs with less remaining volume can't play)
  MAX_BET_GB           default 0    (0 = no cap)
  SHOP_NAME            default SKY TUNNEL
  SHOP_TAGLINE         default اینترنت بی‌دردسر (small text under the shop name)
  LOGO_URL             optional, small square image shown in the header (keep it light, < 100 KB)

State (spins, cooldowns, rate limits) lives in Turso, so any number of serverless
instances can run at once. Per-spin locking is done with a unique "pending" row plus
a short lease, not with in-memory locks.
"""
import base64
import json
import math
import os
import re
import secrets
import time
from datetime import datetime, timezone

import requests
from flask import Flask, Response, g, jsonify, request
from werkzeug.exceptions import HTTPException


def envf(name, default):
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)


DEFAULT_BANDS = "5:2.0,10:1.85,20:1.7,30:1.55,40:1.4,55:1.25,75:1.1,85:1.05,92:1.02,100:1.0"
EDGE = envf("EDGE_PCT", 2) / 100            # average share of the volume the shop keeps, same for every chance
MAX_LOSS = envf("MAX_LOSS_PCT", 40) / 100   # a loss never takes more than this share of the volume
MIN_EDGE = 0.001


def load_bands():
    """BANDS = "upTo%:multiplier,...". Returns (bands, loss) where loss[p-1] is the loss % for win chance p,
    computed so that every chance returns (1 - EDGE) on average."""
    out, prev_hi, prev_m = [], 0, None
    for part in os.environ.get("BANDS", DEFAULT_BANDS).split(","):
        f = part.strip().split(":")
        hi, m = float(f[0]), float(f[1])
        if hi != int(hi) or int(hi) <= prev_hi or int(hi) > 100:
            raise ValueError("BANDS: upper limits must be increasing whole numbers up to 100")
        if m < 1 or m > 10 or (prev_m is not None and m > prev_m):
            raise ValueError("BANDS: multiplier must be 1-10 and never rise as the win chance rises")
        out.append({"hi": int(hi), "m": m})
        prev_hi, prev_m = int(hi), m
    if prev_hi != 100 or out[-1]["m"] != 1:
        raise ValueError("BANDS: the last band must end at 100 with multiplier 1.0")
    if not 0.002 <= EDGE <= 0.2 or not 0.05 <= MAX_LOSS <= 0.9:
        raise ValueError("EDGE_PCT must be 0.2-20 and MAX_LOSS_PCT 5-90")
    loss = []
    for p in range(1, 101):
        m, q = next(b["m"] for b in out if p <= b["hi"]), p / 100
        l = 0.0 if p == 100 else math.floor(min(((m - 1) * q + EDGE) / (1 - q), MAX_LOSS) * 1000) / 10
        if p < 100 and (1 - q) * l / 100 - (m - 1) * q < MIN_EDGE:
            raise ValueError(f"BANDS: {p}% leaves the shop under {MIN_EDGE * 100:.1f}% edge - lower that multiplier")
        loss.append(l)
    return out, loss


# Built-in Turso credentials (private repo only). Environment variables, if set, take priority.
TURSO_URL_DEFAULT = "libsql://while-arshamrkamalzadeh-tech.aws-eu-west-1.turso.io"
TURSO_TOKEN_DEFAULT = "eyJhbGciOiJFZERTQSIsInR5cCI6IkpXVCJ9.eyJhIjoicnciLCJpYXQiOjE3OTY1NDUyMDIsImlkIjoiMDFhMjRhNmYtODQwMS03MzBmLTg4MWMtYTYyZjcyN2EzOGI3Iiwia2lkIjoiVWRYdjZNNndkNkNRQzBTQlg4THVaR1NRRFpGb2JxRjlhTTNvcDBHNV9tdyIsInJpZCI6IjRkOGQzN2UzLThmNmYtNGQ3Zi1iMjhmLTE3ZmMxMjM0MmQ1MiJ9.UDUExpRA-r7fu5pBTrimXj9-pzhMTjZA3Yk9CGD_cA_hNKdnsQjXakR1yrdx6ScC4S7Bs_Fma6dpuA-iLo8ZAw"


def _turso_url():
    u = (os.environ.get("TURSO_DATABASE_URL") or TURSO_URL_DEFAULT).strip().rstrip("/")
    for a, b in (("libsql://", "https://"), ("wss://", "https://"), ("ws://", "http://")):
        if u.startswith(a):
            return b + u[len(a):]
    return u


API_BASE = os.environ.get("SELLER_API_BASE", "https://su.randomatic.ir/api/v1").rstrip("/")
API_KEY = os.environ.get("SELLER_API_KEY", "")
TURSO_URL = _turso_url()
TURSO_TOKEN = (os.environ.get("TURSO_AUTH_TOKEN") or TURSO_TOKEN_DEFAULT).strip()
BANDS, LOSS = load_bands()
COOLDOWN = envf("SPIN_COOLDOWN_HOURS", 24) * 3600
MIN_GB = envf("MIN_GB", 0.2)
MAX_GB = envf("MAX_BET_GB", 0)
SHOP = os.environ.get("SHOP_NAME", "SKY TUNNEL")
TAGLINE = os.environ.get("SHOP_TAGLINE", "اینترنت بی‌دردسر")
LOGO = os.environ.get("LOGO_URL", "/logo.jpg")
REQUEST_BUDGET = 50      # seconds a request may spend before giving up (vercel.json allows 60)
LEASE = 65               # seconds a spin stays "being settled" if its function dies mid-way
ADMIN_KEY = os.environ.get("ADMIN_KEY", "")
PROBE_MB = [10, 20, 30, 40, 50, 60, 80, 100, 150, 200]
MIN_GAP = 15             # seconds: absolute minimum between two spins of one config (guards cooldown=0)
if not API_KEY:
    print("WARNING: SELLER_API_KEY is not set - the wheel cannot talk to the panel.", flush=True)
if not TURSO_URL or not TURSO_TOKEN:
    print("WARNING: TURSO_DATABASE_URL / TURSO_AUTH_TOKEN are not set - the wheel cannot store spins.", flush=True)

app = Flask(__name__)
_rng = secrets.SystemRandom()
ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


class Retry(Exception):
    """Panel step failed; the stored outcome stays pending and is re-applied on the next spin."""


class DBError(Exception):
    """Turso request failed."""


@app.before_request
def _start_clock():
    g.deadline = time.time() + REQUEST_BUDGET


def time_left():
    try:
        return g.deadline - time.time()
    except (RuntimeError, AttributeError):
        return REQUEST_BUDGET


# ---------------------------------------------------------------- Turso (HTTP API, no extra packages)
_http = requests.Session()
_schema_ready = False
SCHEMA = [
    ("""CREATE TABLE IF NOT EXISTS spins2(
        id INTEGER PRIMARY KEY AUTOINCREMENT, cid TEXT, ts REAL, win INTEGER, p REAL, mult REAL,
        gb REAL, limit0 REAL, add_gb REAL, target REAL, days INTEGER, revived INTEGER DEFAULT 0,
        gb_param REAL, state TEXT, ip TEXT, detail TEXT, lock_until REAL DEFAULT 0)""", []),
    ("CREATE INDEX IF NOT EXISTS i_spins2 ON spins2(cid, state)", []),
    ("CREATE UNIQUE INDEX IF NOT EXISTS u_spins2_pending ON spins2(cid) WHERE state='pending'", []),
    ("CREATE TABLE IF NOT EXISTS hits(ip TEXT, ts REAL)", []),
    ("CREATE INDEX IF NOT EXISTS i_hits ON hits(ip, ts)", []),
]


def _arg(v):
    if v is None:
        return {"type": "null"}
    if isinstance(v, bool):
        return {"type": "integer", "value": str(int(v))}
    if isinstance(v, int):
        return {"type": "integer", "value": str(v)}
    if isinstance(v, float):
        return {"type": "float", "value": v}
    return {"type": "text", "value": str(v)}


def _val(c):
    t = c.get("type")
    if t == "null":
        return None
    if t == "integer":
        return int(c["value"])
    if t == "float":
        return float(c["value"])
    return c.get("value")


def _result(res):
    names = [c.get("name") for c in res.get("cols", [])]
    rows = [dict(zip(names, (_val(c) for c in row))) for row in res.get("rows", [])]
    return {"rows": rows, "affected": int(res.get("affected_row_count") or 0)}


def _pipeline(stmts):
    if not TURSO_URL or not TURSO_TOKEN:
        raise DBError("Turso env vars are not set")
    reqs = [{"type": "execute", "stmt": {"sql": s, "args": [_arg(a) for a in args]}} for s, args in stmts]
    reqs.append({"type": "close"})
    last = None
    for _ in range(2):                  # one retry on network trouble; every write here is safe to repeat
        try:
            r = _http.post(TURSO_URL + "/v2/pipeline", json={"requests": reqs},
                           headers={"Authorization": "Bearer " + TURSO_TOKEN}, timeout=10)
        except requests.RequestException as e:
            last = e
            continue
        if r.status_code in (429, 500, 502, 503, 504):
            last = f"http {r.status_code}"
            continue
        if r.status_code != 200:
            raise DBError(f"Turso http {r.status_code}: {r.text[:150]}")
        try:
            results = r.json().get("results", [])
        except ValueError:
            raise DBError("Turso returned invalid JSON")
        out = []
        for res in results[:len(stmts)]:
            if res.get("type") != "ok":
                raise DBError(str((res.get("error") or {}).get("message", "Turso error")))
            out.append(_result(res["response"]["result"]))
        if len(out) != len(stmts):
            raise DBError("Turso returned a short response")
        return out
    raise DBError(f"Turso unreachable: {last}")


def dbm(stmts):
    global _schema_ready
    if not _schema_ready:
        _pipeline(SCHEMA)
        _schema_ready = True
    return _pipeline(stmts)


def db(sql, args=()):
    return dbm([(sql, list(args))])[0]


def save(rid, **kw):
    cols = ",".join(k + "=?" for k in kw)          # keys are internal literals only
    db(f"UPDATE spins2 SET {cols} WHERE id=?", [*kw.values(), rid])


def safe_save(rid, **kw):
    try:
        save(rid, **kw)
    except Exception as e:
        print("save failed:", e, flush=True)


# ---------------------------------------------------------------- helpers
def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def api(method, path, **kw):
    left = time_left()
    if left < 2:                         # out of time: report failure so the spin stays pending
        return 0, {}
    try:
        r = requests.request(method, API_BASE + path, timeout=min(15, left),
                             headers={"Authorization": "Bearer " + API_KEY}, **kw)
    except requests.RequestException:
        return 0, {}
    try:
        d = r.json()
    except ValueError:
        d = {}
    return r.status_code, (d if isinstance(d, dict) else {})


def client_ip():
    return (request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
            or request.remote_addr or "?")


def rate_limited(limit=20, window=60):
    ip, now = client_ip(), time.time()
    try:
        res = db("INSERT INTO hits(ip,ts) SELECT ?,? WHERE (SELECT COUNT(*) FROM hits WHERE ip=? AND ts>?) < ?",
                 [ip, now, ip, now - window, limit])
        if secrets.randbelow(50) == 0:
            db("DELETE FROM hits WHERE ts<?", [now - 300])
        return res["affected"] == 0
    except Exception as e:               # never block customers because the counter is down
        print("rate limit check failed:", e, flush=True)
        return False


def parse_id(text):
    text = text.strip() if isinstance(text, str) else ""
    m = re.search(r"/api/sub/([A-Za-z0-9_-]+)", text)
    cid = m.group(1) if m else text
    return cid if ID_RE.match(cid) else None


def parse_iso(iso):
    try:
        return datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return None


def expired(iso):
    if not iso:
        return False
    dt = parse_iso(iso)
    return bool(dt and dt < datetime.now(timezone.utc))


def in_finished_list(cid):
    for page in range(5):
        st, d = api("GET", f"/configs/finished?limit=200&skip={page * 200}")
        if st != 200:
            return False
        if any(c.get("id") == cid for c in d.get("configs", []) if isinstance(c, dict)):
            return True
        if not d.get("hasMore"):
            return False
    return False


def get_pending(cid):
    rows = db("SELECT * FROM spins2 WHERE cid=? AND state='pending' ORDER BY id DESC LIMIT 1", [cid])["rows"]
    return rows[0] if rows else None


def get_state(cid):
    st, d = api("GET", f"/configs/{cid}")
    if st == 404:
        return {"state": "finished" if in_finished_list(cid) else "missing"}
    if st != 200:
        raise RuntimeError(f"panel status {st}")
    rem, limit = num(d.get("remainingGb")), num(d.get("limitGb"))
    if d.get("status") != "active" or rem <= 0 or expired(d.get("expiresAt")):
        return {"state": "finished"}
    if limit <= 0:
        raise RuntimeError("panel returned no limitGb")
    if rem < MIN_GB:
        return {"state": "low"}
    if MAX_GB and rem > MAX_GB:
        return {"state": "high"}
    rows = db("SELECT ts FROM spins2 WHERE cid=? AND state='done' ORDER BY ts DESC LIMIT 1", [cid])["rows"]
    if rows and time.time() - rows[0]["ts"] < COOLDOWN:
        return {"state": "cooldown", "wait_h": round((COOLDOWN - (time.time() - rows[0]["ts"])) / 3600, 1)}
    return {"state": "ok", "R": rem, "limit": limit, "d": d}


def band_for(p):
    return next(b for b in BANDS if p <= b["hi"])


def loss_target(R, lose_pct):
    return max(round(R * (1 - lose_pct / 100), 3), 0.01)


def plan_days(cid, d):
    """Days of validity to give back on revive: 0 = no expiry. Raises Retry if it cannot be read."""
    if "expiresAt" in d:
        iso = d["expiresAt"]
    else:                                   # single-config response has no expiry: read it from the list
        found, iso = False, None
        for page in range(1, 11):
            st, ld = api("GET", f"/configs?status=active&limit=500&page={page}")
            if st != 200:
                break
            for c in ld.get("configs", []):
                if isinstance(c, dict) and c.get("id") == cid:
                    found, iso = True, c.get("expiresAt")
            if found or not ld.get("hasMore"):
                break
        if not found:
            raise Retry("expiry unknown")
    if not iso:
        return 0
    dt = parse_iso(iso)
    if not dt:
        raise Retry("expiry unreadable")
    sec = (dt - datetime.now(timezone.utc)).total_seconds()
    if sec <= 0:
        raise Retry("expired")
    return max(1, math.ceil(sec / 86400))


@app.post("/api/lookup")
def lookup():
    if rate_limited():
        return jsonify(ok=False, error="درخواست زیاد بود، کمی بعد دوباره امتحان کن."), 429
    body = request.get_json(silent=True)
    cid = parse_id(body.get("link") if isinstance(body, dict) else None)
    if not cid:
        return jsonify(ok=False, error="لینک اشتراک معتبر نیست."), 400
    try:
        if get_pending(cid):
            return jsonify(ok=True, state="pending")
        s = get_state(cid)
        if s["state"] != "ok":
            return jsonify(ok=True, state=s["state"], wait_h=s.get("wait_h"))
        return jsonify(ok=True, state="ok", remainingGb=round(s["R"], 2))
    except Exception as e:
        print("lookup failed:", repr(e), flush=True)
        return jsonify(ok=False, error="ارتباط با پنل برقرار نشد، دوباره تلاش کن."), 502


def settle_win(row):
    add = row["add_gb"]
    if add <= 0 or row["revived"]:                       # nothing to add, or the extend was already confirmed
        return
    st, d = api("GET", f"/configs/{row['cid']}")
    if st != 200 or d.get("status") != "active":
        raise Retry(f"get {st}")
    if num(d.get("limitGb")) >= row["limit0"] + add * 0.5:
        return                                           # applied earlier (response was lost): never extend twice
    st, d = api("POST", f"/configs/{row['cid']}/extend", json={"gb": add})
    if st != 200:
        raise Retry(f"extend {st} {str(d)[:120]}")
    safe_save(row["id"], revived=1)                      # win rows reuse this flag as "extend confirmed"


def settle_loss(row):
    cid, target, days = row["cid"], row["target"], row["days"]
    tol = max(0.03, target * 0.01)
    gbp = row["gb_param"] or target
    revived = bool(row["revived"])
    for _ in range(6):
        st, d = api("GET", f"/configs/{cid}")
        if st == 200 and d.get("status") == "active":
            r = num(d.get("remainingGb"))
            if abs(r - target) <= tol or (not revived and r < target):
                break                                    # done (or usage already below the target)
            if revived and r < target:                   # revived with too little: top up
                st, d = api("POST", f"/configs/{cid}/extend", json={"gb": round(target - r, 3)})
                if st != 200:
                    raise Retry(f"extend {st} {str(d)[:120]}")
                continue
            if revived:                                  # revived with too much: correct and redo
                gbp = gbp + (target - r)
                if gbp <= 0.001:
                    raise Retry("bad correction")
                save(row["id"], gb_param=gbp)
            st, d = api("DELETE", f"/configs/{cid}")
            if st not in (200, 404):
                raise Retry(f"delete {st} {str(d)[:120]}")
        elif st in (200, 404):                           # deleted/inactive -> bring it back
            body = {"gb": round(gbp, 3)}
            if days > 0:
                body["days"] = days
            st, d = api("POST", f"/configs/{cid}/revive", json=body)
            if st != 200:
                raise Retry(f"revive {st} {str(d)[:120]}")
            revived = True
            save(row["id"], revived=1, gb_param=gbp)
        else:
            raise Retry(f"get {st}")
    else:
        raise Retry("could not settle volume")
    if days == 0:
        st, d = api("PUT", f"/configs/{cid}/expiry", json={"noExpiry": True})
        if st != 200:
            raise Retry(f"expiry {st} {str(d)[:120]}")


def settle(row):
    try:
        (settle_win if row["win"] else settle_loss)(row)
        save(row["id"], state="done", ts=time.time(), detail="ok", lock_until=0)
        return True
    except Retry as e:
        safe_save(row["id"], detail=str(e)[:200], lock_until=0)
    except Exception as e:                               # never leave the request hanging
        safe_save(row["id"], detail=("error " + str(e))[:200], lock_until=0)
    return False


def create_pending(cid, win, p, m, R, limit, add_gb, target, days):
    """Atomically store the outcome. False if another spin is pending (unique index)."""
    now = time.time()
    try:
        r = db("""INSERT INTO spins2(cid,ts,win,p,mult,gb,limit0,add_gb,target,days,state,ip,lock_until)
                  SELECT ?,?,?,?,?,?,?,?,?,?,'pending',?,0
                  WHERE NOT EXISTS (SELECT 1 FROM spins2 WHERE cid=? AND state='done' AND ts>?)""",
               [cid, now, int(win), p, m, R, limit, add_gb, target, days, client_ip(),
                cid, now - max(COOLDOWN, MIN_GAP)])
    except DBError as e:
        if "UNIQUE" in str(e).upper():
            return False
        raise
    return r["affected"] == 1


def claim(rid):
    """Take the short lease on a pending spin so two requests never settle it at once."""
    now = time.time()
    r = db("UPDATE spins2 SET lock_until=? WHERE id=? AND state='pending' AND COALESCE(lock_until,0)<?",
           [now + LEASE, rid, now])
    return r["affected"] == 1


@app.post("/api/spin")
def spin():
    if rate_limited(8):
        return jsonify(ok=False, error="درخواست زیاد بود، کمی بعد دوباره امتحان کن."), 429
    body = request.get_json(silent=True)
    body = body if isinstance(body, dict) else {}
    cid, pw = parse_id(body.get("link")), body.get("p")
    if not cid or body.get("confirm") is not True:
        return jsonify(ok=False, error="ابتدا لینک را وارد و شرایط را تأیید کن."), 400
    try:
        row = get_pending(cid)
        if row is None:
            if type(pw) is not int or not 1 <= pw <= 100:
                return jsonify(ok=False, error="درصد شانس باید عدد طبیعی بین ۱ تا ۱۰۰ باشه."), 400
            s = get_state(cid)
            if s["state"] != "ok":
                return jsonify(ok=False, error="این کانفیگ الان نمی‌تونه بچرخونه.", state=s["state"]), 409
            b = band_for(pw)
            p, m = pw, b["m"]
            R = s["R"]
            win = _rng.random() * 100 < p
            days = 0 if win else plan_days(cid, s["d"])
            create_pending(cid, win, p, m, R, s["limit"], round(R * (m - 1), 3),
                           loss_target(R, LOSS[p - 1]), days)
            row = get_pending(cid)
            if row is None:                              # a spin of this config finished a moment ago
                return jsonify(ok=False, error="این کانفیگ الان نمی‌تونه بچرخونه.", state="cooldown"), 409
        if not claim(row["id"]):
            return jsonify(ok=False, error="چرخش قبلی هنوز در حال اعمال شدنه؛ چند ثانیه بعد دوباره امتحان کن."), 409
    except Retry:
        return jsonify(ok=False, error="زمان کانفیگ از پنل خوانده نشد؛ چیزی تغییر نکرد، دوباره امتحان کن."), 502
    except Exception as e:
        print("spin failed:", repr(e), flush=True)
        return jsonify(ok=False, error="ارتباط با پنل برقرار نشد، دوباره تلاش کن."), 502
    if not settle(row):
        return jsonify(ok=False, error="خطای موقت پنل. دوباره بزن؛ نتیجهٔ همین چرخش اعمال می‌شه."), 502
    win = bool(row["win"])
    return jsonify(ok=True, win=win, p=row["p"], oldGb=round(row["gb"], 2),
                   newGb=round(row["gb"] * row["mult"], 2) if win else round(row["target"], 2))


@app.errorhandler(Exception)
def on_error(e):
    if isinstance(e, HTTPException):
        return e
    print("unhandled error:", repr(e), flush=True)
    return jsonify(ok=False, error="خطای داخلی، دوباره تلاش کن."), 500


LOGO_BYTES = base64.b64decode(
    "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"
    "exdmGVsMlr9alSkrTkqBBTnfc7Yp/oSLB4Z2WY4/cUuyHVBbzyQUNIbTnAGdyck/QCueY+oLvGSEMy30I6BKVHHwpOZcLnc0pXLf"
    "fdaBwOcnlz+WaanHKETGrjhPadcrpf8AwCc036F8o7Lpna91sHCDUpF71VcBzJEtwO48OZxSv51V7Pr2Vo/iHeZbZWqJImPJkMg+"
    "2krJz7xnI/61RI8qfbkHsVvMtuEZKcgK8KbKS9If5hzuOrVnxKifzNLDjBbBCyMWewk343R4wSEzTPksWyANtyAAXTGudTt3PQd5"
    "SypJZfjFaVIGysqCs+8neqxZr2W+DkuCScLiSf8AmV/hWMpl3J+KphLkgx0jlKEk8oHhiiInzvspjpecTHUOXkBOPMUfN7QxSTGU"
    "RkAxltuZ39EDD7NtigEIdo8P8BZarwn4irhRl6enrC4Tuew7TcJJ6oPkfz99PeNF5NzRYFlRy2+718wn/CsWSiREcSUpWhZ3TsQf"
    "eKVclzphTzuPPcm4BJVg+NCtx29AaORt3ZWPIEFFnAYRXiujy1JHMggnv3rpLWkifqKLHYg3dVsfjvFZc9f108uMer86zy9aWvj1"
    "tkiVqz7WylBcU0rtSF8o5gN9u6szN+uffMkf+YaKu8XB1CkqlvkEYI5zuKLq8coqnac6N9yLZOsNOCposDmo2tZG9th/iL+K27R8"
    "/t+GqbWHuUS25DRWQSE8xIzjvxVPd4ZhKSReoylAZA7BYzWftXecw2ltqS8htPRKVkAfCn0G+3Zb6G0Sn1qUQAkKyTVf8VoKmOOK"
    "oicS0WuCr48MqKZ8kkDwNsknJb76OukY7ct/Ud0wi22ppUx9au4gEpT79iffjxrIOJ+r5GstVXG5vn1pTyl8oOyU/dSPIDA+Favq"
    "6+yNAcLIOk1uJbut4ULhOQkYU03gdm2rzOOfHhy+JrnVxwvOqcPUmoxSRtLTNpWanXp+T5WV9E0zTOndoMggopoaBVZcpuvA0NFF"
    "CK5UoFb0LLhaWCDjz8K8aIRUglpuF7XIrX9C6hhXi3O6evK0iI/uy6vcMO9x/dPQ/PqKpWsdHTNK3Fxh9shoq9VXXHln6g94qvwp"
    "i4zqVJOCDW26avlv11Zk2O7qR9qCeSO+s45h3NqPd+E93TodtjTujxqmFPIbTMHuniOHr/3PzNfhsxnYLxu+IcD+4fXx4rD2loZc"
    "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"
    "dL//2Q=="
)


@app.get("/logo.jpg")
def logo():
    return Response(LOGO_BYTES, mimetype="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/probe")
def probe():
    """Admin test: extends a TEST config by 10, 20, 30... MB, one step at a time, until the panel really adds volume."""
    key = request.args.get("key", "")
    if not ADMIN_KEY or not secrets.compare_digest(key.encode(), ADMIN_KEY.encode()):
        return jsonify(ok=False, error="disabled"), 404
    cid = parse_id(request.args.get("link"))
    if not cid:
        return jsonify(ok=False, error="bad link"), 400
    st, d = api("GET", f"/configs/{cid}")
    if st != 200:
        return jsonify(ok=False, error=f"get {st}"), 502
    prev, steps, found = num(d.get("limitGb")), [], None
    for mb in PROBE_MB:
        est, ed = api("POST", f"/configs/{cid}/extend", json={"gb": round(mb / 1000, 3)})
        gst, gd = api("GET", f"/configs/{cid}")
        now = num(gd.get("limitGb")) if gst == 200 else None
        added = round((now - prev) * 1000, 2) if now is not None else None
        steps.append({"tried_mb": mb, "extend_status": est, "added_mb": added,
                      "error": None if est == 200 else str(ed)[:120]})
        if est != 200 or now is None:
            break
        prev = now
        if added and added > 0:
            found = mb
            break
    resp = jsonify(ok=True, first_mb_that_registered=found, steps=steps)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/healthz")
def health():
    return "ok"


@app.get("/dbcheck")
def dbcheck():
    """Open this in a browser to confirm the Turso connection works (also creates the tables)."""
    try:
        db("SELECT 1 AS n")
        resp = jsonify(ok=True, db="connected")
    except Exception as e:
        print("dbcheck failed:", repr(e), flush=True)
        resp = jsonify(ok=False, db="error")
        resp.status_code = 500
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/")
def index():
    cfg = json.dumps({"shop": SHOP, "tag": TAGLINE, "logo": LOGO, "bands": BANDS, "loss": LOSS, "rtp": round((1 - EDGE) * 100, 1)}).replace("<", "\\u003c")
    return Response(PAGE.replace("__CFG__", cfg), mimetype="text/html")


PAGE = r"""<!doctype html><html lang="fa" dir="rtl" data-theme="dark"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"><meta name="theme-color" content="#0d0e12">
<title>گردونه شانس</title>
<link rel="icon" href="/logo.jpg"><link rel="apple-touch-icon" href="/logo.jpg">
<link href="https://fonts.googleapis.com/css2?family=Vazirmatn:wght@400;500;700;800&display=swap" rel="stylesheet">
<style>
@font-face{font-family:IRANYekanXVF;src:url("https://skytunnel.covsl.shop/IRANYekanXVF.woff") format("woff");font-weight:100 900;font-display:swap}
:root{--canvas:#0d0e12;--surf:#16171c;--sunk:#1f2127;--ink:#f2f3f6;--ink2:#b9bcc6;--mute:#7e828e;--line:rgba(255,255,255,.07);
--acc:#667dff;--acc2:#4d4dff;--acc-rgb:102,125,255;--ok:#2fd18b;--bad:#ff5d6c;--gold:#ffc861;
--ok-soft:rgba(47,209,139,.11);--bad-soft:rgba(255,93,108,.11);--ok-ink:#5be3a8;--bad-ink:#ff8d98;
--r-group:28px;--r-tile:18px;--ease:cubic-bezier(.2,.9,.3,1);color-scheme:dark}
html[data-theme=light]{--canvas:#f3f4f7;--surf:#fff;--sunk:#eceef2;--ink:#15161b;--ink2:#4a4e5a;--mute:#868b97;--line:rgba(21,22,27,.07);
--ok:#1f9d63;--bad:#d64560;--ok-soft:rgba(31,157,99,.11);--bad-soft:rgba(214,69,96,.1);--ok-ink:#177a4d;--bad-ink:#b83450;color-scheme:light}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html{background:var(--canvas)}
body{margin:0;min-height:100vh;background:var(--canvas);color:var(--ink);font-family:IRANYekanXVF,Vazirmatn,Tahoma,sans-serif;font-size:15px;line-height:1.7;
-webkit-font-smoothing:antialiased;overflow-x:clip;padding:max(10px,env(safe-area-inset-top)) 14px calc(28px + env(safe-area-inset-bottom))}
main{width:100%;max-width:440px;margin:0 auto;display:grid;grid-template-columns:minmax(0,1fr);gap:14px}
button{font:inherit;border:0;background:none;color:inherit;cursor:pointer}
.top{position:sticky;top:10px;z-index:20;display:flex;align-items:center;gap:10px;padding:7px 8px 7px 14px;border-radius:999px;border:1px solid var(--line);
background:color-mix(in srgb,var(--surf) 84%,transparent);-webkit-backdrop-filter:blur(16px);backdrop-filter:blur(16px)}
.logo{width:36px;height:36px;border-radius:12px;display:grid;place-items:center;font-weight:800;color:#fff;overflow:hidden;flex:0 0 auto;
background:linear-gradient(135deg,color-mix(in srgb,var(--acc) 78%,#fff),var(--acc) 45%,color-mix(in srgb,var(--acc) 70%,#000))}
.logo img{width:100%;height:100%;object-fit:cover}
.who{min-width:0;line-height:1.3}.who b{display:block;font-weight:700;font-size:15px}.who span{display:block;font-size:11.5px;color:var(--mute)}
.sp{flex:1}
.cap{width:38px;height:38px;border-radius:50%;display:grid;place-items:center;background:var(--sunk);color:var(--ink2);transition:transform .15s}
.cap:active{transform:scale(.92)}.cap svg{width:18px;height:18px;stroke:currentColor;fill:none;stroke-width:1.7;stroke-linecap:round;stroke-linejoin:round}
.cap.off .wv{display:none}
.hello{padding:6px 6px 0}.hello span{display:block;font-size:13px;color:var(--mute)}.hello h1{margin:0;font-size:25px;font-weight:700;letter-spacing:-.01em}
.stage{position:relative;border-radius:var(--r-group);border:1px solid var(--line);padding:6px 6px 14px;overflow:hidden;
background:radial-gradient(120% 80% at 50% 38%,rgba(var(--acc-rgb),.2),transparent 62%),radial-gradient(60% 40% at 50% 100%,rgba(var(--acc-rgb),.12),transparent 70%),var(--surf)}
.stage::before{content:"";position:absolute;inset:0;background-image:radial-gradient(rgba(255,255,255,.07) 1px,transparent 1.4px);background-size:22px 22px;
-webkit-mask-image:radial-gradient(70% 60% at 50% 40%,#000,transparent);mask-image:radial-gradient(70% 60% at 50% 40%,#000,transparent);opacity:.7;pointer-events:none}
html[data-theme=light] .stage::before{background-image:radial-gradient(rgba(0,0,0,.08) 1px,transparent 1.4px)}
#w{position:relative;display:block;width:100%;max-width:400px;aspect-ratio:1;margin:0 auto;touch-action:manipulation}
.stage.shake{animation:shake .5s var(--ease)}
@keyframes shake{10%,90%{transform:translateX(-2px)}20%,80%{transform:translateX(4px)}30%,50%,70%{transform:translateX(-7px)}40%,60%{transform:translateX(7px)}}
.hint{position:relative;text-align:center;font-size:12.5px;color:var(--mute);margin:-6px 12px 0}
.hint b{color:var(--ink2);font-weight:600}
.card{min-width:0;background:var(--surf);border:1px solid var(--line);border-radius:var(--r-group);padding:18px}
label.f{display:block;font-size:13px;color:var(--mute);margin:0 2px 8px}
.inp{display:flex;align-items:center;gap:8px;height:52px;padding:0 6px 0 16px;border-radius:var(--r-tile);background:var(--sunk);box-shadow:inset 0 0 0 1.5px transparent;transition:box-shadow .15s}
.inp:focus-within{box-shadow:inset 0 0 0 1.5px var(--acc)}
.inp input{flex:1;min-width:0;height:100%;border:0;outline:0;background:none;color:var(--ink);font:inherit;font-size:14px;direction:ltr;text-align:left}
.inp input::placeholder{color:var(--mute);text-align:right;direction:rtl}
.inp button{height:38px;padding:0 14px;border-radius:999px;background:color-mix(in srgb,var(--ink) 9%,transparent);font-size:13px;color:var(--ink2)}
.btn{display:flex;align-items:center;justify-content:center;gap:8px;width:100%;height:50px;margin-top:12px;border-radius:999px;font-weight:600;font-size:15px;color:#fff;
background:linear-gradient(135deg,color-mix(in srgb,var(--acc) 78%,#fff),var(--acc) 45%,color-mix(in srgb,var(--acc) 70%,#000));transition:transform .12s,opacity .15s,filter .15s}
.btn:active:not(:disabled){transform:scale(.985);filter:brightness(.92)}.btn:disabled{opacity:.42;cursor:not-allowed}
.btn.soft{background:var(--sunk);color:var(--ink)}
.btn.go{height:58px;font-size:17px;font-weight:700;margin-top:16px;box-shadow:0 12px 30px -10px rgba(var(--acc-rgb),.75)}
.btn.go:not(:disabled){animation:glow 2.2s ease-in-out infinite}
@keyframes glow{50%{box-shadow:0 14px 40px -8px rgba(var(--acc-rgb),.95),0 0 0 6px rgba(var(--acc-rgb),.12)}}
.msg{border-radius:var(--r-tile);padding:12px 16px;font-size:13.5px;margin-top:14px}
.msg.good{background:var(--ok-soft);color:var(--ok-ink)}.msg.bad{background:var(--bad-soft);color:var(--bad-ink)}
.vol{display:flex;align-items:center;gap:12px;margin-top:14px;padding:12px 14px;border-radius:var(--r-tile);background:var(--sunk)}
.tile{width:40px;height:40px;border-radius:13px;display:grid;place-items:center;background:rgba(var(--acc-rgb),.16);color:var(--acc);flex:0 0 auto}
.tile svg{width:20px;height:20px;stroke:currentColor;fill:none;stroke-width:1.7;stroke-linecap:round;stroke-linejoin:round}
.vol span{font-size:12.5px;color:var(--mute);display:block;line-height:1.4}.vol b{font-size:20px;font-weight:700;letter-spacing:-.02em}.vol small{font-size:13px;color:var(--ink2);margin-right:4px}
.hide{display:none!important}
.pick{margin-top:18px}
.num{display:flex;align-items:center;gap:12px}
.st{width:54px;height:54px;border-radius:18px;font-size:26px;line-height:1;background:var(--sunk);color:var(--ink);transition:transform .12s,background .15s;display:grid;place-items:center}
.st:active:not(:disabled){transform:scale(.9)}.st:disabled{opacity:.4}
.mid{flex:1;text-align:center}.mid label{display:block;font-size:12.5px;color:var(--mute)}
.big{display:inline-flex;align-items:baseline;justify-content:center;gap:2px;direction:rtl}
#pv{width:104px;height:56px;border:0;outline:0;background:none;text-align:center;font:inherit;font-size:44px;font-weight:700;color:var(--ink);letter-spacing:-.03em;padding:0}
.pc{font-size:24px;font-weight:700;color:var(--mute)}
input[type=range]{-webkit-appearance:none;appearance:none;width:100%;height:34px;background:transparent;margin:10px 0 2px;direction:rtl;touch-action:pan-y}
input[type=range]::-webkit-slider-runnable-track{height:10px;border-radius:99px;background:linear-gradient(to left,var(--acc) var(--pct,17%),var(--sunk) var(--pct,17%))}
input[type=range]::-moz-range-track{height:10px;border-radius:99px;background:linear-gradient(to left,var(--acc) var(--pct,17%),var(--sunk) var(--pct,17%))}
input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;width:30px;height:30px;border-radius:50%;margin-top:-10px;background:#fff;border:0;box-shadow:0 0 0 7px rgba(var(--acc-rgb),.28),0 4px 12px rgba(0,0,0,.45)}
input[type=range]::-moz-range-thumb{width:30px;height:30px;border-radius:50%;background:#fff;border:0;box-shadow:0 0 0 7px rgba(var(--acc-rgb),.28),0 4px 12px rgba(0,0,0,.45)}
input[type=range]:focus-visible{outline:2px solid rgba(var(--acc-rgb),.7);outline-offset:4px;border-radius:12px}
.chips{display:flex;gap:8px;overflow-x:auto;margin:8px -18px 0;padding:6px 18px 8px;scrollbar-width:none;scroll-snap-type:x proximity}.chips::-webkit-scrollbar{display:none}
.chip{flex:0 0 auto;min-width:64px;padding:8px 8px 7px;border-radius:16px;background:var(--sunk);box-shadow:inset 0 0 0 1px var(--line);text-align:center;scroll-snap-align:center;transition:box-shadow .15s,background .15s,transform .12s}
.chip b{display:block;font-size:15px;font-weight:700;color:var(--ink);line-height:1.5}.chip small{display:block;font-size:11px;color:var(--mute);line-height:1.4}
.chip:active:not(:disabled){transform:scale(.95)}
.chip[aria-pressed=true]{box-shadow:inset 0 0 0 1.5px var(--acc);background:color-mix(in srgb,var(--acc) 13%,transparent)}
.out{display:grid;gap:10px;margin-top:10px}
.o{border-radius:var(--r-tile);padding:12px 16px 14px}.o.w{background:var(--ok-soft);color:var(--ok-ink)}.o.l{background:var(--bad-soft);color:var(--bad-ink)}
.o em{display:block;font-style:normal;font-size:11.5px;opacity:.75;line-height:1.5}
.o b{display:block;font-size:14.5px;font-weight:600;line-height:1.6}
.bar{display:block;height:6px;border-radius:99px;background:rgba(127,127,127,.18);margin-top:9px;overflow:hidden}
.bar u{display:block;height:100%;width:0;border-radius:inherit;background:currentColor;transition:width .5s var(--ease);float:right}
.chk{display:flex;gap:12px;align-items:flex-start;margin-top:16px;font-size:13px;color:var(--ink2);cursor:pointer;line-height:1.8}
.chk input{appearance:none;-webkit-appearance:none;flex:0 0 auto;width:24px;height:24px;margin:2px 0 0;border-radius:8px;background:var(--sunk);box-shadow:inset 0 0 0 1.5px var(--line);position:relative;transition:background .15s}
.chk input:checked{background:var(--acc)}
.chk input:checked::after{content:"";position:absolute;left:8px;top:4px;width:6px;height:11px;border:solid #fff;border-width:0 2.5px 2.5px 0;transform:rotate(45deg)}
.foot{text-align:center;font-size:12px;color:var(--mute);padding:4px 0}
#fx{position:fixed;inset:0;width:100%;height:100%;pointer-events:none;z-index:60}
.veil{position:fixed;inset:0;z-index:70;background:rgba(5,6,10,.62);-webkit-backdrop-filter:blur(6px);backdrop-filter:blur(6px);display:flex;align-items:flex-end;justify-content:center;padding:14px;animation:fade .3s}
.sheet{width:100%;max-width:440px;background:var(--surf);border:1px solid var(--line);border-radius:32px;padding:28px 22px 20px;text-align:center;animation:up .55s var(--ease);position:relative;overflow:hidden}
.sheet::before{content:"";position:absolute;inset:-40% -20% auto;height:260px;background:radial-gradient(closest-side,var(--halo),transparent);opacity:.55;pointer-events:none}
.sheet.w{--halo:rgba(47,209,139,.55)}.sheet.l{--halo:rgba(255,93,108,.45)}
.badge{position:relative;width:76px;height:76px;margin:0 auto 12px;border-radius:50%;display:grid;place-items:center;color:#fff}
.sheet.w .badge{background:linear-gradient(135deg,#59e8ad,#17a36a);box-shadow:0 0 0 8px rgba(47,209,139,.16),0 14px 34px -8px rgba(47,209,139,.7)}
.sheet.l .badge{background:linear-gradient(135deg,#ff8794,#d83a4e);box-shadow:0 0 0 8px rgba(255,93,108,.14),0 14px 34px -8px rgba(255,93,108,.6)}
.badge svg{width:38px;height:38px;stroke:#fff;fill:none;stroke-width:2.6;stroke-linecap:round;stroke-linejoin:round}
.sheet h2{position:relative;margin:0;font-size:30px;font-weight:800;letter-spacing:-.02em}
.sheet.w h2{color:var(--ok-ink)}.sheet.l h2{color:var(--bad-ink)}
.flow{position:relative;display:flex;align-items:center;justify-content:center;gap:14px;margin:16px 0 6px}
.flow div{min-width:92px;padding:10px 12px;border-radius:var(--r-tile);background:var(--sunk)}
.flow span{display:block;font-size:11.5px;color:var(--mute);line-height:1.5}.flow b{font-size:22px;font-weight:700;letter-spacing:-.02em}
.flow div.n{background:color-mix(in srgb,var(--acc) 14%,transparent);box-shadow:inset 0 0 0 1.5px rgba(var(--acc-rgb),.5)}
.flow svg{width:22px;height:22px;stroke:var(--mute);fill:none;stroke-width:2;stroke-linecap:round;stroke-linejoin:round;transform:scaleX(-1)}
.sheet p{position:relative;margin:10px 0 0;font-size:13px;color:var(--ink2)}
@keyframes fade{from{opacity:0}}@keyframes up{from{transform:translateY(60px) scale(.96);opacity:0}}
@media (prefers-reduced-motion:reduce){.btn.go:not(:disabled){animation:none}.stage.shake{animation:none}.sheet{animation:none}}
/* ---- v2 look ---- */
body{background:transparent}
body::before{content:"";position:fixed;inset:-25%;z-index:-1;pointer-events:none;background:radial-gradient(38% 32% at 18% 12%,rgba(var(--acc-rgb),.30),transparent 70%),radial-gradient(34% 30% at 88% 28%,rgba(255,92,200,.15),transparent 70%),radial-gradient(46% 38% at 50% 100%,rgba(47,209,139,.13),transparent 70%);animation:drift 20s ease-in-out infinite alternate}
html[data-theme=light] body::before{opacity:.55}
@keyframes drift{to{transform:translate3d(3%,-2%,0) scale(1.08) rotate(2deg)}}
.logo{border-radius:50%;background:#05070d;box-shadow:0 0 0 1.5px rgba(var(--acc-rgb),.6),0 0 20px rgba(var(--acc-rgb),.5)}
.top{box-shadow:0 12px 40px -22px rgba(var(--acc-rgb),.8)}
.hello h1{font-size:30px;font-weight:800;background:linear-gradient(100deg,var(--ink) 20%,var(--acc) 50%,var(--ink) 80%);background-size:220% 100%;-webkit-background-clip:text;background-clip:text;-webkit-text-fill-color:transparent;animation:shine 6s linear infinite}
@keyframes shine{to{background-position:-220% 0}}
.stage{box-shadow:0 34px 90px -42px rgba(var(--acc-rgb),.85),inset 0 1px 0 rgba(255,255,255,.06)}
.card{background:color-mix(in srgb,var(--surf) 80%,transparent);-webkit-backdrop-filter:blur(16px);backdrop-filter:blur(16px);box-shadow:0 24px 60px -34px rgba(0,0,0,.7),inset 0 1px 0 rgba(255,255,255,.05)}
.chip[aria-pressed=true]{box-shadow:inset 0 0 0 1.5px var(--acc),0 10px 24px -12px rgba(var(--acc-rgb),.9)}
.o.w{box-shadow:inset 0 0 0 1px rgba(47,209,139,.18)}.o.l{box-shadow:inset 0 0 0 1px rgba(255,93,108,.18)}
main>*{animation:rise .7s var(--ease) both}main>*:nth-child(2){animation-delay:.07s}main>*:nth-child(3){animation-delay:.14s}main>*:nth-child(4){animation-delay:.21s}
@keyframes rise{from{opacity:0;transform:translateY(18px)}}
@media (prefers-reduced-motion:reduce){body::before,.hello h1,main>*{animation:none}}
</style></head><body><main>
<header class="top"><span class="logo" id="logo"></span><div class="who"><b id="shop"></b><span id="tag"></span></div><span class="sp"></span>
<button class="cap" id="snd" type="button" aria-label="صدا"><svg viewBox="0 0 24 24"><path d="M4 9.5v5h3.5L12 18.5v-13L7.5 9.5z"/><path class="wv" d="M15.5 9a4.2 4.2 0 0 1 0 6M18 6.5a8 8 0 0 1 0 11"/></svg></button>
<button class="cap" id="thm" type="button" aria-label="روشن یا تیره"><svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg></button></header>
<div class="hello"><span>شانستو امتحان کن</span><h1>گردونه شانس</h1></div>
<section class="stage" id="stage"><canvas id="w" aria-label="گردونه شانس"></canvas>
<p class="hint">شانس برد کمتر = <b>جایزه بزرگ‌تر</b> · شانس برد بیشتر = <b>ریسک باخت بیشتر</b><br>میانگین بازگشت حجمت برای همه‌ی شانس‌ها حدود <b><span id="rtp"></span>٪</b> است.</p></section>
<section class="card" id="form">
<label class="f" for="link">لینک اشتراک</label>
<div class="inp"><input id="link" type="text" placeholder="https://.../api/sub/..." autocomplete="off" spellcheck="false"><button id="paste" type="button">چسباندن</button></div>
<button class="btn" id="check" type="button">بررسی کانفیگ</button>
<div id="info" aria-live="polite"></div>
<div id="play" class="hide">
<div class="pick">
<div class="num"><button class="st" id="dec" type="button" aria-label="کمتر">&minus;</button>
<div class="mid"><label for="pv">شانس برد</label><div class="big"><input id="pv" type="text" inputmode="numeric" maxlength="3" autocomplete="off"><span class="pc">٪</span></div></div>
<button class="st" id="inc" type="button" aria-label="بیشتر">+</button></div>
<input id="rg" type="range" min="1" max="100" step="1" value="18" aria-label="شانس برد">
<div class="chips" id="bricks"></div>
<div class="out">
<div class="o w"><em>جایزه</em><b id="ow"></b><i class="bar"><u id="bw"></u></i></div>
<div class="o l"><em>ریسک</em><b id="ol"></b><i class="bar"><u id="bl"></u></i></div></div></div>
<label class="chk"><input type="checkbox" id="ok"><span>قبول دارم اگه ببازم، بخشی از حجم کانفیگم کم می‌شه و برنمی‌گرده.</span></label>
<button class="btn go" id="spin" type="button" disabled>بچرخون</button>
</div>
<div id="resume" class="hide"><button class="btn go" id="go" type="button">ادامه و اعمال نتیجه</button></div>
</section>
<div class="foot" id="foot"></div>
</main>
<canvas id="fx"></canvas>
<div class="veil hide" id="veil"><div class="sheet" id="sheet"></div></div>
<script>
const CFG=__CFG__,BANDS=CFG.bands,LOSS=CFG.loss,TAU=Math.PI*2;
const lossAt=p=>LOSS[Math.min(100,Math.max(1,Math.round(p)))-1];
const $=id=>document.getElementById(id);
const fa=n=>Number(n).toLocaleString('fa-IR',{maximumFractionDigits:2});
const root=document.documentElement,reduced=matchMedia('(prefers-reduced-motion:reduce)').matches;
const css=n=>getComputedStyle(root).getPropertyValue(n).trim();
const hx=c=>{c=c.replace('#','');if(c.length===3)c=c.split('').map(x=>x+x).join('');return[0,2,4].map(i=>parseInt(c.slice(i,i+2),16))};
const mix=(a,b,t)=>{const A=hx(a),B=hx(b);return'rgb('+A.map((v,i)=>Math.round(v+(B[i]-v)*t)).join(',')+')'};
const rgba=(a,al)=>'rgba('+hx(a).join(',')+','+al+')';
const store={get(k){try{return localStorage.getItem(k)}catch(e){return null}},set(k,v){try{localStorage.setItem(k,v)}catch(e){}}};
const FONT='IRANYekanXVF,Vazirmatn,Tahoma,sans-serif';
/* ---------- header / theme / sound ---------- */
$('shop').textContent=CFG.shop;$('tag').textContent=CFG.tag;$('foot').textContent=CFG.shop;$('rtp').textContent=fa(CFG.rtp);
if(CFG.logo){const i=new Image();i.alt='';i.src=CFG.logo;i.onerror=()=>{$('logo').textContent=CFG.shop.trim().charAt(0).toUpperCase()};$('logo').appendChild(i)}
else $('logo').textContent=CFG.shop.trim().charAt(0).toUpperCase();
let soundOn=store.get('gs')!=='0';
const syncSnd=()=>$('snd').classList.toggle('off',!soundOn);syncSnd();
$('snd').onclick=()=>{soundOn=!soundOn;store.set('gs',soundOn?'1':'0');syncSnd();if(soundOn)blip(880,.08,.05)};
if(store.get('gt')==='light')root.dataset.theme='light';
$('thm').onclick=()=>{root.dataset.theme=root.dataset.theme==='light'?'dark':'light';store.set('gt',root.dataset.theme);
document.querySelector('meta[name=theme-color]').content=css('--canvas');bdirty=true};
let AC=null;
function ac(){if(!AC){try{AC=new(window.AudioContext||window.webkitAudioContext)()}catch(e){}}if(AC&&AC.state==='suspended')AC.resume();return AC}
function blip(f,d,v,type){if(!soundOn)return;const a=ac();if(!a)return;const o=a.createOscillator(),g=a.createGain(),t=a.currentTime;
o.type=type||'triangle';o.frequency.setValueAtTime(f,t);o.frequency.exponentialRampToValueAtTime(f*.7,t+d);
g.gain.setValueAtTime(v,t);g.gain.exponentialRampToValueAtTime(.0001,t+d);o.connect(g).connect(a.destination);o.start(t);o.stop(t+d+.02)}
const buzz=p=>{try{navigator.vibrate&&navigator.vibrate(p)}catch(e){}};
/* ---------- wheel ---------- */
const S=700,C=350,RR=298,RB=274,RF=250,NB=40,PEG=360/NB;
const cv=$('w'),ctx=cv.getContext('2d'),body=document.createElement('canvas'),bg=body.getContext('2d');
let K=1,bdirty=true,P=18,shownP=18,rot=0,spd=0,mode='idle',hub=null,pAng=0,pVel=0,lastPeg=0,lastTick=0,lastT=0,lastDraw=0,modeT=0;
function fit(){const w=cv.clientWidth||360,d=Math.min(window.devicePixelRatio||1,2.5);cv.width=cv.height=body.width=body.height=Math.round(w*d);K=cv.width/S;bdirty=true}
addEventListener('resize',fit);
const ring=(g,r)=>{g.beginPath();g.arc(C,C,r,0,TAU);g.stroke()};
function slice(g,d0,d1,col){const a=(d0-90)*Math.PI/180,b=(d1-90)*Math.PI/180,gr=g.createRadialGradient(C,C,60,C,C,RF);
gr.addColorStop(0,mix(col,'#000000',.6));gr.addColorStop(.65,mix(col,'#000000',.22));gr.addColorStop(1,col);
g.beginPath();g.moveTo(C,C);g.arc(C,C,RF,a,b);g.closePath();g.fillStyle=gr;g.fill()}
function label(g,mid,l1,l2,col){g.save();g.translate(C,C);g.rotate(mid*Math.PI/180);g.textAlign='center';g.textBaseline='middle';g.fillStyle=col;
g.shadowColor='rgba(0,0,0,.45)';g.shadowBlur=8;g.font='800 40px '+FONT;g.fillText(l1,0,-RF*.66);
if(l2){g.font='700 24px '+FONT;g.globalAlpha=.9;g.fillText(l2,0,-RF*.66+38)}g.restore()}
function drawBody(){const g=bg;g.setTransform(K,0,0,K,0,0);g.clearRect(0,0,S,S);
const ok=css('--ok'),bad=css('--bad'),sunk=css('--sunk'),can=css('--canvas');
const rg=g.createLinearGradient(C-RR,C-RR,C+RR,C+RR);const A=mix(sunk,'#ffffff',.2),B=mix(can,'#000000',.45);
rg.addColorStop(0,A);rg.addColorStop(.5,B);rg.addColorStop(1,A);
g.beginPath();g.arc(C,C,RR,0,TAU);g.fillStyle=rg;g.fill();
g.lineWidth=2;g.strokeStyle='rgba(255,255,255,.2)';ring(g,RR-1);
g.lineWidth=4;g.strokeStyle='rgba(0,0,0,.5)';ring(g,RF+9);
for(let i=0;i<NB;i++){const a=i*TAU/NB-Math.PI/2;g.beginPath();g.arc(C+Math.cos(a)*RB,C+Math.sin(a)*RB,11,0,TAU);g.fillStyle='rgba(0,0,0,.55)';g.fill();
g.lineWidth=1.5;g.strokeStyle='rgba(255,255,255,.12)';g.stroke()}
const gw=shownP/100*360,mid=90,s=mid-gw/2,e=mid+gw/2,full=shownP>=99.95;
slice(g,full?0:s,full?360:e,ok);if(!full)slice(g,e,s+360,bad);
if(!full){for(const d of[s,e]){const a=(d-90)*Math.PI/180;g.beginPath();g.moveTo(C+Math.cos(a)*64,C+Math.sin(a)*64);g.lineTo(C+Math.cos(a)*RF,C+Math.sin(a)*RF);
g.lineWidth=10;g.strokeStyle='rgba(255,255,255,.14)';g.stroke();g.lineWidth=3.5;g.strokeStyle='rgba(255,255,255,.92)';g.stroke()}}
g.strokeStyle='rgba(255,255,255,.3)';g.lineWidth=3;ring(g,RF-1);
for(let i=0;i<100;i++){const a=(i*3.6-90)*Math.PI/180,L=i%10===0?24:11;g.beginPath();g.moveTo(C+Math.cos(a)*(RF-5),C+Math.sin(a)*(RF-5));
g.lineTo(C+Math.cos(a)*(RF-5-L),C+Math.sin(a)*(RF-5-L));g.lineWidth=i%10===0?3:1.8;g.strokeStyle='rgba(255,255,255,'+(i%10===0?.8:.38)+')';g.stroke()}
g.lineWidth=1.5;g.strokeStyle='rgba(255,255,255,.1)';ring(g,RF*.52);
const b=BANDS.find(x=>Math.round(shownP)<=x.hi)||BANDS[BANDS.length-1],lL=lossAt(shownP);
if(gw>=44)label(g,mid,'برد',b.m>1?'×'+fa(b.m):'','#fff');
if(!full&&360-gw>=44)label(g,mid+180,'باخت',lL>0?'−'+fa(lL)+'٪':'','#fff');
bdirty=false}
function drawPointer(g){g.save();g.translate(C,28);g.rotate(pAng);
g.shadowColor='rgba(0,0,0,.55)';g.shadowBlur=14;g.shadowOffsetY=6;
const gr=g.createLinearGradient(-20,0,20,90);gr.addColorStop(0,mix(css('--acc'),'#ffffff',.5));gr.addColorStop(.5,css('--acc'));gr.addColorStop(1,mix(css('--acc'),'#000000',.35));
g.beginPath();g.moveTo(-19,2);g.quadraticCurveTo(-21,40,0,86);g.quadraticCurveTo(21,40,19,2);g.arc(0,2,19,0,Math.PI,true);g.closePath();g.fillStyle=gr;g.fill();
g.shadowColor='transparent';g.lineWidth=2.5;g.strokeStyle='rgba(255,255,255,.55)';g.stroke();
g.beginPath();g.arc(0,2,7,0,TAU);g.fillStyle='rgba(255,255,255,.95)';g.fill();g.restore()}
function lit(i,t){if(mode==='win')return .55+.45*Math.sin(t/110+i*.55);if(mode==='lose')return .22+.22*Math.sin(t/380);
if(mode==='wait'||mode==='spin')return((i+Math.floor(t/65))%2)?1:.22;return((i+Math.floor(t/150))%5===0)?1:.16}
function frame(t){requestAnimationFrame(frame);if(document.hidden)return;
const dt=Math.min(.05,(t-lastT)/1000||.016);lastT=t;
if(mode==='wait'){spd=Math.min(1500,spd+dt*1900);rot+=spd*dt}
const busyAnim=mode==='wait'||mode==='spin'||mode==='win'||mode==='lose';
const tw=Math.abs(P-shownP)>.02;if(tw){shownP+=(P-shownP)*Math.min(1,dt*14);bdirty=true}else if(shownP!==P){shownP=P;bdirty=true}
if(!busyAnim&&!tw&&!bdirty&&(reduced||t-lastDraw<33))return;
if(!busyAnim&&!tw&&!bdirty&&Math.abs(pAng)<.002&&t-lastDraw<33)return;
lastDraw=t;
/* pegs hitting pointer */
const pc=Math.floor(rot/PEG);if(pc!==lastPeg){const n=Math.min(3,Math.abs(pc-lastPeg));lastPeg=pc;
pVel-=Math.min(14,5+Math.abs(spd||0)/160);if(t-lastTick>34){lastTick=t;blip(1500+Math.random()*250,.035,.05,'square')}}
pVel+=(-300*pAng-13*pVel)*dt;pAng+=pVel*dt;pAng=Math.max(-.75,Math.min(.2,pAng));
if(bdirty)drawBody();
ctx.setTransform(1,0,0,1,0,0);ctx.clearRect(0,0,cv.width,cv.height);ctx.setTransform(K,0,0,K,0,0);
const acc=css('--acc'),ok=css('--ok'),bad=css('--bad');
const gc=mode==='win'?ok:mode==='lose'?bad:acc,ga=mode==='idle'?.22:mode==='win'?.5+.2*Math.sin(t/140):.4;
const gl=ctx.createRadialGradient(C,C,RR-20,C,C,RR+52);gl.addColorStop(0,rgba(gc,ga));gl.addColorStop(1,rgba(gc,0));
ctx.fillStyle=gl;ctx.beginPath();ctx.arc(C,C,RR+52,0,TAU);ctx.fill();
ctx.save();ctx.translate(C,C);ctx.rotate(rot*Math.PI/180);ctx.drawImage(body,-C,-C,S,S);ctx.restore();
const bc=mode==='win'?ok:mode==='lose'?bad:acc;
for(let i=0;i<NB;i++){const a=rot*Math.PI/180+i*TAU/NB-Math.PI/2,x=C+Math.cos(a)*RB,y=C+Math.sin(a)*RB,L=lit(i,t);
if(L>.08){const r=ctx.createRadialGradient(x,y,0,x,y,26);r.addColorStop(0,rgba(bc,.85*L));r.addColorStop(1,rgba(bc,0));
ctx.fillStyle=r;ctx.beginPath();ctx.arc(x,y,26,0,TAU);ctx.fill()}
ctx.beginPath();ctx.arc(x,y,6.5,0,TAU);ctx.fillStyle=L>.5?'rgba(255,255,255,'+(.55+.4*L)+')':'rgba(255,255,255,.14)';ctx.fill()}
/* glass sheen */
ctx.save();ctx.beginPath();ctx.arc(C,C,RF,0,TAU);ctx.clip();
const sh=ctx.createLinearGradient(C-RF,C-RF,C+RF*.4,C+RF*.6);sh.addColorStop(0,'rgba(255,255,255,.2)');sh.addColorStop(.45,'rgba(255,255,255,.05)');sh.addColorStop(.46,'rgba(255,255,255,0)');
ctx.fillStyle=sh;ctx.fillRect(0,0,S,S);ctx.restore();
/* hub */
const hg=ctx.createRadialGradient(C-18,C-22,6,C,C,70);hg.addColorStop(0,mix(acc,'#ffffff',.35));hg.addColorStop(.55,acc);hg.addColorStop(1,mix(acc,'#000000',.5));
ctx.save();ctx.shadowColor='rgba(0,0,0,.55)';ctx.shadowBlur=22;ctx.shadowOffsetY=8;ctx.beginPath();ctx.arc(C,C,66,0,TAU);ctx.fillStyle=hg;ctx.fill();ctx.restore();
ctx.lineWidth=3;ctx.strokeStyle='rgba(255,255,255,.5)';ctx.beginPath();ctx.arc(C,C,66,0,TAU);ctx.stroke();
ctx.lineWidth=1.5;ctx.strokeStyle='rgba(0,0,0,.25)';ctx.beginPath();ctx.arc(C,C,54,0,TAU);ctx.stroke();
ctx.textAlign='center';ctx.textBaseline='middle';ctx.fillStyle='#fff';ctx.shadowColor='rgba(0,0,0,.4)';ctx.shadowBlur=6;
const h1=hub?hub[0]:fa(Math.round(shownP))+'٪',h2=hub?hub[1]:'شانس برد';
ctx.font='800 '+(h1.length>4?30:38)+'px '+FONT;ctx.fillText(h1,C,C-6);ctx.font='600 15px '+FONT;ctx.globalAlpha=.85;ctx.fillText(h2,C,C+26);ctx.globalAlpha=1;ctx.shadowColor='transparent';
drawPointer(ctx)}
fit();requestAnimationFrame(frame);
if(document.fonts&&document.fonts.ready)document.fonts.ready.then(()=>bdirty=true);
/* ---------- confetti ---------- */
const fx=$('fx'),fc=fx.getContext('2d');let parts=[],fxOn=false;
function burst(win){fx.width=innerWidth*Math.min(2,devicePixelRatio||1);fx.height=innerHeight*Math.min(2,devicePixelRatio||1);
const k=fx.width/innerWidth,r=cv.getBoundingClientRect(),cx=(r.left+r.width/2)*k,cy=(r.top+r.height*.5)*k;
const cols=win?['#2fd18b','#667dff','#ffc861','#ff7ac3','#ffffff','#59e8ad']:['#ff5d6c','#7e828e','#4a4e5a'];
const n=win?170:46;for(let i=0;i<n;i++){const a=win?Math.random()*TAU:Math.PI/2+(Math.random()-.5)*2.2,v=win?(6+Math.random()*13)*k:(1+Math.random()*3)*k;
parts.push({x:win?cx:Math.random()*fx.width,y:win?cy:-10,vx:Math.cos(a)*v,vy:win?Math.sin(a)*v-5*k:Math.abs(Math.sin(a))*v,w:(5+Math.random()*7)*k,h:(8+Math.random()*9)*k,
r:Math.random()*TAU,vr:(Math.random()-.5)*.4,c:cols[i%cols.length],life:1,g:(win?.32:.08)*k,sq:Math.random()})}
if(!fxOn){fxOn=true;requestAnimationFrame(fxLoop)}}
function fxLoop(){fc.clearRect(0,0,fx.width,fx.height);parts=parts.filter(p=>p.life>0&&p.y<fx.height+40);
for(const p of parts){p.vy+=p.g;p.vx*=.992;p.x+=p.vx;p.y+=p.vy;p.r+=p.vr;p.life-=.0045;fc.save();fc.globalAlpha=Math.max(0,Math.min(1,p.life*2));fc.translate(p.x,p.y);fc.rotate(p.r);
fc.scale(1,Math.abs(Math.cos(p.r*.6))*.9+.1);fc.fillStyle=p.c;fc.fillRect(-p.w/2,-p.h/2,p.w,p.h);fc.restore()}
if(parts.length)requestAnimationFrame(fxLoop);else{fxOn=false;fc.clearRect(0,0,fx.width,fx.height)}}
/* ---------- controls ---------- */
let info=null,busy=false;
const clamp=v=>Math.min(100,Math.max(1,Math.round(v)));
const bandFor=p=>BANDS.find(b=>p<=b.hi);
const bricks=$('bricks');
BANDS.forEach((b,i)=>{const e=document.createElement('button');e.type='button';e.className='chip';
const lo=i?BANDS[i-1].hi+1:1;e.innerHTML='<b>'+'×'+fa(b.m)+'</b><small>'+(lo===b.hi?fa(b.hi):fa(lo)+'–'+fa(b.hi))+'٪</small>';
e.onclick=()=>{if(!busy)setP(lo)};bricks.appendChild(e)});
function render(typing){$('rg').value=P;$('rg').style.setProperty('--pct',((P-1)/99*100).toFixed(1)+'%');if(!typing)$('pv').value=fa(P);
const b=bandFor(P),L=lossAt(P),R0=info&&info.remainingGb;
[...bricks.children].forEach((e,i)=>{const on=BANDS[i]===b;e.setAttribute('aria-pressed',String(on));if(on&&!busy&&!$('play').classList.contains('hide')){const c=bricks;c.scrollTo({left:e.offsetLeft-(c.clientWidth-e.offsetWidth)/2,behavior:'smooth'})}});
$('ow').textContent=b.m>1?'اگه ببری: '+fa(b.m)+' برابر'+(R0?' ('+fa(R0*b.m)+' گیگ)':''):'اگه ببری: حجمت تغییری نمی‌کنه';
$('ol').textContent=L>0?'اگه ببازی: '+fa(L)+' درصد از حجمت کم می‌شه'+(R0?' ('+fa(Math.max(R0*(1-L/100),.01))+' گیگ)':''):'باخت نداره';
$('bw').style.width=Math.min(100,(b.m-1)*100)+'%';$('bl').style.width=L+'%'}
function setP(v,typing){const n=clamp(v);if(n!==P)buzz(6);P=n;render(typing)}
const digits=s=>s.replace(/[۰-۹]/g,c=>String(c.charCodeAt(0)-1776)).replace(/[٠-٩]/g,c=>String(c.charCodeAt(0)-1632)).replace(/[^0-9]/g,'');
$('rg').oninput=e=>{if(!busy)setP(+e.target.value);else render()};
$('dec').onclick=()=>{if(!busy)setP(P-1)};$('inc').onclick=()=>{if(!busy)setP(P+1)};
$('pv').addEventListener('input',e=>{const d=digits(e.target.value);if(d!=='')setP(parseInt(d,10),true)});
$('pv').addEventListener('blur',()=>{$('pv').value=fa(P)});
$('pv').addEventListener('focus',e=>e.target.select());
render();
async function post(u,b){try{const r=await fetch(u,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)});return await r.json()}
catch(e){return{ok:false,error:'خطای ارتباط، دوباره تلاش کن.'}}}
function say(t,c){const d=document.createElement('div');d.className='msg '+c;d.textContent=t;$('info').textContent='';$('info').appendChild(d)}
const MSG={missing:'همچین کانفیگی پیدا نشد. لینک رو دوباره بررسی کن.',finished:'این کانفیگ تموم شده (حجم یا زمانش تمومه).',
low:'حجم باقی‌مانده خیلی کمه و نمی‌تونی بچرخونی.',high:'حجم باقی‌مانده بیشتر از سقف مجاز گردونه‌ست.'};
function lock(on){busy=on;for(const id of['rg','pv','dec','inc','check','go','paste','link'])$(id).disabled=on;for(const e of bricks.children)e.disabled=on}
async function check(){if(busy)return;$('play').classList.add('hide');$('resume').classList.add('hide');say('در حال بررسی...','good');
const d=await post('/api/lookup',{link:$('link').value});
if(!d.ok)return say(d.error,'bad');
if(d.state==='ok'){info=d;$('info').textContent='';
const v=document.createElement('div');v.className='vol';
v.innerHTML='<span class="tile"><svg viewBox="0 0 24 24"><rect x="4" y="4" width="16" height="7" rx="2"/><rect x="4" y="13" width="16" height="7" rx="2"/></svg></span><div><span>حجم باقی‌مانده</span><b></b><small>گیگ</small></div>';
v.querySelector('b').textContent=fa(d.remainingGb);$('info').appendChild(v);
render();$('ok').checked=false;$('spin').disabled=true;$('play').classList.remove('hide');render()}
else if(d.state==='pending'){info=null;say('یک چرخش قبلی نیمه‌کاره مونده. دکمه رو بزن تا نتیجه‌اش اعمال بشه.','good');$('resume').classList.remove('hide')}
else if(d.state==='cooldown')say('بعد از هر چرخش باید حدود '+fa(d.wait_h)+' ساعت صبر کنی.','bad');
else say(MSG[d.state]||'نمی‌تونی بچرخونی.','bad')}
$('check').onclick=check;$('link').addEventListener('keydown',e=>{if(e.key==='Enter')check()});
$('paste').onclick=async()=>{try{const t=await navigator.clipboard.readText();if(t){$('link').value=t.trim();check()}}catch(e){$('link').focus()}};
$('ok').onchange=()=>{$('spin').disabled=!$('ok').checked||busy};
/* ---------- spin ---------- */
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
function pick(win){const gw=shownP/100*360,s=90-gw/2,m=Math.min(4,gw*.15);
if(win)return s+m+Math.random()*Math.max(.1,gw-2*m);const ls=s+gw,ll=360-gw,m2=Math.min(4,ll*.15);return ls+m2+Math.random()*Math.max(.1,ll-2*m2)}
function animate(total,dur,n,cb){const from=rot,t0=performance.now();
(function step(now){const t=Math.min(1,(now-t0)/dur);rot=from+total*(1-Math.pow(1-t,n));spd=total*n*Math.pow(1-t,n-1)/dur*1000;
if(t<1)requestAnimationFrame(step);else{spd=0;cb()}})(t0)}
async function run(){if(busy)return;ac();lock(true);$('stage').scrollIntoView({behavior:reduced?'auto':'smooth',block:'center'});$('spin').disabled=true;mode='wait';spd=0;hub=['…','چرخش'];
const[d]=await Promise.all([post('/api/spin',{link:$('link').value,p:P,confirm:true}),sleep(reduced?0:950)]);
if(!d.ok){const v=spd;animate(Math.max(60,v*.35),700,3,()=>{mode='idle';hub=null;lock(false);$('spin').disabled=!$('ok').checked});say(d.error,'bad');return}
P=d.p;shownP=d.p;bdirty=true;render();drawBody();hub=null;
const phi=pick(d.win),needed=((-phi-rot)%360+360)%360;mode='spin';
let total,dur;
if(reduced){total=needed+720;dur=700}
else{const n=3.7,v0=Math.max(spd,900);const ideal=v0*5.4/n;total=needed+360*Math.max(2,Math.round((ideal-needed)/360));dur=Math.min(7800,n*total/v0*1000)}
animate(total,dur,reduced?3:3.7,()=>finish(d))}
function finish(d){mode=d.win?'win':'lose';const b=bandFor(d.p);
hub=d.win?[b.m>1?'×'+fa(b.m):'بردی','برد']:['−'+fa(lossAt(d.p))+'٪','باخت'];
buzz(d.win?[40,50,40,50,160]:[220]);
if(d.win){blip(660,.14,.09,'sine');setTimeout(()=>blip(830,.14,.09,'sine'),120);setTimeout(()=>blip(990,.14,.09,'sine'),240);setTimeout(()=>blip(1320,.4,.1,'sine'),360)}
else{blip(220,.35,.1,'sawtooth');setTimeout(()=>blip(160,.5,.1,'sawtooth'),220);$('stage').classList.add('shake')}
if(!reduced)burst(d.win);
setTimeout(()=>sheet(d),reduced?200:1300)}
function icon(win){return win?'<svg viewBox="0 0 24 24"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg>':'<svg viewBox="0 0 24 24"><path d="M6 6l12 12M18 6L6 18"/></svg>'}
function sheet(d){const same=d.oldGb===d.newGb,el=$('sheet');el.className='sheet '+(d.win?'w':'l');
el.innerHTML='<div class="badge">'+icon(d.win)+'</div><h2></h2><div class="flow"><div><span>قبل</span><b></b></div><svg viewBox="0 0 24 24"><path d="M5 12h14M13 6l6 6-6 6"/></svg><div class="n"><span>بعد</span><b></b></div></div><p></p><button class="btn soft" type="button">بازگشت</button>';
el.querySelector('h2').textContent=d.win?(same?'بردی، ولی…':'بردی!'):'باختی';
const bs=el.querySelectorAll('.flow b');bs[0].textContent=fa(d.oldGb)+' گیگ';
el.querySelector('p').textContent=same?'حجم کانفیگت تغییری نکرد.':'حجم کانفیگت از '+fa(d.oldGb)+' به '+fa(d.newGb)+' گیگ رسید.';
el.querySelector('button').onclick=()=>location.reload();$('veil').classList.remove('hide');
const t0=performance.now(),dur=reduced?1:1400;(function up(now){const t=Math.min(1,(now-t0)/dur),e=1-Math.pow(1-t,3);bs[1].textContent=fa(d.oldGb+(d.newGb-d.oldGb)*e)+' گیگ';if(t<1)requestAnimationFrame(up)})(t0)}
$('spin').onclick=run;$('go').onclick=run;
</script></body></html>"""

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
