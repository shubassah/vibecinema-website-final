"""Movie Shelf FastAPI cache service: TMDB + YouTube data, sentiment analysis, PostgreSQL-backed cache."""
from __future__ import annotations

import asyncio
import logging
import os
import httpx
import sys
import time
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime
from typing import Any, AsyncIterator, Awaitable, Callable

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from . import cache
from .analysis import analyze, SENTIMENT_API_URL
from .clients import collect_review_comments, poster_url, tmdb, trailer_from_tmdb, youtube_trailer_search
from .config import settings
from .db import Base, MovieRecord, YoutubeComment, make_engine, make_session_factory

if sys.platform == "win32":  # psycopg's async mode cannot run on the Windows Proactor loop
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

log = logging.getLogger("cache-service")
LIST_KINDS = ("popular", "now-playing", "upcoming", "top-rated")
LIST_PATHS = {"popular": "popular", "now-playing": "now_playing", "upcoming": "upcoming", "top-rated": "top_rated"}

engine: AsyncEngine | None = None
session_factory: async_sessionmaker[AsyncSession] | None = None
database_error: str | None = None


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    global engine, session_factory, database_error
    if settings.database_url:
        try:
            engine = make_engine(settings.database_url)
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            session_factory = make_session_factory(engine)
        except Exception as exc:  # keep serving (uncached) and report the problem in /health
            database_error = f"{type(exc).__name__}: {exc}"
            session_factory = None
            log.error("Database unavailable: %s", database_error)
    missing = settings.missing_keys()
    if missing:
        log.warning("Cache service is NOT ready; missing: %s", ", ".join(missing))
    yield
    await stop_analysis_jobs()
    if engine is not None:
        await engine.dispose()


app = FastAPI(title="Movie Shelf FastAPI Cache Service", lifespan=lifespan)
router = APIRouter(prefix="/api")


async def get_session() -> AsyncIterator[AsyncSession | None]:
    if session_factory is None:
        yield None
        return
    async with session_factory() as session:
        yield session


Session = Depends(get_session)

# ---- single-flight: concurrent identical requests share one upstream fetch -------------------
_inflight: dict[str, asyncio.Future[Any]] = {}

async def single_flight(key: str, factory: Callable[[], Awaitable[Any]]) -> Any:
    existing = _inflight.get(key)
    if existing is None:
        existing = asyncio.ensure_future(factory())
        _inflight[key] = existing
        def done(task):
            if _inflight.get(key) is task:
                _inflight.pop(key, None)
            if not task.cancelled():
                task.exception()  # retrieve errors even if the original caller disconnected
        existing.add_done_callback(done)
    return await asyncio.shield(existing)


# ---- persistence helpers ---------------------------------------------------------------------
def _parse_date(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value[:10]) if value else None
    except ValueError:
        return None


