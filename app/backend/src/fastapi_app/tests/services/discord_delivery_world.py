# ABOUTME: Test harness for Discord delivery: a committed database, a movable clock, and a scripted Discord.
# ABOUTME: The real sender runs over a mock transport, so status handling is exercised and nothing leaves the host.
import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import select, update

from fastapi_app.core import token_cipher
from fastapi_app.core.config import settings
from fastapi_app.models import Contract, ContractItem, DiscordWebhook, Notification, User
from fastapi_app.services.discord_delivery import DiscordDeliveryService
from fastapi_app.services.discord_pause import DiscordPause
from fastapi_app.services.discord_sender import DiscordSender

REGION = 10000002


class DeliveryWorld:
    def __init__(self, sessions):
        self.sessions = sessions
        self.now = datetime.now(timezone.utc)
        self.elapsed = 0.0          # what the tick's stopwatch and the pause read
        self.posts: list[httpx.Request] = []
        self.answer = lambda request: httpx.Response(204)
        self.pause = DiscordPause(lambda: self.elapsed)
        self.service = self.new_service()

    def new_service(self) -> DiscordDeliveryService:
        return DiscordDeliveryService(
            settings, self.pause,
            sender_factory=lambda origin: DiscordSender(
                origin, transport=httpx.MockTransport(self._discord)
            ),
            now_fn=lambda: self.now,
            monotonic_fn=lambda: self.elapsed,
        )

    async def _discord(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "discord.com"
        self.posts.append(request)
        answer = self.answer(request)
        if asyncio.iscoroutine(answer):
            answer = await answer
        if isinstance(answer, Exception):
            raise answer
        return answer

    def answer_with(self, status: int, **headers: str) -> None:
        named = {name.replace("_", "-"): value for name, value in headers.items()}
        self.answer = lambda request: httpx.Response(status, headers=named)

    def fail_with(self, error: Exception) -> None:
        self.answer = lambda request: error

    async def tick(self, after: float = 60) -> None:
        """Let time pass, then run one delivery."""
        self.now += timedelta(seconds=after)
        self.elapsed += after
        await self.service.run_delivery()

    @property
    def embeds(self) -> list[dict]:
        return json.loads(self.posts[-1].content)["embeds"]

    # ---------- arranging ----------

    async def user(self, number: int = 1, webhook: bool = True, **webhook_fields) -> User:
        async with self.sessions.begin() as db:
            user = User(
                character_id=91000000 + number, character_name=f"Pilot {number}",
                owner_hash=f"OWN{number}",
            )
            db.add(user)
            await db.flush()
            if webhook:
                credential = f"{100000000000000000 + number}/FAKE-token-{number}-{'x' * 40}"
                db.add(
                    DiscordWebhook(
                        **{
                            "user_id": user.id,
                            "owner_hash": user.owner_hash,
                            "credential_ciphertext": token_cipher.encrypt_token(credential),
                            "id_hint": "0001",
                            "next_attempt_at": self.now,
                        } | webhook_fields
                    )
                )
        return user

    async def alert(
        self, user: User, contract_id: int = 1, *, type_ids=(621,), requested=(), queued=True,
        created_at: datetime | None = None, **contract_fields,
    ) -> None:
        """A listed contract with one notification per watched hull in it."""
        names = {621: "Caracal", 587: "Rifter"}
        issued = datetime.now(timezone.utc) - timedelta(days=1) + timedelta(seconds=contract_id)
        async with self.sessions.begin() as db:
            db.add(
                Contract(
                    **{
                        "contract_id": contract_id, "price": 1_000_000, "collateral": 0,
                        "status": "unknown", "type": "item_exchange", "issuer_id": 1,
                        "issuer_corporation_id": 1, "for_corporation": False,
                        "start_location_region_id": REGION,
                        "start_location_name": "Jita IV - Moon 4", "date_issued": issued,
                        "date_expired": issued + timedelta(days=14),
                    } | contract_fields
                )
            )
            await db.flush()
            for included, item_types in ((True, type_ids), (False, requested)):
                for type_id in item_types:
                    db.add(
                        ContractItem(
                            contract_id=contract_id, type_id=type_id, quantity=1,
                            type_name=names.get(type_id), is_included=included,
                            is_singleton=False,
                        )
                    )
            for type_id in type_ids:
                db.add(
                    Notification(
                        user_id=user.id, type="watchlist_match", message="m",
                        contract_id=contract_id, watch_type_id=type_id,
                        discord_state="pending" if queued else None,
                        created_at=created_at or self.now,
                    )
                )

    async def set_contract(self, contract_id: int, **fields) -> None:
        async with self.sessions.begin() as db:
            await db.execute(
                update(Contract).where(Contract.contract_id == contract_id).values(**fields)
            )

    async def transfer(self, user: User) -> None:
        """A new owner logs in under a release that knows nothing about Discord webhooks."""
        async with self.sessions.begin() as db:
            await db.execute(
                update(User).where(User.id == user.id).values(owner_hash="NEW-OWNER")
            )

    async def set_webhook(self, user: User, **fields) -> None:
        async with self.sessions.begin() as db:
            await db.execute(
                update(DiscordWebhook).where(DiscordWebhook.user_id == user.id).values(**fields)
            )

    # ---------- observing ----------

    async def webhook(self, user: User) -> DiscordWebhook | None:
        async with self.sessions() as db:
            return await db.scalar(select(DiscordWebhook).where(DiscordWebhook.user_id == user.id))

    async def notifications(self, user: User) -> list[Notification]:
        async with self.sessions() as db:
            rows = select(Notification).where(Notification.user_id == user.id)
            return list(await db.scalars(rows.order_by(Notification.contract_id, Notification.id)))

    async def states(self, user: User) -> list[str | None]:
        return [n.discord_state for n in await self.notifications(user)]
