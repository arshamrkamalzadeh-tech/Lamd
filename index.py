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
  BANDS                win-chance bands "upTo%:multiplier:lose%", comma separated. Default:
                       5:2.0:60,10:1.8:50,20:1.6:40,35:1.4:30,50:1.2:22,70:1.06:16,90:1.01:12,95:1.0:8,98:1.0:5,99:1.0:3,100:1.0:0
                       The customer picks any whole win chance 1-100; the band decides prize and loss.
                       Bigger prize = bigger risk: both the multiplier and the lose% must never RISE as the
                       win chance rises. The app refuses to start otherwise, or if any chance would favour
                       the customer on average.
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


DEFAULT_BANDS = "5:2.0:60,10:1.8:50,20:1.6:40,35:1.4:30,50:1.2:22,70:1.06:16,90:1.01:12,95:1.0:8,98:1.0:5,99:1.0:3,100:1.0:0"


def load_bands():
    out, prev_hi, prev_m, prev_l = [], 0, None, None
    for part in os.environ.get("BANDS", DEFAULT_BANDS).split(","):
        hi, m, lose = (float(x) for x in part.strip().split(":"))
        if hi != int(hi) or int(hi) <= prev_hi or int(hi) > 100:
            raise ValueError("BANDS: upper limits must be increasing whole numbers up to 100")
        if m < 1 or m > 10 or (prev_m is not None and m > prev_m) or not 0 <= lose <= 90:
            raise ValueError("BANDS: multiplier must be 1-10 and never rise; lose% must be 0-90")
        if prev_l is not None and lose > prev_l:      # bigger prize (lower chance) must also mean bigger risk
            raise ValueError("BANDS: lose% must never rise as the win chance rises (bigger prize = bigger risk)")
        for p in range(prev_hi + 1, int(hi) + 1):          # house must never be at a disadvantage
            ev = p / 100 * m + (1 - p / 100) * (1 - lose / 100)
            if (p < 100 and ev >= 1) or (p == 100 and m > 1):
                raise ValueError(f"BANDS: {p}% would favour the customer (expected {ev:.4f})")
        out.append({"hi": int(hi), "m": m, "l": lose})
        prev_hi, prev_m, prev_l = int(hi), m, lose
    if prev_hi != 100:
        raise ValueError("BANDS: the last band must end at 100")
    return out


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
BANDS = load_bands()
COOLDOWN = envf("SPIN_COOLDOWN_HOURS", 24) * 3600
MIN_GB = envf("MIN_GB", 0.2)
MAX_GB = envf("MAX_BET_GB", 0)
SHOP = os.environ.get("SHOP_NAME", "SKY TUNNEL")
TAGLINE = os.environ.get("SHOP_TAGLINE", "اینترنت بی‌دردسر")
LOGO = os.environ.get("LOGO_URL", "")
REQUEST_BUDGET = 50      # seconds a request may spend before giving up (vercel.json allows 60)
LEASE = 65               # seconds a spin stays "being settled" if its function dies mid-way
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
    if row["add_gb"] <= 0:
        return                                           # 100% band: nothing to add
    st, d = api("GET", f"/configs/{row['cid']}")
    if st != 200 or d.get("status") != "active":
        raise Retry(f"get {st}")
    tol = 0.01 + 0.002 * row["add_gb"]
    if num(d.get("limitGb")) >= row["limit0"] + row["add_gb"] - tol:
        return                                           # already applied (e.g. lost response): never extend twice
    st, d = api("POST", f"/configs/{row['cid']}/extend", json={"gb": row["add_gb"]})
    if st != 200:
        raise Retry(f"extend {st} {str(d)[:120]}")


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
                           loss_target(R, b["l"]), days)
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


@app.get("/healthz")
def health():
    return "ok"


@app.get("/")
def index():
    cfg = json.dumps({"shop": SHOP, "tag": TAGLINE, "logo": LOGO, "bands": BANDS}).replace("<", "\\u003c")
    return Response(PAGE.replace("__CFG__", cfg), mimetype="text/html")


PAGE = r"""<!doctype html><html lang="fa" dir="rtl" data-theme="dark"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"><meta name="theme-color" content="#0d0e12">
<title>گردونه شانس</title>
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
</style></head><body><main>
<header class="top"><span class="logo" id="logo"></span><div class="who"><b id="shop"></b><span id="tag"></span></div><span class="sp"></span>
<button class="cap" id="snd" type="button" aria-label="صدا"><svg viewBox="0 0 24 24"><path d="M4 9.5v5h3.5L12 18.5v-13L7.5 9.5z"/><path class="wv" d="M15.5 9a4.2 4.2 0 0 1 0 6M18 6.5a8 8 0 0 1 0 11"/></svg></button>
<button class="cap" id="thm" type="button" aria-label="روشن یا تیره"><svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg></button></header>
<div class="hello"><span>شانستو امتحان کن</span><h1>گردونه شانس</h1></div>
<section class="stage" id="stage"><canvas id="w" aria-label="گردونه شانس"></canvas>
<p class="hint">هرچی شانس برد کمتر، <b>جایزه و ریسک</b> هر دو بزرگ‌تر می‌شن.</p></section>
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
const CFG=__CFG__,BANDS=CFG.bands,TAU=Math.PI*2;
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
$('shop').textContent=CFG.shop;$('tag').textContent=CFG.tag;$('foot').textContent=CFG.shop;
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
const b=BANDS.find(x=>Math.round(shownP)<=x.hi)||BANDS[BANDS.length-1];
if(gw>=44)label(g,mid,'برد',b.m>1?'×'+fa(b.m):'','#fff');
if(!full&&360-gw>=44)label(g,mid+180,'باخت',b.l>0?'−'+fa(b.l)+'٪':'','#fff');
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
const b=bandFor(P),R0=info&&info.remainingGb;
[...bricks.children].forEach((e,i)=>{const on=BANDS[i]===b;e.setAttribute('aria-pressed',String(on));if(on&&!busy&&!$('play').classList.contains('hide')){const c=bricks;c.scrollTo({left:e.offsetLeft-(c.clientWidth-e.offsetWidth)/2,behavior:'smooth'})}});
$('ow').textContent=b.m>1?'اگه ببری: '+fa(b.m)+' برابر'+(R0?' ('+fa(R0*b.m)+' گیگ)':''):'اگه ببری: حجمت تغییری نمی‌کنه';
$('ol').textContent=b.l>0?'اگه ببازی: '+fa(b.l)+' درصد از حجمت کم می‌شه'+(R0?' ('+fa(Math.max(R0*(1-b.l/100),.01))+' گیگ)':''):'باخت نداره';
$('bw').style.width=Math.min(100,(b.m-1)*100)+'%';$('bl').style.width=b.l+'%'}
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
hub=d.win?[b.m>1?'×'+fa(b.m):'بردی','برد']:['−'+fa(b.l)+'٪','باخت'];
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
el.querySelector('p').textContent=same?'حجم کانفیگت تغییری نکرد.':'حجم کانفیگت از '+fa(d.oldGb)+' به '+fa(d.newGb)+' گیگ رسید. لینک اشتراکت تغییری نکرده.';
el.querySelector('button').onclick=()=>location.reload();$('veil').classList.remove('hide');
const t0=performance.now(),dur=reduced?1:1400;(function up(now){const t=Math.min(1,(now-t0)/dur),e=1-Math.pow(1-t,3);bs[1].textContent=fa(d.oldGb+(d.newGb-d.oldGb)*e)+' گیگ';if(t<1)requestAnimationFrame(up)})(t0)}
$('spin').onclick=run;$('go').onclick=run;
</script></body></html>"""

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
