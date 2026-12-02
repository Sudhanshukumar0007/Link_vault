# LinkVault 🔗

A production-grade URL shortener and analytics API built with FastAPI. Built as a learning project to cover every layer of real backend engineering — from async database sessions to Redis caching, Celery background tasks, CI/CD pipelines, and observability dashboards.

**Live API:** https://link-vault-zbon.onrender.com/docs

---

## What it does

- Shorten any URL to a custom or auto-generated slug
- Redirect users via Redis-cached redirects (~5 ms p50 locally, see [Benchmarks](#benchmarks))
- Track every click with device, browser, and referrer analytics
- Manage links in personal or team workspaces
- Authenticate with JWT access + refresh token rotation

---

## Tech Stack

| Layer | Technology |
|---|---|
| Framework | FastAPI (async) |
| Database | PostgreSQL + SQLAlchemy 2.x (async) |
| Migrations | Alembic |
| Cache | Redis (cache-aside pattern) |
| Task Queue | Celery + Redis broker |
| Auth | JWT (HS256) + bcrypt + refresh token rotation |
| Observability | Prometheus + Grafana |
| Logging | Loguru (structured JSON with request IDs) |
| Testing | pytest + pytest-asyncio + httpx |
| CI/CD | GitHub Actions → Render (deploy after CI pass) |
| Containerization | Docker + Docker Compose |

---

## Architecture

```
Client
  │
  ▼
FastAPI (Uvicorn)
  │         │
  │         ▼
  │       Redis
  │       ├── Cache-aside for redirects (slug → URL)
  │       ├── Rate limiting (sliding window)
  │       └── Celery broker
  │
  ▼
PostgreSQL
  ├── users
  ├── links
  ├── clicks (analytics events)
  ├── workspaces + workspace_members
  └── refresh_tokens
  
Celery Worker
  └── record_click task (async analytics)
  
Prometheus + Grafana
  └── RED metrics dashboard (Rate, Errors, Duration)
```

---

## API Endpoints

### Auth
| Method | Endpoint | Description |
|---|---|---|
| POST | `/api/v1/auth/register` | Register with name, email, password |
| POST | `/api/v1/auth/login` | Login → access + refresh tokens |
| POST | `/api/v1/auth/refresh` | Rotate refresh token |
| GET | `/api/v1/auth/me` | Current user profile |

### Links
| Method | Endpoint | Description |
|---|---|---|
| POST | `/api/v1/links/` | Create short link (optional custom slug, expiry) |
| GET | `/api/v1/links/` | List user's links (paginated) |
| DELETE | `/api/v1/links/{id}` | Soft delete + cache invalidation |

### Redirect
| Method | Endpoint | Description |
|---|---|---|
| GET | `/{slug}` | Redirect → fires async click tracking |

### Analytics
| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/v1/analytics/links/{id}/stats` | Daily clicks, devices, browsers, referrers |
| GET | `/api/v1/analytics/top-links` | Most clicked links |

### Workspaces
| Method | Endpoint | Description |
|---|---|---|
| POST | `/api/v1/workspaces/` | Create workspace |
| GET | `/api/v1/workspaces/` | List user's workspaces |
| GET | `/api/v1/workspaces/{id}` | Get workspace |
| POST | `/api/v1/workspaces/{id}/members` | Invite member (owner only) |
| GET | `/api/v1/workspaces/{id}/members` | List members with user info |
| DELETE | `/api/v1/workspaces/{id}/members/{user_id}` | Remove member |

---

## Key Engineering Decisions

### Cache-aside on redirects
Every redirect checks Redis first. On cache miss, DB is queried and result cached for 24h (or until link expiry). On cache hit, response is immediate with no DB query. Redis failure falls back to DB gracefully.

### Fire-and-forget click tracking
Redirects return immediately. Click recording (DB write + user-agent parse) happens in a Celery background task. Users never wait for analytics. The Celery enqueue itself (`.delay()`, a blocking call to the broker) is scheduled with FastAPI `BackgroundTasks`, so it runs in a threadpool after the response is sent and never blocks the event loop. Load testing showed why this matters, see [Benchmarks](#benchmarks).

### Refresh token rotation
Every `/refresh` call revokes the old refresh token and issues a new pair in the same transaction. Refresh tokens are stored only as SHA-256 hashes.

### Sliding window rate limiting
Redis sorted sets track request timestamps per IP. Old entries are pruned atomically on each request. Fails open (allows request) if Redis is down.

### Soft deletes with cache invalidation
Links are never hard deleted. `is_active = False` is set first, then the Redis cache key is invalidated best-effort. DB is always the source of truth.

---

## Benchmarks

Measured locally with [`scripts/benchmark.py`](scripts/benchmark.py) (December 2026).

**Setup:** single Uvicorn worker on Windows 11, PostgreSQL 16 + Redis 7 in Docker, one Celery worker running, `DEBUG=false`, and the load generator on the same machine. Absolute numbers depend on hardware. The comparisons between rows are the useful part.

### Redis cache on the redirect path

300 links, each requested twice: the first request is a cache miss (Postgres), the second a cache hit (Redis).

| Redirect | p50 | p95 |
|---|---|---|
| Cache miss (Postgres) | 10.6 ms | 14.1 ms |
| Cache hit (Redis) | **4.8 ms** | **7.2 ms** |

The cache cuts median redirect latency by **55%**.

### Blocking call found by load testing

Load testing showed throughput collapsing as concurrency rose, with requests timing out. The cause was `record_click.delay()`, a **synchronous** network call to the Celery broker, being made directly inside the async redirect handler. It blocked the event loop on every redirect. Replacing that call with a no-op raised throughput to 454 req/s, which confirmed it. The fix moves the enqueue into a FastAPI background task that runs in a threadpool after the response is sent.

Cached redirects under sustained load:

| Concurrent clients | Before fix | After fix |
|---|---|---|
| 10 | 37 req/s, 2.2% requests timed out | **210 req/s, 0 errors** (5.7×) |
| 50 | 58–75 req/s, 4–6% requests timed out | **135 req/s, 0 errors** |

Analytics are unaffected: 1,772 clicks were written to Postgres during the 20-second, 50-client run, and the Celery worker drained the rest of the queue afterwards.

### Rate limiter

80 requests from one IP within a minute: **exactly 60 allowed**, the remaining 20 rejected with `429 Too Many Requests` and `Retry-After: 60`.

### Redis outage

With the Redis container stopped, redirects still return `307` in ~30 ms, served from Postgres, and `/health` reports `"status": "degraded"`.

### Reproduce

```bash
# latency + load: start the server with the rate limiter off
APP_ENV=test DEBUG=false uv run uvicorn app.main:app --port 8000
uv run celery -A app.tasks.celery_app.celery_app worker --loglevel=warning
uv run python scripts/benchmark.py latency --links 300
uv run python scripts/benchmark.py load --concurrency 10 --duration 15

# rate limiter: start the server normally
DEBUG=false uv run uvicorn app.main:app --port 8000
uv run python scripts/benchmark.py ratelimit
```

---

## Local Setup

**Prerequisites:** Docker, uv (Python package manager)

```bash
# Clone
git clone https://github.com/Sudhanshukumar0007/Link_vault
cd Link_vault

# Install dependencies
uv sync

# Start infrastructure
docker compose up -d

# Copy env
cp .env.example .env
# Fill in .env values

# Run migrations
uv run alembic upgrade head

# Start server
uv run uvicorn app.main:app --reload

# Start Celery worker (separate terminal)
uv run celery -A app.tasks.celery_app.celery_app worker --loglevel=info
```

Open http://localhost:8000/docs for Swagger UI.

---

## Running Tests

```bash
# Create test DB
psql -U postgres -h localhost -c "CREATE DATABASE linkvault_test;"

# Run migrations on test DB
DATABASE_URL=postgresql+asyncpg://postgres:password@localhost:5432/linkvault_test uv run alembic upgrade head

# Run tests
uv run pytest tests/ -v
```

**27 tests, 81% line coverage** (`uv run --with pytest-cov pytest tests/ --cov=app`):
- Auth: register, login, duplicate email, wrong password, refresh token, /me
- Links: create, list, delete, slug collision, reserved slugs, unauthenticated
- Redirect: valid slug, invalid slug
- Workspaces: create, list, get, invite, remove, permission checks

---

## Observability

Start Prometheus + Grafana via Docker Compose:

```bash
docker compose up -d prometheus grafana
```

- Prometheus: http://localhost:9090
- Grafana: http://localhost:3000 (admin/admin)

Dashboard panels:
- Requests per second
- p99 latency
- 4xx error rate

---

## CI/CD

Every push to `main`:
1. GitHub Actions spins up PostgreSQL + Redis
2. Runs full test suite (27 tests)
3. If tests pass → Render auto-deploys

---

**Implemented:**
- ✅ JWT auth with refresh token rotation
- ✅ Link CRUD with custom slugs and expiry
- ✅ Redis cache-aside on hot redirect path
- ✅ Celery click tracking (device, browser, referrer)
- ✅ Analytics endpoints (daily series, device/browser/referrer breakdown)
- ✅ Team workspaces with RBAC (owner/editor/viewer)
- ✅ Sliding window rate limiting
- ✅ Structured logging with request IDs
- ✅ Prometheus metrics + Grafana dashboard
- ✅ 27 passing tests, 81% coverage
- ✅ Load-tested: 5.7× throughput gain after removing an event-loop-blocking call
- ✅ GitHub Actions CI/CD

---

## Author

**Sudhanshu Kumar** — B.Tech CSE (AI/ML), KIET Group of Institutions

- GitHub: [@Sudhanshukumar0007](https://github.com/Sudhanshukumar0007)
- Blog: [Backprop Diaries](https://backpropdiaries.hashnode.dev)

> Built to learn production backend engineering — not just CRUD. Every decision in this codebase has a reason.