"""
LinkVault benchmark - produces real numbers for the README / resume.

Modes:
  latency    Redirect latency: cache MISS (DB path) vs cache HIT (Redis path)
  load       Sustained redirect throughput (req/s) + tail latency under concurrency
  ratelimit  Verifies the sliding-window limiter (60 req/min per IP)

Setup (Postgres + Redis running, migrations applied):

  # latency / load -> start the server with the rate limiter OFF and SQL echo off
  #   PowerShell: $env:APP_ENV="test"; $env:DEBUG="false"; uv run uvicorn app.main:app --port 8000
  #   bash:       APP_ENV=test DEBUG=false uv run uvicorn app.main:app --port 8000
  uv run python scripts/benchmark.py latency
  uv run python scripts/benchmark.py load --concurrency 50 --duration 20

  # ratelimit -> restart the server normally (limiter ON)
  DEBUG=false uv run uvicorn app.main:app --port 8000
  uv run python scripts/benchmark.py ratelimit

Note: start the server WITHOUT --reload, and with a Celery worker running if you
want clicks recorded (not required for the numbers).
"""
import argparse
import asyncio
import statistics
import time
import uuid

import httpx


def report(name: str, ms: list[float]) -> dict:
    q = statistics.quantiles(ms, n=100)
    stats = {"p50": q[49], "p95": q[94], "p99": q[98], "mean": statistics.mean(ms)}
    print(
        f"  {name:<20} n={len(ms):<5} "
        f"p50={stats['p50']:7.2f}ms  p95={stats['p95']:7.2f}ms  "
        f"p99={stats['p99']:7.2f}ms  mean={stats['mean']:7.2f}ms"
    )
    return stats


async def create_links(client: httpx.AsyncClient, n: int) -> list[str]:
    email = f"bench_{uuid.uuid4().hex[:8]}@example.com"
    password = "benchpass123"
    r = await client.post(
        "/api/v1/auth/register",
        json={"name": "Bench User", "email": email, "password": password},
    )
    r.raise_for_status()
    r = await client.post(
        "/api/v1/auth/login", data={"username": email, "password": password}
    )
    r.raise_for_status()
    headers = {"Authorization": f"Bearer {r.json()['access_token']}"}

    slugs = []
    for i in range(n):
        r = await client.post(
            "/api/v1/links/",
            json={"original_url": f"https://example.com/page/{i}"},
            headers=headers,
        )
        r.raise_for_status()
        slugs.append(r.json()["slug"])
    return slugs


async def timed_get(client: httpx.AsyncClient, path: str) -> tuple[float, int]:
    start = time.perf_counter()
    r = await client.get(path)
    return (time.perf_counter() - start) * 1000, r.status_code


async def run_latency(base: str, n: int) -> None:
    async with httpx.AsyncClient(base_url=base, follow_redirects=False, timeout=10) as c:
        print(f"Creating {n} links...")
        slugs = await create_links(c, n)

        # warm up the connection / app so the first sample isn't an outlier
        for _ in range(20):
            await c.get("/health")

        miss, hit = [], []
        for slug in slugs:
            t, code = await timed_get(c, f"/{slug}")  # 1st request -> cache miss
            assert code in (302, 307), f"unexpected {code} for {slug}"
            miss.append(t)
            t, code = await timed_get(c, f"/{slug}")  # 2nd request -> cache hit
            hit.append(t)

        print("\nRedirect latency (sequential, single client):")
        m = report("cache MISS (DB)", miss)
        h = report("cache HIT (Redis)", hit)
        print(
            f"\n  -> Redis cache cuts p50 latency by "
            f"{(1 - h['p50'] / m['p50']) * 100:.0f}% "
            f"({m['p50']:.1f}ms -> {h['p50']:.1f}ms), "
            f"p99 by {(1 - h['p99'] / m['p99']) * 100:.0f}%"
        )


async def run_load(base: str, n_links: int, concurrency: int, duration: float) -> None:
    limits = httpx.Limits(max_connections=concurrency, max_keepalive_connections=concurrency)
    async with httpx.AsyncClient(
        base_url=base, follow_redirects=False, timeout=10, limits=limits
    ) as c:
        print(f"Creating {n_links} links and warming the cache...")
        slugs = await create_links(c, n_links)
        for slug in slugs:
            await c.get(f"/{slug}")

        latencies: list[float] = []
        errors = 0
        error_kinds: dict[str, int] = {}
        deadline = time.perf_counter() + duration

        async def worker(idx: int) -> None:
            nonlocal errors
            i = idx
            while time.perf_counter() < deadline:
                try:
                    t, code = await timed_get(c, f"/{slugs[i % len(slugs)]}")
                    if code in (302, 307):
                        latencies.append(t)
                    else:
                        errors += 1
                except httpx.HTTPError as e:
                    errors += 1
                    error_kinds[type(e).__name__] = error_kinds.get(type(e).__name__, 0) + 1
                i += 1

        print(f"Running {concurrency} concurrent clients for {duration:.0f}s...")
        start = time.perf_counter()
        await asyncio.gather(*(worker(i) for i in range(concurrency)))
        elapsed = time.perf_counter() - start

        total = len(latencies) + errors
        print(f"\nLoad test ({concurrency} concurrent clients, {elapsed:.1f}s):")
        print(f"  successful redirects: {len(latencies)}   errors: {errors} "
              f"({errors / max(total, 1) * 100:.2f}%) {error_kinds or ''}")
        print(f"  throughput:           {len(latencies) / elapsed:.0f} req/s")
        report("cached redirect", latencies)


async def run_ratelimit(base: str, limit: int) -> None:
    async with httpx.AsyncClient(base_url=base, timeout=10) as c:
        total = limit + 20
        codes = []
        for _ in range(total):
            r = await c.get("/api/v1/auth/me")  # unauthenticated: cheap 401
            codes.append(r.status_code)

        first_429 = next((i + 1 for i, s in enumerate(codes) if s == 429), None)
        allowed = sum(1 for s in codes if s != 429)
        blocked = codes.count(429)
        print(f"\nRate limiter ({total} requests from one IP within the window):")
        print(f"  allowed: {allowed}   blocked (429): {blocked}   first 429 at request #{first_429}")
        ok = allowed == limit and blocked == total - limit
        print(f"  -> {'PASS' if ok else 'CHECK'}: expected exactly {limit} allowed")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("mode", choices=["latency", "load", "ratelimit"])
    p.add_argument("--base-url", default="http://127.0.0.1:8000")
    p.add_argument("--links", type=int, default=200)
    p.add_argument("--concurrency", type=int, default=50)
    p.add_argument("--duration", type=float, default=20)
    p.add_argument("--limit", type=int, default=60)
    a = p.parse_args()

    if a.mode == "latency":
        asyncio.run(run_latency(a.base_url, a.links))
    elif a.mode == "load":
        asyncio.run(run_load(a.base_url, min(a.links, 50), a.concurrency, a.duration))
    else:
        asyncio.run(run_ratelimit(a.base_url, a.limit))


if __name__ == "__main__":
    main()
