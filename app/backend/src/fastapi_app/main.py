import asyncio
import logging
import math
import structlog
from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from prometheus_fastapi_instrumentator import Instrumentator

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.responses import PlainTextResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from .core.config import settings
from .core.cache import init_cache, close_cache
from .core.http_client import init_http_client, close_http_client
from .core.scheduler import (
    add_discord_delivery_job,
    add_discovery_job,
    add_enrichment_job,
    add_market_price_refresh_job,
    add_watchlist_matcher_job,
    create_scheduler,
    stop_scheduler,
)
from .core.logging import setup_logging, RequestIDMiddleware
from .core.token_cipher import is_token_cipher_configured
from .db import async_engine, Base
from .core.esi_client_class import ESIClient  # For manual ESI client creation
from .core.esi_governor import EsiGovernor
from .services.background_aggregation import ContractAggregationService  # For manual service creation
from .services.contract_enrichment import ContractEnrichmentService
from .services.watchlist_matcher import WatchlistMatcherService
from .services.discord_delivery import DiscordDeliveryService
from .services.discord_pause import DiscordPause
from .services.market_price_refresh import MarketPriceRefreshService
from .api import contracts as contracts_router
from .api import auth as auth_router
from .api import ops as ops_router
from .api import saved_searches as saved_searches_router
from .api import watchlist as watchlist_router
from .api import notifications as notifications_router
from .api import discord_webhook as discord_webhook_router
from .models import contracts  # This import is crucial for Base.metadata to find the tables.
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

