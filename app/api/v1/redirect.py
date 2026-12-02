from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from datetime import datetime, timezone
from app.db.session import get_db
from app.models.link import Link
from app.core.redis import get_redis
from redis.asyncio import Redis
from loguru import logger
from app.core.utils import RESERVED_SLUGS
from app.tasks.analytics import record_click
router = APIRouter(tags=["redirect"])


def enqueue_click(link_id: str, ip: str, user_agent: str, referrer: str) -> None:
    # record_click.delay() is a blocking network call to the Celery broker.
    # It runs as a background task (Starlette executes sync callables in a
    # threadpool after the response is sent), so it never blocks the event loop.
    try:
        record_click.delay(link_id, ip, user_agent, referrer)
    except Exception:
        logger.warning(f"Celery unavailable | link_id={link_id}")


def schedule_click(background_tasks: BackgroundTasks, link_id: str, request: Request) -> None:
    background_tasks.add_task(
        enqueue_click,
        link_id,
        request.client.host,
        request.headers.get("user-agent", ""),
        request.headers.get("referer", ""),
    )


@router.get("/{slug}")
async def redirect(
    slug: str,
    request: Request,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis)
):
    if slug in RESERVED_SLUGS:
            raise HTTPException(status_code=404, detail="Not found")
    try:
        cached = await redis.get(f"slug:{slug}")
        if cached:
            logger.info(f"CACHE HIT | slug={slug}")
            link_id, original_url = cached.split("|", 1)
            schedule_click(background_tasks, link_id, request)
            return RedirectResponse(url=original_url)
        # Cache miss query db
    except Exception:
        logger.warning(f"Redis unavialable | slug={slug} | failing back to DB")

    result = await db.execute(
        select(Link).where(Link.slug == slug, Link.is_active == True)
    )
    link = result.scalar_one_or_none()

    if not link:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Link not found")

    # calculate TTL
    if link.expires_at:
        seconds_until_expiry = int((link.expires_at - datetime.now(timezone.utc)).total_seconds())
        if seconds_until_expiry <= 0:
            raise HTTPException(status_code=410, detail="Link has expired")
        ttl = min(86400, seconds_until_expiry)
    else:
        ttl = 86400

    try:
        await redis.set(f"slug:{slug}", f"{link.id}|{str(link.original_url)}", ex=ttl)
    except Exception:
        logger.warning(f"Redis cache set failed | slug={slug}")

    schedule_click(background_tasks, str(link.id), request)

    logger.info(f"CACHE MISS | slug={slug} | querying DB")
    return RedirectResponse(url=str(link.original_url))