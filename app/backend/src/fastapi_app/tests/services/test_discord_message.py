# ABOUTME: Tests for Discord message building: exact payloads, escaping, and the character budget.
# ABOUTME: Names come from outside, so injection attempts must stay inert and never break the limits.
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from fastapi_app.services.discord_message import (
    ContractAlert,
    build_alert_message,
    build_test_message,
    escape_discord_text,
)

ORIGIN = "https://hangar.example"
FOOTER = "Sent by Hangar Bay. To stop, delete this webhook in Discord."
EXPIRES = datetime(2027, 1, 1, tzinfo=timezone.utc)
EXPIRES_TEXT = "<t:1798761600:R>"


def _alert(contract_id=5001, **overrides) -> ContractAlert:
    fields = dict(
        contract_id=contract_id,
        contract_type="item_exchange",
        type_ids=(621,),
        type_names=("Caracal",),
        price=Decimal("10500000"),
        buyout=None,
        location="Jita IV - Moon 4 - Caldari Navy Assembly Plant",
        date_issued=datetime(2026, 12, 20, tzinfo=timezone.utc),
        date_expired=EXPIRES,
        requests_items=False,
    )
    return ContractAlert(**(fields | overrides))


def _fields(alert: ContractAlert) -> dict[str, str]:
    [embed] = build_alert_message([alert], 1, ORIGIN)["embeds"]
    return {field["name"]: field["value"] for field in embed["fields"]}


# ---------- exact payloads ----------

def test_an_item_exchange_message():
    assert build_alert_message([_alert()], 1, ORIGIN) == {
        "content": "1 new watchlist match",
        "allowed_mentions": {"parse": []},
        "embeds": [
            {
                "title": "Caracal",
                "url": "https://hangar.example/contracts/5001",
                "fields": [
                    {"name": "Contract price", "value": "10,500,000 ISK", "inline": True},
                    {"name": "Expires", "value": EXPIRES_TEXT, "inline": True},
                    {
                        "name": "Location",
                        "value": "Jita IV - Moon 4 - Caldari Navy Assembly Plant",
                        "inline": False,
                    },
                ],
                "thumbnail": {"url": "https://images.evetech.net/types/621/render?size=64"},
                "footer": {"text": FOOTER},
            }
        ],
    }


def test_the_test_message_is_fixed():
    assert build_test_message() == {
        "allowed_mentions": {"parse": []},
        "embeds": [
            {
                "description": (
                    "Hangar Bay is connected. New watchlist matches will appear here."
                ),
                "footer": {"text": FOOTER},
            }
        ],
    }


def test_an_auction_shows_its_bid_and_its_buyout():
    fields = _fields(_alert(contract_type="auction", buyout=Decimal("12000000")))
    assert fields["Starting bid"] == "10,500,000 ISK"
    assert fields["Buyout"] == "12,000,000 ISK"
    assert "Contract price" not in fields


def test_an_auction_without_a_buyout_does_not_invent_one():
    fields = _fields(_alert(contract_type="auction"))
    assert set(fields) == {"Starting bid", "Expires", "Location"}


@pytest.mark.parametrize(
    "price, text",
    [
        (None, "Unknown"),
        (Decimal("0"), "0 ISK"),
        (Decimal("0.01"), "0.01 ISK"),
        (Decimal("1234.50"), "1,234.50 ISK"),
    ],
)
def test_a_price_is_never_rounded_into_a_false_claim(price, text):
    assert _fields(_alert(price=price))["Contract price"] == text


@pytest.mark.parametrize(
    "alert, expected",
    [
        (dict(price=Decimal("1")), {"Contract price": "1 ISK plus requested items"}),
        (dict(price=None), {"Contract price": "Unknown plus requested items"}),
        (
            dict(contract_type="auction", price=Decimal("1"), buyout=Decimal("2")),
            {
                "Starting bid": "1 ISK plus requested items",
                "Buyout": "2 ISK plus requested items",
            },
        ),
    ],
)
def test_no_amount_stands_alone_when_the_contract_requests_items(alert, expected):
    fields = _fields(_alert(requests_items=True, **alert))
    assert {name: fields[name] for name in expected} == expected
    assert not any(value.endswith("ISK") for value in fields.values())


@pytest.mark.parametrize("location", [None, "", "\u200b"])
def test_a_missing_location_says_so(location):
    assert _fields(_alert(location=location))["Location"] == "Unknown location"


