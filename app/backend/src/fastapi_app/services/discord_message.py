# ABOUTME: Builds the Discord messages: a digest of watchlist matches, and the fixed connection test.
# ABOUTME: Pure functions. Names are escaped, mentions are off, and ten embeds always fit in one message.
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Optional, Sequence

from ..schemas.contracts import ContractType

MAX_EMBEDS = 10  # Discord's limit per message

_TITLE_LIMIT = 200
_LOCATION_LIMIT = 120
_FOOTER = {"text": "Sent by Hangar Bay. To stop, delete this webhook in Discord."}
# allowed_mentions with nothing to parse suppresses every ping, whatever the text contains.
_NO_MENTIONS: dict[str, list] = {"parse": []}
_SPECIAL_CHARACTERS = frozenset("\\*_~`|>[]()<@#")
# Far above any real price. Written out in full, a larger number could break the size limits.
_LONGEST_WRITTEN_AMOUNT = Decimal(10) ** 18


@dataclass(frozen=True)
class ContractAlert:
    """One contract to announce, with every watched hull it contains."""

    contract_id: int
    contract_type: str
    type_ids: tuple[int, ...]
    type_names: tuple[str, ...]
    price: Optional[Decimal]
    buyout: Optional[Decimal]
    location: Optional[str]
    date_issued: datetime
    date_expired: datetime
    requests_items: bool  # the contract also asks for items in return


def build_alert_message(
    shown: Sequence[ContractAlert], total: int, origin: str, has_more: bool = False
) -> dict[str, Any]:
    """`total` counts contracts, including those not in `shown`. `has_more` says that others
    are waiting which were not counted, so the message must not present it as the total.
    """
    count = f"{total}+" if has_more else str(total)
    content = f"{count} new watchlist {'match' if count == '1' else 'matches'}"
    if total > len(shown):
        # The angle brackets stop Discord from adding a preview of the link.
        content += (
            f"\nShowing the {len(shown)} newest. All {count}: <{origin}/notifications>"
        )
    return {
        "content": content,
        "allowed_mentions": _NO_MENTIONS,
        "embeds": [_embed(alert, origin) for alert in shown],
    }


def build_test_message() -> dict[str, Any]:
    text = "Hangar Bay is connected. New watchlist matches will appear here."
    return {
        "allowed_mentions": _NO_MENTIONS,
        "embeds": [{"description": text, "footer": _FOOTER}],
    }


def _embed(alert: ContractAlert, origin: str) -> dict[str, Any]:
    title = escape_discord_text(", ".join(alert.type_names), _TITLE_LIMIT)
    location = escape_discord_text(alert.location or "", _LOCATION_LIMIT)
    return {
        "title": title or "Watched hull",
        # Discord shows only the first embed for any URL, so each contract gets one embed.
        "url": f"{origin}/contracts/{alert.contract_id}",
        "fields": [
            *_price_fields(alert),
            # Rendered by Discord as a live countdown; "3 hours left" would freeze when posted.
            _field("Expires", f"<t:{int(alert.date_expired.timestamp())}:R>"),
            _field("Location", location or "Unknown location", inline=False),
        ],
        "thumbnail": {
            "url": f"https://images.evetech.net/types/{alert.type_ids[0]}/render?size=64"
        },
        "footer": _FOOTER,
    }


def _price_fields(alert: ContractAlert) -> list[dict[str, Any]]:
    # The label names the contract, not the hull: the price covers everything in it.
    if alert.contract_type != ContractType.auction.value:
        return [_field("Contract price", _amount(alert.price, alert.requests_items))]
    fields = [_field("Starting bid", _amount(alert.price, alert.requests_items))]
    if alert.buyout is not None:
        fields.append(_field("Buyout", _amount(alert.buyout, alert.requests_items)))
    return fields


def _amount(value: Optional[Decimal], requests_items: bool) -> str:
    if value is None:
        text = "Unknown"
    elif value >= _LONGEST_WRITTEN_AMOUNT:
        text = f"{value:.3e} ISK"
    else:
        text = f"{value:,.2f}".removesuffix(".00") + " ISK"
    # A contract can ask for a token price and take its real payment in items, so the ISK
    # figure alone would make it look like a bargain.
    return f"{text} plus requested items" if requests_items else text


def _field(name: str, value: str, inline: bool = True) -> dict[str, Any]:
    return {"name": name, "value": value, "inline": inline}


def escape_discord_text(raw: str, limit: int) -> str:
    """Make outside text inert in Discord, in at most `limit` characters after escaping."""
    text = _visible_text(raw).replace("://", ": //")
    pieces = [f"\\{char}" if char in _SPECIAL_CHARACTERS else char for char in text]
    if sum(map(len, pieces)) <= limit:
        return "".join(pieces)
    kept: list[str] = []
    room = limit - 1  # for the ellipsis
    for piece in pieces:
        room -= len(piece)
        if room < 0:
            break
        kept.append(piece)
    return "".join(kept) + "…"


def _visible_text(raw: str) -> str:
    """Drop invisible, direction-changing and unencodable characters; make it one line."""
    one_line = " ".join(raw.split())
    return "".join(
        char
        for char in one_line
        if unicodedata.category(char) not in ("Cc", "Cf", "Cs")
    )
