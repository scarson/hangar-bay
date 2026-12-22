from typing import Optional

import httpx
from fastapi import Depends, HTTPException, Request, status
from redis.asyncio import Redis

from .config import Settings, get_settings
from .deadline import Deadline
from .esi_client_class import ESIClient

# How long one user request may spend on ESI, over all of its calls and their retries.
REQUEST_DEADLINE_SECONDS = 10.0


async def get_cache(request: Request) -> Redis:
    """
    FastAPI dependency to get the initialized Redis client from the app state.
    Raises HTTPException if the client is not available.
    """
    redis_client = getattr(request.app.state, "redis", None)
    if redis_client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Redis client is not available.",
        )
    return redis_client


async def get_http_client(request: Request) -> httpx.AsyncClient:
    """
    FastAPI dependency to get the shared httpx.AsyncClient from the app state.
    Raises HTTPException if the client is not available.
    """
    http_client = getattr(request.app.state, "http_client", None)
    if http_client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="HTTP client is not available.",
        )
    return http_client


async def get_esi_client(
    request: Request,
    settings: Settings = Depends(get_settings),
    http_client: httpx.AsyncClient = Depends(get_http_client),
    redis_client: Redis = Depends(get_cache),
) -> ESIClient:
    """
    FastAPI dependency to get an instance of the ESIClient, configured with
    shared, application-level HTTP and Redis clients.
    """
    # User requests fail fast to the same 502 rather than holding the connection
    # through ESI's cool-down; background ingestion (main.py's ESIClient) keeps
    # the default 60s patience.
    return ESIClient(
        settings=settings,
        http_client=http_client,
        redis_client=redis_client,
        rate_limit_wait_budget=1.0,
        caller="request",
        deadline=Deadline.after(REQUEST_DEADLINE_SECONDS),
        # Shared with ingestion. Absent where the lifespan has not run, as in tests.
        governor=getattr(request.app.state, "esi_governor", None),
    )