# ---------- several contracts ----------

def test_one_contract_with_two_watched_hulls_names_both():
    alert = _alert(type_ids=(621, 587), type_names=("Caracal", "Rifter"))
    [embed] = build_alert_message([alert], 1, ORIGIN)["embeds"]
    assert embed["title"] == "Caracal, Rifter"
    assert "/types/621/" in embed["thumbnail"]["url"]


def test_every_embed_has_its_own_url_because_discord_hides_repeats():
    message = build_alert_message([_alert(i) for i in range(1, 11)], 10, ORIGIN)
    assert len({embed["url"] for embed in message["embeds"]}) == 10
    assert message["content"] == "10 new watchlist matches"


def test_the_overflow_line_appears_only_when_something_is_left_out():
    message = build_alert_message([_alert(i) for i in range(1, 11)], 27, ORIGIN)
    assert message["content"] == (
        "27 new watchlist matches\n"
        "Showing the 10 newest. All 27: <https://hangar.example/notifications>"
    )


# ---------- limits ----------

def test_ten_worst_case_embeds_fit_in_one_message():
    worst = [
        _alert(
            2**62 + i,
            contract_type="auction",
            type_ids=(2**31 - 1,),
            type_names=("*" * 255,) * 5,
            price=Decimal(10) ** 40,
            buyout=Decimal(10) ** 40,
            location="_" * 5000,
            requests_items=True,
        )
        for i in range(10)
    ]
    message = build_alert_message(worst, 99_999, ORIGIN)

    def counted(embed) -> int:
        """The parts Discord adds up towards its 6000-character limit."""
        return (
            len(embed["title"])
            + sum(len(f["name"]) + len(f["value"]) for f in embed["fields"])
            + len(embed["footer"]["text"])
        )

    for embed in message["embeds"]:
        assert counted(embed) < 600
        assert len(embed["title"]) <= 200
        assert all(len(f["value"]) <= 1024 for f in embed["fields"])
    assert sum(map(counted, message["embeds"])) < 6000
    assert len(message["content"]) <= 2000


# ---------- injection ----------

HOSTILE = [
    "@everyone",
    "<@123>",
    "<#123>",
    "[free isk](http://evil.example)",
    "**bold** _it_ ~~no~~ `code` ||spoiler||",
    "> quote",
    "# heading",
    "back\\slash",
]


@pytest.mark.parametrize("raw", HOSTILE)
def test_every_markdown_and_mention_character_is_escaped(raw):
    escaped = escape_discord_text(raw, 200)
    position = 0
    while position < len(escaped):
        if escaped[position] == "\\":
            position += 2    # an escape pair
            continue
        assert escaped[position] not in "\\*_~`|>[]()<@#", escaped
        position += 1


def test_links_do_not_survive():
    assert "://" not in escape_discord_text("see https://evil.example/x", 200)
    # A zero-width character must not be able to hide the separator from the check.
    assert "://" not in escape_discord_text("https:\u200b//evil.example", 200)


def test_invisible_and_direction_changing_characters_are_removed():
    raw = "Car\u202eac\u2066al\u200b\u200d\ufeff\x00\x1b\u00ad!"
    assert escape_discord_text(raw, 200) == "Caracal!"
    assert escape_discord_text("two\nlines\u2028here\t.", 200) == "two lines here ."


@pytest.mark.parametrize("limit", range(2, 12))
def test_truncation_never_leaves_half_an_escape(limit):
    escaped = escape_discord_text("a*" * 50, limit)
    assert len(escaped) <= limit
    assert escaped.endswith("…")
    trailing = len(escaped[:-1]) - len(escaped[:-1].rstrip("\\"))
    assert trailing % 2 == 0


def test_text_at_the_limit_is_left_alone():
    assert escape_discord_text("a" * 20, 20) == "a" * 20


def test_no_message_can_mention_anyone_and_all_are_plain_json():
    hostile = _alert(type_names=("@everyone <@1>",), location="<@&2> \ud800 @here")
    for message in (
        build_test_message(),
        build_alert_message([hostile], 1, ORIGIN),
        build_alert_message([_alert()], 40, ORIGIN),
    ):
        assert message["allowed_mentions"] == {"parse": []}
        json.dumps(message, ensure_ascii=False).encode("utf-8")