def _parse_ts(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None
    except ValueError:
        return None


async def persist_movie(session: AsyncSession | None, movie: dict[str, Any], analysis: dict[str, Any] | None = None) -> None:
    if session is None:
        return
    try:
        data = {**movie, "analysis": analysis} if analysis else movie
        await session.merge(MovieRecord(tmdb_id=movie["id"], title=movie.get("title") or "Untitled movie", release_date=_parse_date(movie.get("release_date")), data=data))
        await session.commit()
    except Exception as exc:
        log.warning("persist_movie failed: %s", exc)
        await session.rollback()


async def persist_comments(session: AsyncSession | None, tmdb_id: int, comments: list[dict[str, Any]]) -> None:
    if session is None or not comments:
        return
    try:
        ids = [c["id"] for c in comments]
        existing = set((await session.execute(select(YoutubeComment.id).where(YoutubeComment.id.in_(ids)))).scalars())
        for c in comments:
            if c["id"] in existing:
                continue
            session.add(YoutubeComment(id=c["id"], tmdb_id=tmdb_id, video_id=c["video_id"], author_name=c.get("author_name"), text=c["text"], like_count=c.get("like_count") or 0, published_at=_parse_ts(c.get("published_at")), data=c["data"]))
        await session.commit()
    except Exception as exc:
        log.warning("persist_comments failed: %s", exc)
        await session.rollback()


# ---- data loaders ----------------------------------------------------------------------------
async def fetch_movie_details(tmdb_id: int) -> dict[str, Any]:
    details = await tmdb(f"/movie/{tmdb_id}", {"append_to_response": "credits,videos", "include_video_language": "en,null"})
    credits = details.pop("credits", {})
    videos = details.pop("videos", {})
    movie = {
        "id": details["id"], "title": details.get("title"), "overview": details.get("overview"),
        "poster_url": poster_url(details.get("poster_path")), "release_date": details.get("release_date"),
        "vote_average": details.get("vote_average"), "vote_count": details.get("vote_count"),
        "popularity": details.get("popularity"),
        "genres": [g["name"] for g in details.get("genres", [])], "runtime": details.get("runtime"), "tagline": details.get("tagline"),
        "cast": [{"name": c.get("name"), "character": c.get("character")} for c in credits.get("cast", [])[:10]],
        "director": next((c.get("name") for c in credits.get("crew", []) if c.get("job") == "Director"), None),
    }
    movie["trailer"] = trailer_from_tmdb(videos) or await youtube_trailer_search(movie["title"] or "", movie.get("release_date"))
    return movie


async def load_details(session: AsyncSession | None, tmdb_id: int) -> dict[str, Any]:
    key = f"movie:{tmdb_id}:details"
    async def run():
        # The shared task owns its DB session; no request-scoped session can close underneath it.
        async def read(db):
            return await cache.cached(db, key, "movie-details",
                lambda m: cache.dynamic_ttl(cache.DETAILS_TTL, m.get("release_date"), m.get("popularity")),
                lambda: fetch_movie_details(tmdb_id))
        if session_factory is None:
            return await read(None)
        async with session_factory() as db:
            return await read(db)
    return await single_flight(key, run)


# ---- bounded, shared review jobs -------------------------------------------------------------
# One active model job per process. Newly opened movies jump ahead of recent queued jobs;
# after 60 seconds a queued job gains FIFO priority. Running jobs are never interrupted.
MAX_QUEUED_JOBS = 8
MAX_FINISHED_JOBS = 24
FINISHED_JOB_TTL = 900
_jobs: dict[str, dict[str, Any]] = {}
_active_movies: dict[int, str] = {}
_worker: asyncio.Task | None = None


def _job_view(job):
    return {k: job[k] for k in ("job_id", "movie_id", "state", "processed", "total", "analysis", "stale", "revision", "error")}


def _update_job(job, **values):
    job.update(values)
    job["revision"] += 1


def _prune_jobs():
    finished = sorted((j for j in _jobs.values() if j["state"] in ("complete", "error")), key=lambda j: j["finished"])
    for index, j in enumerate(finished):
        if time.monotonic() - j["finished"] > FINISHED_JOB_TTL or index < len(finished) - MAX_FINISHED_JOBS:
            _jobs.pop(j["job_id"], None)


async def _previous_analysis(session, movie):
    key = f"movie:{movie['id']}:analysis:v2"
    ttl = cache.analysis_ttl(movie.get("release_date"), movie.get("popularity"))
    previous, fresh = await cache.cache_snapshot(session, key)
    if ttl == 0:
        fresh = False  # release-window policy is still always refresh
    if (not previous or not previous.get("comments_used")) and session is not None:
        try:
            record = await session.get(MovieRecord, movie["id"])
            old = (record.data or {}).get("analysis") if record else None
            await session.commit()
            if old and old.get("pipeline_version") == 2 and old.get("comments_used"):
                # MovieRecord stores the last successful result, even on bypass dates.
                previous, fresh = old, False
        except Exception:
            await session.rollback()
    if previous and previous.get("pipeline_version") != 2:
        previous, fresh = None, False
    return previous, fresh


async def _run_job(job):
    movie = job["movie"]
    tmdb_id = movie["id"]
    ttl = cache.analysis_ttl(movie.get("release_date"), movie.get("popularity"))
    old = job["analysis"] if job["stale"] else None
    started = time.monotonic()
    loop = asyncio.get_running_loop()
    try:
        _update_job(job, state="collecting")
        comments, errors = await collect_review_comments(movie.get("title") or "", movie.get("release_date"), tmdb_id)
        _update_job(job, state="analyzing", total=len(comments))
        def progress(snapshot, processed, total):
            loop.call_soon_threadsafe(_update_job_progress, job, snapshot, processed, total)
        result = await asyncio.to_thread(analyze, comments, errors, progress)
        # If upstream collection failed, never destroy a useful previous analysis.
        if old and old.get("comments_used") and not result.get("comments_used") and errors:
            _update_job(job, state="error", analysis=old, stale=True, error="Fresh reviews are unavailable; showing the last completed analysis.")
            return
        _update_job(job, state="saving", processed=len(comments), analysis=result, stale=False)
        if session_factory is not None:
            async with session_factory() as db:
                await persist_comments(db, tmdb_id, comments)
                await persist_movie(db, movie, result)
                if ttl:
                    await cache.cache_set(db, f"movie:{tmdb_id}:analysis:v2", "review-analysis", result,
                        ttl if result.get("comments_used") else settings.cache_min_ttl_seconds)
        _update_job(job, state="complete", analysis=result, stale=False, processed=len(comments))
        logging.getLogger("uvicorn.error").info("review job movie=%s comments=%s used=%s seconds=%.2f", tmdb_id, len(comments), result.get("comments_used"), time.monotonic()-started)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning("Review job movie=%s failed: %s", tmdb_id, type(exc).__name__)
        _update_job(job, state="error", analysis=old or job["analysis"], stale=bool(old), error="Review processing failed. Reopen this movie to retry.")
    finally:
        if job["state"] not in ("complete", "error"):
            _update_job(job, state="error", error="Review processing was interrupted. Reopen to retry.")
        job["finished"] = time.monotonic()
        job["done"].set()
        _active_movies.pop(tmdb_id, None)
        _prune_jobs()


def _update_job_progress(job, snapshot, processed, total):
    if job["state"] != "analyzing":
        return
    # Keep the previous COMPLETE score visible until fresh processing finishes.
    _update_job(job, processed=processed, total=total, **({} if job["stale"] else {"analysis":snapshot}))


async def _drain_jobs():
    global _worker
    try:
        while True:
            queued = [j for j in _jobs.values() if j["state"] == "queued"]
            if not queued:
                return
            aged = [j for j in queued if time.monotonic() - j["created"] >= 60]
            job = min(aged, key=lambda j:j["created"]) if aged else max(queued, key=lambda j:j["priority"])
            await _run_job(job)
    finally:
        _worker = None


async def stop_analysis_jobs():
    if _worker is not None:
        _worker.cancel()
        await asyncio.gather(_worker, return_exceptions=True)
    for job in _jobs.values():
        if not job["done"].is_set():
            job["done"].set()
    _jobs.clear()
    _active_movies.clear()


async def start_analysis(session, movie):
    global _worker
    tmdb_id = movie["id"]
    _prune_jobs()
    existing = _jobs.get(_active_movies.get(tmdb_id, ""))
    if existing:
        existing["priority"] = time.monotonic()
        return existing
    previous, fresh = await _previous_analysis(session, movie)
    # Recheck after the await: other requests may have started the same movie.
    existing = _jobs.get(_active_movies.get(tmdb_id, ""))
    if existing:
        existing["priority"] = time.monotonic()
        return existing
    if fresh:
        n = previous.get("comments_received", 0)
        return dict(job_id=None, movie_id=tmdb_id, state="complete", processed=n, total=n, analysis=previous, stale=False, revision=0, error=None)
    if sum(j["state"] == "queued" for j in _jobs.values()) >= MAX_QUEUED_JOBS:
        if previous:
            return dict(job_id=None, movie_id=tmdb_id, state="error", processed=0, total=None, analysis=previous, stale=True, revision=0, error="Review queue is busy. Reopen shortly to refresh.")
        raise HTTPException(503, "Review queue is busy. Please retry shortly.")
    now = time.monotonic()
    job = dict(job_id=uuid.uuid4().hex, movie_id=tmdb_id, movie=movie, state="queued", processed=0, total=None,
               analysis=previous, stale=bool(previous), revision=0, error=None, created=now, priority=now, done=asyncio.Event())
    _jobs[job["job_id"]] = job
    _active_movies[tmdb_id] = job["job_id"]
    if _worker is None or _worker.done():
        _worker = asyncio.create_task(_drain_jobs())
    return job


async def load_analysis(session: AsyncSession | None, movie: dict[str, Any]) -> dict[str, Any]:
    """Legacy endpoints keep their original final-result shape and share the same jobs."""
    job = await start_analysis(session, movie)
    if job.get("done") is not None:
        await job["done"].wait()
    if job["state"] == "complete" or job.get("stale"):
        return job["analysis"]
    raise HTTPException(503, job.get("error") or "Review processing unavailable")


# ---- routes ----------------------------------------------------------------------------------
async def health() -> JSONResponse:
    missing = settings.missing_keys()
    body = {
        "ok": not missing, "ready": not missing, "missing": missing,
        "database": session_factory is not None, "tmdb": bool(settings.tmdb_api_key), "youtube": bool(settings.youtube_api_key),
    }
    if settings.database_url and session_factory is None:
        body["database_error"] = database_error or "Database not initialised"
    if os.getenv("NODE_ENV") == "production":
        model_ready = False
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                response = await client.get(f"{SENTIMENT_API_URL}/health")
                report = response.json()
                model_ready = response.is_success and report.get("pipeline_version") == 2 and report.get("hinglish_detector") is True and "Neutral" in report.get("classes", [])
        except Exception:
            pass
        ready = not missing and session_factory is not None and model_ready
        body.update(ok=ready, ready=ready, sentiment_model=model_ready)
        body.pop("database_error", None)
        return JSONResponse(body, status_code=200 if ready else 503)
    return JSONResponse(body, status_code=200 if not missing else 503)


app.add_api_route("/health", health, methods=["GET"])
router.add_api_route("/health", health, methods=["GET"])


@router.get("/search")
async def search(q: str = Query(min_length=1), page: int = Query(1, ge=1), session: AsyncSession | None = Session) -> dict[str, Any]:
    async def fetch() -> dict[str, Any]:
        result = await tmdb("/search/movie", {"query": q, "page": page, "include_adult": "false"})
        items = [
            {"id": i.get("id"), "title": i.get("title"), "overview": i.get("overview"), "release_date": i.get("release_date"),
             "vote_average": i.get("vote_average"), "vote_count": i.get("vote_count"), "genre_ids": i.get("genre_ids", []), "poster_url": poster_url(i.get("poster_path"))}
            for i in result.get("results", [])
        ]
        return {"page": result.get("page", page), "total_pages": result.get("total_pages", 1), "results": items}

    # Search terms are not persisted; Express keeps a short shared RAM response cache.
    return await single_flight(f"search:{q.strip().lower()}:{page}", fetch)


def _register_list(kind: str) -> None:
    async def list_movies(page: int = Query(1, ge=1), session: AsyncSession | None = Session) -> dict[str, Any]:
        async def fetch() -> dict[str, Any]:
            result = await tmdb(f"/movie/{LIST_PATHS[kind]}", {"page": page})
            return {**result, "results": [{**x, "poster_url": poster_url(x.get("poster_path"))} for x in result.get("results", [])]}

        return await cache.cached(session, f"list:{kind}:{page}", "movie-list", cache.LIST_TTL, fetch)

    router.add_api_route(f"/movies/{kind}", list_movies, methods=["GET"], name=f"list_{kind}")


for _kind in LIST_KINDS:  # registered before /movies/{movie_id} so "popular" etc. are not read as ids
    _register_list(_kind)


@router.get("/movies/genres")
async def genres(session: AsyncSession | None = Session):
    return await cache.cached(session, "movie-genres", "genres", cache.LIST_TTL, lambda: tmdb("/genre/movie/list"))


@router.get("/movies/discover")
async def discover(genre: int | None = Query(None, ge=1, le=99999), year: int | None = Query(None, ge=1800, le=2199), language: str | None = Query(None, pattern=r"^[a-z]{2}$"), sort: str = Query("popularity.desc", pattern=r"^(popularity.desc|vote_average.desc|primary_release_date.desc)$"), rating: int = Query(0, ge=0, le=10), page: int = Query(1, ge=1, le=50)):
    params: dict[str, Any] = {"include_adult":"false", "sort_by":sort, "page":page}
    if genre: params["with_genres"] = genre
    if year: params["primary_release_year"] = year
    if language: params["with_original_language"] = language
    if rating: params["vote_average.gte"] = rating
    if rating or sort == "vote_average.desc": params["vote_count.gte"] = 50
    async def fetch():
        result = await tmdb("/discover/movie", params)
        return {**result, "results":[{**m,"poster_url":poster_url(m.get("poster_path"))} for m in result.get("results",[])]}
    return await single_flight(f"discover:{params}", fetch)


@router.get("/movies/{movie_id}")
async def movie_details(movie_id: int, session: AsyncSession | None = Session) -> dict[str, Any]:
    return await load_details(session, movie_id)


@router.get("/movies/{movie_id}/analysis-progress")
async def movie_analysis_start(movie_id: int, session: AsyncSession | None = Session):
    job = await start_analysis(session, await load_details(session, movie_id))
    return JSONResponse(_job_view(job), headers={"Cache-Control":"no-store"})


@router.get("/movies/{movie_id}/analysis-progress/{job_id}")
async def movie_analysis_progress(movie_id: int, job_id: str):
    _prune_jobs()
    job = _jobs.get(job_id)
    if not job or job["movie_id"] != movie_id:
        raise HTTPException(404, "Review job expired; reopen to restart.")
    return JSONResponse(_job_view(job), headers={"Cache-Control":"no-store"})


@router.get("/movies/{movie_id}/analysis")
async def movie_analysis(movie_id: int, session: AsyncSession | None = Session) -> dict[str, Any]:
    return await load_analysis(session, await load_details(session, movie_id))


@router.get("/movies/{movie_id}/full")
async def movie_full(movie_id: int, session: AsyncSession | None = Session) -> dict[str, Any]:
    movie = await load_details(session, movie_id)
    return {"movie": movie, "analysis": await load_analysis(session, movie)}


@router.get("/movies/{movie_id}/reviews")
async def movie_reviews(movie_id: int, session: AsyncSession | None = Session) -> dict[str, Any]:
    analysis = await load_analysis(session, await load_details(session, movie_id))
    return {"source": "youtube", "reviews": analysis.get("positive_reviews", []) + analysis.get("negative_reviews", []), "analysis": analysis}


@router.get("/movies/{movie_id}/trailer")
async def movie_trailer(movie_id: int, session: AsyncSession | None = Session) -> dict[str, Any]:
    movie = await load_details(session, movie_id)
    return {"source": "youtube", "trailer": movie.get("trailer")}


@router.get("/movies/{movie_id}/recommendations")
async def recommendations(movie_id: int, session: AsyncSession | None = Session) -> dict[str, Any]:
    async def fetch():
        data = await tmdb(f"/movie/{movie_id}/recommendations", {"page": 1})
        return {"results": [{**x, "poster_url": poster_url(x.get("poster_path"))} for x in data.get("results", [])]}
    return await cache.cached(session, f"movie:{movie_id}:recommendations", "recommendations", cache.LIST_TTL, fetch)

app.include_router(router)