# Configure basic logging for early startup messages
# This will be enhanced with structured logging in the lifespan function
logging.basicConfig(level=logging.INFO, format='%(levelname)s:     %(name)s - %(message)s')


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manages application startup and shutdown events."""
    # Startup logic
    # Setup structured logging first
    setup_logging(settings)
    validate_sso_configuration()

    await create_db_tables()
    init_http_client(app)
    await init_cache(app)

    # Initialize and start the scheduler
    scheduler = create_scheduler(app, settings)
    # One for the whole process: ESI counts the errors of ingestion and of user requests
    # together, so both kinds of client must share what is known about them.
    app.state.esi_governor = EsiGovernor()
    # Each job has an ESI client of its own: a client keeps its connections and its run's
    # deadline on itself, so two overlapping jobs would close each other's.
    contract_write_lock = asyncio.Lock()
    aggregation_service = ContractAggregationService(
        esi_client=ESIClient(settings=settings, governor=app.state.esi_governor),
        settings=settings,
        write_lock=contract_write_lock,
    )
    add_discovery_job(scheduler, aggregation_service, settings)
    matcher_service = WatchlistMatcherService(settings=settings)
    enrichment_service = ContractEnrichmentService(
        esi_client=ESIClient(settings=settings, governor=app.state.esi_governor),
        settings=settings,
        write_lock=contract_write_lock,
        matcher=matcher_service,
    )
    add_enrichment_job(scheduler, enrichment_service, settings)
    add_watchlist_matcher_job(scheduler, matcher_service, settings)
    delivery_service = DiscordDeliveryService(settings, app.state.discord_pause)
    add_discord_delivery_job(scheduler, delivery_service, settings)
    price_service = MarketPriceRefreshService(
        # Its own client, because a client's connections last for one job's run. It has no
        # patience for rate limits: a refused pull ends, which leaves the rest to ingestion.
        esi_client=ESIClient(
            settings=settings, governor=app.state.esi_governor, rate_limit_wait_budget=0
        ),
        settings=settings,
    )
    add_market_price_refresh_job(scheduler, price_service, settings)
    scheduler.start()
    logging.info("Application startup complete with all services initialized.")

    yield  # The application runs here

    # Shutdown logic
    if hasattr(app.state, "scheduler") and app.state.scheduler.running:
        await stop_scheduler(app.state.scheduler)
        logging.info("Scheduler has been shut down.")
    await close_http_client(app)
    await close_cache(app)
    logging.info("Application shutdown complete.")


app = FastAPI(
    title="Hangar Bay API",
    description="API for the Hangar Bay application, providing access to EVE Online public contract data and related services.",
    version="0.1.0",
    lifespan=lifespan,
    # Additional OpenAPI metadata can be added here
    # See: https://fastapi.tiangolo.com/tutorial/metadata/
)

# Shared by the webhook settings API and the delivery job, so that a pause stops both.
app.state.discord_pause = DiscordPause()

# Add global exception handler FIRST, before middleware


@app.exception_handler(Exception)
async def generic_exception_handler(request: Request, exc: Exception):
    """
    Global exception handler to catch any unhandled exceptions and return a
    standardized 500 error response.
    """
    # Use structlog to log the exception with context
    logger = structlog.get_logger("uvicorn.error")
    logger.error(
        "unhandled_exception",
        exc_info=exc,
        error_message=str(exc),
    )
    return JSONResponse(
        status_code=500,
        content={"detail": "An unexpected server error occurred."},
    )


def _json_safe(value):
    """Coerce what Starlette's JSON encoder cannot render, recursing through dict/list containers:
    non-finite floats (inf/-inf/nan) to their string form, and lone surrogates, which UTF-8 cannot
    encode, to their escape sequence."""
    if isinstance(value, str):
        return value.encode("utf-8", "backslashreplace").decode("utf-8")
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, dict):
        return {_json_safe(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_safe(v) for v in value]
    return value


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """Return the standard 422 body even when a rejected value cannot be rendered as JSON.

    Pydantic echoes the offending input in every error entry. A client sending the JSON number
    1e309 (which parses to inf) or a NaN token would otherwise crash Starlette's allow_nan=False
    encoder while it renders the 422, surfacing a 500. So would text holding half of a surrogate
    pair, which JSON can escape but UTF-8 cannot encode. Stringifying those inputs keeps the
    {"detail": [...]} shape valid JSON; behaviour is identical to FastAPI's default handler for
    every other input.
    """
    return JSONResponse(
        status_code=422, content={"detail": _json_safe(jsonable_encoder(exc.errors()))}
    )

# Add RequestID middleware for structured logging correlation
app.add_middleware(RequestIDMiddleware)

# Setup Prometheus metrics instrumentation
instrumentator = Instrumentator(
    should_group_status_codes=False,
    should_ignore_untemplated=True,
    should_respect_env_var=False,  # Always enable metrics
    should_instrument_requests_inprogress=True,
    excluded_handlers=[],  # Don't exclude metrics endpoint
    inprogress_name="hangar_bay_requests_inprogress",
    inprogress_labels=True,
)
instrumentator.instrument(app)


@app.get("/metrics", include_in_schema=False)
async def metrics(request: Request):
    """Prometheus exposition, bearer-gated when METRICS_TOKEN is set (spec §8.3);
    an empty token (dev default) leaves the endpoint open."""
    token = settings.METRICS_TOKEN.get_secret_value()
    if token and request.headers.get("authorization") != f"Bearer {token}":
        raise HTTPException(status_code=401, detail="Unauthorized")
    return PlainTextResponse(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/")
async def read_root():
    return {
        "message": f"Welcome to Hangar Bay API - {settings.ENVIRONMENT} environment"
    }


@app.get("/health")
async def health_check():
    return {"status": "ok"}


async def create_db_tables():
    """
    Drops and recreates database tables to keep the dev schema current (ENV-2).
    Development-only: production schema management is future migrations work (M2 SSO design spec §8, future work).

    Fail-closed gate (P1): two independent conditions, and ENVIRONMENT is
    secure-by-default. An OMITTED ENVIRONMENT resolves to "production" (see
    core/config.py), so an operator who forgets to set it never trips this path
    even if DB_RECREATE_ON_STARTUP was inherited/copied as true. Recreate requires
    BOTH ENVIRONMENT == "development" AND DB_RECREATE_ON_STARTUP true, set
    explicitly — .env.example sets both, preserving the dev workflow.
    """
    if settings.ENVIRONMENT != "development" or not settings.DB_RECREATE_ON_STARTUP:
        logger.info(
            "Skipping destructive create_db_tables (ENVIRONMENT=%s, DB_RECREATE_ON_STARTUP=%s).",
            settings.ENVIRONMENT, settings.DB_RECREATE_ON_STARTUP,
        )
        return
    logger.info("Dropping and recreating database tables...")
    async with async_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    logger.info("Database tables successfully recreated.")


def validate_sso_configuration() -> None:
    """Two-tier SSO configuration diagnostic (M4 spec §6).

    Tier (a): the trio {ESI_CLIENT_ID, ESI_CLIENT_SECRET, TOKEN_CIPHER_KEYS} wholly
    empty → warn in every environment and continue; SSO-less operation is valid, the
    marketplace works anonymously.
    Tier (b), production only: a partially-configured trio, or any of the trio set
    while ESI_SSO_CALLBACK_URL/FRONTEND_ORIGIN still contains localhost, is always a
    deploy mistake — fail startup naming the offending fields. Outside production a
    partial trio only warns, and localhost URLs are the correct dev configuration
    (the registered dev callback), so they stay silent there.
    """
    trio = {
        "ESI_CLIENT_ID": bool(settings.ESI_CLIENT_ID),
        "ESI_CLIENT_SECRET": bool(settings.ESI_CLIENT_SECRET.get_secret_value()),
        "TOKEN_CIPHER_KEYS": is_token_cipher_configured(),
    }
    if not any(trio.values()):
        # Only login and callback are guarded (require_sso_configured) — logout
        # stays operational (204) regardless, so the message must name the two
        # affected routes rather than claim the whole /auth/sso/* family 503s.
        logger.warning(
            "EVE SSO is not configured (ESI_CLIENT_ID/TOKEN_CIPHER_KEYS empty); "
            "/auth/sso/login and /auth/sso/callback return 503."
        )
        return
    problems = []
    if not all(trio.values()):
        missing = [name for name, configured in trio.items() if not configured]
        problems.append("missing " + ", ".join(missing))
    if settings.ENVIRONMENT == "production":
        for field in ("ESI_SSO_CALLBACK_URL", "FRONTEND_ORIGIN"):
            if "localhost" in getattr(settings, field):
                problems.append(f"{field} contains localhost")
        if problems:
            raise RuntimeError("SSO misconfiguration: " + "; ".join(problems))
    elif problems:
        logger.warning("SSO misconfiguration: " + "; ".join(problems))


# Include API routers
# The /api/v1 prefix is handled by the frontend proxy configuration.
# The router is included here without a prefix to match the incoming requests.
app.include_router(contracts_router.router)
app.include_router(auth_router.router)      # /auth/sso/login|callback|logout (bare, PROXY-1)
app.include_router(auth_router.me_router)   # /me (bare)
app.include_router(saved_searches_router.router)   # /me/saved-searches/* (bare, PROXY-1)
app.include_router(watchlist_router.router)   # /me/watchlist-items (bare, PROXY-1)
app.include_router(notifications_router.router)           # /me/notifications (bare, PROXY-1)
app.include_router(notifications_router.settings_router)  # /me/notification-settings (bare)
app.include_router(discord_webhook_router.router)         # /me/discord-webhook (bare)
app.include_router(ops_router.router)                     # /ready (bare; Render health-check gate)

# Further application setup, routers, middleware, etc., will go here
