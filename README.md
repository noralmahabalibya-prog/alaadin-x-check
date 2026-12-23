# Alaadin X Check

موقع عام لفحص حسابات X: حالة الحساب، حظر البحث (Search Ban)، علامة المحتوى الحساس، والنشاط والتفاعل.
Public X Account Health & Search Ban checker (Arabic-first, English toggle), built with FastAPI and the official X API v2 (no expansions).

## Endpoints
- `GET /` — web app
- `GET /healthz` — health check (`api_configured` shows whether the key is set)
- `GET /api/check?username=<handle>` — accepts `@user`, `user`, or an `x.com/user` / `twitter.com/user` link

## X Appeal Generator (مولّد التماسات X)
A second tab (`/#appeal`) that writes polite English appeal texts for suspended accounts, fully in the browser (no API calls, no cost).
Choose the suspension reason (mistaken/automated, ban evasion, spam/platform manipulation, fan or sports-news account, impersonation, unintentional violation), optionally add the username, suspension date, tone (formal & brief / polite & detailed / request human review) and a note.
Each click on "Generate a different text" produces a new, non-repeated wording. Includes one-click copy and a link to X's official appeal form.

## Environment variables
| Name | Required | Default | Purpose |
|---|---|---|---|
| `X_BEARER_TOKEN` | yes | — | X API v2 Bearer token (App-only). Set it in the host's environment settings; never commit it. |
| `DAILY_API_LIMIT` | no | `300` | Max uncached checks per UTC day (global). |
| `CACHE_DB_PATH` | no | `/tmp/x_check_cache.sqlite3` | SQLite cache/limits file. |

## Credit protection
- 30-minute per-username cache (case-insensitive, max 2000 entries). Cached results cost $0 and don't count toward limits.
- Per-IP limit: 5 uncached checks per hour (HTTP 429 beyond that).
- Daily global cap on uncached checks (`DAILY_API_LIMIT`).

## How the Search Ban check works
1. Look up the user (`/2/users/by/username/{username}`).
2. If active and public, fetch the latest original posts (`/2/users/{id}/tweets?exclude=retweets,replies`).
3. If there is at least one original post from the last 6.5 days, search `from:{username}` in recent search. Zero results ⇒ suspected search ban.
4. No recent original posts ⇒ inconclusive (recent search only covers the last 7 days).

Search-suggestion bans and reply deboosting are not available via the official API.

## Run locally
```bash
pip install -r requirements.txt
X_BEARER_TOKEN=... uvicorn app:app --port 10000
```

## Deploy
Docker web service (e.g. Render free tier), health check path `/healthz`.

Made by [@Alaadin32](https://x.com/Alaadin32) · [Telegram](https://t.me/Alaadin32)
