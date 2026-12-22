# ABOUTME: /me/discord-webhook — read, save, test and remove the Discord channel for watchlist alerts.
# ABOUTME: The pasted URL is a credential: no response, validation errors included, ever repeats it.
from typing import Any, Callable, Coroutine

from fastapi import APIRouter, Depends, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.current_user import get_current_user
from ..core.dependencies import get_cache
from ..db import get_db
from ..models import User
from ..schemas.account import DiscordWebhookStatusSchema, DiscordWebhookUpdate
from ..schemas.auth import ErrorDetail
from ..services import discord_webhook_service
from ..services.discord_pause import DiscordPause


class SecretBodyRoute(APIRoute):
    """Removes the rejected input from validation errors.

    The app's 422 handler echoes what was sent, and here a mistyped field name would send the
    webhook URL straight back.
    """

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handle = super().get_route_handler()

        async def handle_without_echo(request: Request) -> Response:
            try:
                return await handle(request)
            except RequestValidationError as invalid:
                safe_errors = [
                    {key: error[key] for key in ("type", "loc", "msg")}
                    for error in invalid.errors()
                ]
            raise RequestValidationError(safe_errors)

        return handle_without_echo


router = APIRouter(
    prefix="/me/discord-webhook", tags=["Notifications"], route_class=SecretBodyRoute
)


def _errors(*statuses: int) -> dict[int | str, dict[str, Any]]:
    descriptions = {
        400: "The URL was refused, or Discord refused the webhook",
        401: "Not authenticated",
        404: "No webhook is saved",
        429: "Too many test messages",
        502: "Discord did not accept the test message for a reason that may pass",
        503: "Discord delivery is off, paused or not configured",
    }
    return {
        code: {"model": ErrorDetail, "description": descriptions[code]}
        for code in statuses
    }


def get_discord_pause(request: Request) -> DiscordPause:
    return request.app.state.discord_pause


@router.get("", response_model=DiscordWebhookStatusSchema, responses=_errors(401))
async def get_discord_webhook(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> DiscordWebhookStatusSchema:
    return await discord_webhook_service.get_status(db, user.id)


@router.put(
    "",
    response_model=DiscordWebhookStatusSchema,
    responses=_errors(400, 401, 429, 502, 503),
)
async def save_discord_webhook(
    payload: DiscordWebhookUpdate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_cache),
    pause: DiscordPause = Depends(get_discord_pause),
) -> DiscordWebhookStatusSchema:
    return await discord_webhook_service.save_webhook(
        db, redis, pause, user, payload.url.get_secret_value()
    )


@router.post(
    "/test",
    response_model=DiscordWebhookStatusSchema,
    responses=_errors(400, 401, 404, 429, 502, 503),
)
async def retest_discord_webhook(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_cache),
    pause: DiscordPause = Depends(get_discord_pause),
) -> DiscordWebhookStatusSchema:
    return await discord_webhook_service.retest_saved_webhook(db, redis, pause, user)


@router.delete("", status_code=status.HTTP_204_NO_CONTENT, responses=_errors(401))
async def delete_discord_webhook(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    await discord_webhook_service.delete_webhook(db, user.id)
    await db.commit()
