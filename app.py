"""Alaadin X Check — public X account health & search-ban checker.

Reads X_BEARER_TOKEN from the environment at runtime. Never logs it.
Uses only X API v2 endpoints, no expansions.
"""
import asyncio
import json
import logging
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("app").setLevel(logging.INFO)
log = logging.getLogger("alaadin_x_check")
log.setLevel(logging.INFO)

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

X_API = "https://api.x.com/2"
CACHE_TTL = 30 * 60
CACHE_MAX = 2000
IP_LIMIT = 5
IP_WINDOW = 3600
RECENT_WINDOW = timedelta(days=6.5)
DB_PATH = os.environ.get("CACHE_DB_PATH", "/tmp/x_check_cache.sqlite3")

USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
URL_RE = re.compile(
    r"^(?:https?://)?(?:www\.|mobile\.)?(?:x|twitter)\.com/(?:#!/)?@?([A-Za-z0-9_]{1,15})(?:[/?#].*)?$",
    re.IGNORECASE,
)
RESERVED = {"home", "search", "explore", "i", "intent", "settings", "messages", "notifications", "compose", "login", "signup"}

app = FastAPI(title="Alaadin X Check", docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

_lock = threading.Lock()
_user_locks: dict[str, asyncio.Lock] = {}


def token() -> str:
    """Clean the bearer token: drop quotes, a 'Bearer ' prefix, and any whitespace/newlines."""
    val = os.environ.get("X_BEARER_TOKEN", "").strip()
    for q in ('"', "'"):
        if len(val) >= 2 and val.startswith(q) and val.endswith(q):
            val = val[1:-1].strip()
    val = val.strip('"').strip("'").strip()
    if val[:7].lower() == "bearer ":
        val = val[7:]
    return re.sub(r"\s+", "", val)


def token_ascii_ok(val: str) -> bool:
    try:
        val.encode("ascii")
    except UnicodeEncodeError:
        return False
    return all(32 <= ord(c) < 127 for c in val)


def daily_limit() -> int:
    try:
        return max(0, int(os.environ.get("DAILY_API_LIMIT", "300")))
    except ValueError:
        return 300


# ---------------------------------------------------------------- storage
def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db() -> None:
    with _lock, db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS cache (k TEXT PRIMARY KEY, v TEXT NOT NULL, exp REAL NOT NULL)")
        c.execute("CREATE TABLE IF NOT EXISTS ip_hits (ip TEXT NOT NULL, ts REAL NOT NULL)")
        c.execute("CREATE INDEX IF NOT EXISTS ip_hits_ip ON ip_hits(ip, ts)")
        c.execute("CREATE TABLE IF NOT EXISTS daily (day TEXT PRIMARY KEY, n INTEGER NOT NULL)")


@app.on_event("startup")
def _startup() -> None:
    init_db()


def cache_get(key: str):
    now = time.time()
    with _lock, db() as c:
        row = c.execute("SELECT v, exp FROM cache WHERE k=?", (key,)).fetchone()
    if row and row[1] > now:
        return json.loads(row[0]), row[1]
    return None


def cache_put(key: str, value: dict) -> None:
    now = time.time()
    with _lock, db() as c:
        c.execute("DELETE FROM cache WHERE exp<=?", (now,))
        c.execute(
            "INSERT OR REPLACE INTO cache (k, v, exp) VALUES (?, ?, ?)",
            (key, json.dumps(value, ensure_ascii=False), now + CACHE_TTL),
        )
        n = c.execute("SELECT COUNT(*) FROM cache").fetchone()[0]
        if n > CACHE_MAX:
            c.execute(
                "DELETE FROM cache WHERE k IN (SELECT k FROM cache ORDER BY exp ASC LIMIT ?)",
                (n - CACHE_MAX,),
            )


def utc_day() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def quota_check_and_reserve(ip: str):
    """Returns None if allowed (and reserves a slot), else (status, code, retry_after)."""
    now = time.time()
    day = utc_day()
    with _lock, db() as c:
        used = c.execute("SELECT n FROM daily WHERE day=?", (day,)).fetchone()
        if (used[0] if used else 0) >= daily_limit():
            tomorrow = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
            return 429, "daily_cap", int(tomorrow.timestamp() - now)
        c.execute("DELETE FROM ip_hits WHERE ts<=?", (now - IP_WINDOW,))
        rows = c.execute("SELECT ts FROM ip_hits WHERE ip=? ORDER BY ts ASC", (ip,)).fetchall()
        if len(rows) >= IP_LIMIT:
            return 429, "rate_limited", int(rows[0][0] + IP_WINDOW - now) + 1
        c.execute("INSERT INTO ip_hits (ip, ts) VALUES (?, ?)", (ip, now))
        c.execute(
            "INSERT INTO daily (day, n) VALUES (?, 1) ON CONFLICT(day) DO UPDATE SET n = n + 1",
            (day,),
        )
    return None


def client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        first = xff.split(",")[0].strip()
        if first:
            return first[:64]
    return (request.client.host if request.client else "unknown")[:64]


# ---------------------------------------------------------------- helpers
def normalize_username(raw: str):
    s = unquote(raw or "").strip()
    m = URL_RE.match(s)
    if m:
        s = m.group(1)
        if s.lower() in RESERVED:
            return None
    s = s.strip().lstrip("@").strip()
    if not USERNAME_RE.match(s):
        return None
    return s


def parse_dt(s: str):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


def bi(ar: str, en: str) -> dict:
    return {"ar": ar, "en": en}


class UpstreamError(Exception):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


async def x_get(client: httpx.AsyncClient, path: str, params: dict) -> tuple[int, dict]:
    tok = token()
    if not token_ascii_ok(tok):
        logging.warning("x_get token_has_non_ascii=True, len=%d", len(tok))
        raise UpstreamError(502, "x_auth_failed")
    try:
        r = await client.get(X_API + path, params=params, headers={"Authorization": f"Bearer {tok}"})
    except httpx.HTTPError as exc:
        msg = str(exc)[:120]
        if tok:
            msg = msg.replace(tok, "[redacted]")
        logging.warning("x_get HTTPError: %s: %s", type(exc).__name__, msg)
        raise UpstreamError(502, "x_unreachable")
    try:
        data = r.json()
    except Exception:
        data = {}
    if r.status_code == 401:
        # Shape only, never the token itself.
        logging.warning(
            "x_get 401 from X: token_len=%d, starts_AAAA=%s, has_pct=%s, charset_ok=%s",
            len(tok), tok.startswith("AAAA"), "%" in tok, bool(re.fullmatch(r"[A-Za-z0-9%\-_.]+", tok)),
        )
        odd = sorted({"punct" if not c.isalnum() else "" for c in tok} - {""})
        logging.warning(
            "x_get 401 shape: letters=%d digits=%d punct_count=%d punct_kinds=%d has_colon=%s has_eq=%s has_dash=%s has_uscore=%s has_slash=%s has_plus=%s",
            sum(c.isalpha() for c in tok), sum(c.isdigit() for c in tok),
            sum(not c.isalnum() for c in tok), len({c for c in tok if not c.isalnum()}),
            ":" in tok, "=" in tok, "-" in tok, "_" in tok, "/" in tok, "+" in tok,
        )
        raise UpstreamError(502, "x_auth_failed")
    if r.status_code == 429:
        raise UpstreamError(503, "x_rate_limited")
    if r.status_code in (402, 403) and not data.get("errors"):
        raise UpstreamError(502, "x_access_denied")
    if r.status_code >= 500:
        raise UpstreamError(502, "x_server_error")
    return r.status_code, data


def errors_text(data: dict) -> str:
    parts = []
    for e in data.get("errors") or []:
        parts.append(" ".join(str(e.get(k, "")) for k in ("detail", "title", "message")))
    for k in ("detail", "title"):
        if isinstance(data.get(k), str):
            parts.append(data[k])
    return " | ".join(parts).lower()


# ---------------------------------------------------------------- checks
async def run_check(username: str) -> dict:
    now = datetime.now(timezone.utc)
    out: dict = {
        "ok": True,
        "username": username,
        "checked_at": now.isoformat(timespec="seconds"),
        "account_status": "unknown",
        "profile": None,
        "search_ban": {"status": "not_applicable", "recent_tweets": 0, "search_results": None},
        "sensitive": {"status": "not_applicable", "flagged": 0, "checked": 0},
        "activity": None,
        "api_calls": 0,
    }
    async with httpx.AsyncClient(timeout=20) as client:
        out["api_calls"] += 1
        code, data = await x_get(
            client,
            f"/users/by/username/{username}",
            {"user.fields": "created_at,description,protected,public_metrics,verified,verified_type,profile_image_url"},
        )
        user = data.get("data")
        if not user:
            txt = errors_text(data)
            if "suspend" in txt:
                out["account_status"] = "suspended"
                return out
            if "could not find" in txt or "not found" in txt or code == 404:
                out["account_status"] = "not_found"
                return out
            if code == 403:
                out["account_status"] = "suspended"
                return out
            raise UpstreamError(502, "x_unexpected_response")

        pm = user.get("public_metrics") or {}
        created = parse_dt(user.get("created_at", "") or "")
        age_days = (now - created).days if created else None
        protected = bool(user.get("protected"))
        vtype = user.get("verified_type") or ("blue" if user.get("verified") else "none")
        if vtype == "none" and user.get("verified"):
            vtype = "blue"
        followers = int(pm.get("followers_count", 0) or 0)
        following = int(pm.get("following_count", 0) or 0)
        out["account_status"] = "protected" if protected else "active"
        out["username"] = user.get("username", username)
        out["profile"] = {
            "id": user.get("id"),
            "name": user.get("name", ""),
            "username": user.get("username", username),
            "description": user.get("description", "") or "",
            "profile_image_url": user.get("profile_image_url", "") or "",
            "protected": protected,
            "verified": bool(user.get("verified")),
            "verified_type": vtype,
            "created_at": user.get("created_at"),
            "account_age_days": age_days,
            "followers_count": followers,
            "following_count": following,
            "tweet_count": int(pm.get("tweet_count", 0) or 0),
            "listed_count": int(pm.get("listed_count", 0) or 0),
            "follower_ratio": round(followers / following, 2) if following else None,
        }
        if protected:
            out["search_ban"]["status"] = "protected"
            return out

        uid = user["id"]
        out["api_calls"] += 1
        code, tdata = await x_get(
            client,
            f"/users/{uid}/tweets",
            {
                "max_results": 10,
                "exclude": "retweets,replies",
                "tweet.fields": "created_at,public_metrics,possibly_sensitive",
            },
        )
        if code >= 400 and not tdata.get("data") and tdata.get("errors"):
            txt = errors_text(tdata)
            if "not authorized" in txt or "protected" in txt:
                out["account_status"] = "protected"
                out["search_ban"]["status"] = "protected"
                return out
        tweets = tdata.get("data") or []

        recent = []
        for t in tweets:
            dt = parse_dt(t.get("created_at", "") or "")
            if dt and now - dt <= RECENT_WINDOW:
                recent.append(t)
        out["search_ban"]["recent_tweets"] = len(recent)

        # Sensitive flag (all fetched recent originals, else last 6.5 days subset — use all fetched)
        flagged = sum(1 for t in tweets if t.get("possibly_sensitive"))
        out["sensitive"] = {
            "status": "warning" if flagged else ("ok" if tweets else "no_tweets"),
            "flagged": flagged,
            "checked": len(tweets),
        }

        # Activity & engagement from fetched tweets
        n = len(tweets)
        sums = {"likes": 0, "replies": 0, "reposts": 0, "quotes": 0, "impressions": 0}
        has_impr = False
        for t in tweets:
            m = t.get("public_metrics") or {}
            sums["likes"] += int(m.get("like_count", 0) or 0)
            sums["replies"] += int(m.get("reply_count", 0) or 0)
            sums["reposts"] += int(m.get("retweet_count", 0) or 0)
            sums["quotes"] += int(m.get("quote_count", 0) or 0)
            if "impression_count" in m:
                has_impr = True
                sums["impressions"] += int(m.get("impression_count", 0) or 0)
        last_dt = parse_dt(tweets[0].get("created_at", "") or "") if tweets else None
        avg = {k: round(v / n, 1) for k, v in sums.items()} if n else None
        if avg and not has_impr:
            avg["impressions"] = None
        eng_rate = None
        if n and followers:
            eng_total = sums["likes"] + sums["replies"] + sums["reposts"] + sums["quotes"]
            eng_rate = round(eng_total / n / followers * 100, 3)
        out["activity"] = {
            "tweets_checked": n,
            "recent_original_tweets_6_5d": len(recent),
            "last_post_at": tweets[0].get("created_at") if tweets else None,
            "days_since_last_post": round((now - last_dt).total_seconds() / 86400, 1) if last_dt else None,
            "avg": avg,
            "engagement_rate_pct": eng_rate,
        }

        if not recent:
            out["search_ban"]["status"] = "inconclusive"
            return out

        out["api_calls"] += 1
        code, sdata = await x_get(
            client,
            "/tweets/search/recent",
            {"query": f"from:{out['username']}", "max_results": 10, "tweet.fields": "created_at"},
        )
        if code >= 400 and "data" not in sdata:
            out["search_ban"]["status"] = "error"
            return out
        found = sdata.get("data") or []
        count = int((sdata.get("meta") or {}).get("result_count", len(found)) or 0)
        out["search_ban"]["search_results"] = count
        # Own tweet IDs visible in search? extra signal
        ids = {t.get("id") for t in recent}
        out["search_ban"]["matched_recent"] = sum(1 for t in found if t.get("id") in ids)
        out["search_ban"]["status"] = "ok" if count > 0 else "suspected_ban"
        return out


MESSAGES = {
    "invalid_username": (400, bi("اسم المستخدم غير صحيح. اكتب اسم مستخدم X (حتى 15 حرف: حروف إنجليزية وأرقام و _).", "Invalid username. Enter an X handle (up to 15 letters, digits or _).")),
    "not_configured": (503, bi("صاحب الموقع لم يضف مفتاح X API بعد. حاول لاحقاً.", "The site owner hasn't added the X API key yet. Please try again later.")),
    "rate_limited": (429, bi("وصلت للحد الأقصى: 5 فحوصات جديدة في الساعة. النتائج المحفوظة لا تُحسب. حاول بعد قليل.", "Limit reached: 5 new checks per hour. Cached results don't count. Please try again later.")),
    "daily_cap": (429, bi("وصل الموقع للحد اليومي للفحوصات الجديدة. حاول غداً، أو جرّب حساباً تم فحصه خلال آخر 30 دقيقة.", "The site reached its daily limit for new checks. Try again tomorrow, or try an account checked in the last 30 minutes.")),
    "x_rate_limited": (503, bi("X حدّ طلبات الـ API مؤقتاً. حاول بعد دقائق.", "X is temporarily rate-limiting API requests. Try again in a few minutes.")),
    "x_auth_failed": (502, bi("مفتاح X API غير صالح. تواصل مع صاحب الموقع.", "The X API key is invalid. Contact the site owner.")),
    "x_access_denied": (502, bi("X رفض الطلب (قد يكون رصيد الـ API غير كافٍ).", "X denied the request (API credits may be insufficient).")),
    "x_unreachable": (502, bi("تعذر الوصول إلى X الآن. حاول لاحقاً.", "Couldn't reach X right now. Try again later.")),
    "x_server_error": (502, bi("X يواجه مشكلة مؤقتة. حاول لاحقاً.", "X is having a temporary problem. Try again later.")),
    "x_unexpected_response": (502, bi("رد غير متوقع من X. حاول لاحقاً.", "Unexpected response from X. Try again later.")),
}


def err(code: str, retry_after: int | None = None) -> JSONResponse:
    status, msg = MESSAGES[code]
    headers = {"Retry-After": str(retry_after)} if retry_after else None
    return JSONResponse({"ok": False, "error": code, "message": msg, "retry_after": retry_after}, status_code=status, headers=headers)


@app.get("/")
async def index():
    return FileResponse(str(STATIC_DIR / "index.html"), headers={"Cache-Control": "no-cache"})


@app.get("/healthz")
async def healthz():
    return {"ok": True, "service": "alaadin-x-check", "api_configured": bool(token())}


@app.get("/api/check")
async def api_check(request: Request, username: str = ""):
    name = normalize_username(username)
    if not name:
        return err("invalid_username")
    key = name.lower()

    hit = cache_get(key)
    if hit:
        res = dict(hit[0])
        res["cached"] = True
        res["cache_expires_at"] = datetime.fromtimestamp(hit[1], timezone.utc).isoformat(timespec="seconds")
        return res

    if not token():
        return err("not_configured")

    lock = _user_locks.setdefault(key, asyncio.Lock())
    async with lock:
        # Another request for the same user may have filled the cache meanwhile.
        hit = cache_get(key)
        if hit:
            res = dict(hit[0])
            res["cached"] = True
            res["cache_expires_at"] = datetime.fromtimestamp(hit[1], timezone.utc).isoformat(timespec="seconds")
            return res
        q = quota_check_and_reserve(client_ip(request))
        if q:
            return err(q[1], q[2])
        try:
            result = await run_check(name)
        except UpstreamError as e:
            return err(e.code)
        cache_put(key, result)
    if len(_user_locks) > 5000:
        _user_locks.clear()
    res = dict(result)
    res["cached"] = False
    return res
