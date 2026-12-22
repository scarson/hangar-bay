# ABOUTME: Request values that no database column can hold are refused with a 422 on every /me route.
# ABOUTME: Past validation they fail in the driver, or while the error is being rendered, as a 500.
import pytest
from httpx import AsyncClient

pytestmark = pytest.mark.asyncio

BEYOND_INTEGER = 2**31
LONE_SURROGATE = '"abc\\ud800"'  # valid JSON, but not text that UTF-8 can encode

ID_ROUTES = [
    ("PUT", "/me/saved-searches/{id}", {"name": "Frigates"}),
    ("DELETE", "/me/saved-searches/{id}", None),
    ("PUT", "/me/watchlist-items/{id}", {"max_price": 5}),
    ("DELETE", "/me/watchlist-items/{id}", None),
    ("POST", "/me/notifications/{id}/mark-read", None),
]


@pytest.mark.parametrize("method, path, body", ID_ROUTES)
async def test_an_id_wider_than_its_column_is_refused(authed_user, method, path, body):
    _, client = authed_user
    response = await client.request(method, path.format(id=BEYOND_INTEGER), json=body)
    assert response.status_code == 422


@pytest.mark.parametrize("method, path, body", ID_ROUTES)
async def test_the_widest_id_is_looked_up(authed_user, method, path, body):
    _, client = authed_user
    response = await client.request(method, path.format(id=BEYOND_INTEGER - 1), json=body)
    assert response.status_code == 404


async def test_watching_a_type_id_wider_than_its_column_is_refused(authed_user):
    """No ESI response is stubbed: the id must be refused before anything asks ESI about it."""
    _, client = authed_user
    response = await client.post("/me/watchlist-items/", json={"type_id": BEYOND_INTEGER})
    assert response.status_code == 422


async def test_watchlist_text_with_a_nul_is_refused(authed_user):
    _, client = authed_user
    for body in ({"type_id": 587, "notes": "a\x00b"}, {"type_name": "Rif\x00ter"}):
        response = await client.post("/me/watchlist-items/", json=body)
        assert response.status_code == 422, body
    # Validation comes before the lookup, so the item need not exist.
    response = await client.put("/me/watchlist-items/1", json={"notes": "a\x00b"})
    assert response.status_code == 422


async def test_a_notification_page_beyond_any_offset_is_refused(authed_user):
    _, client = authed_user
    response = await client.get("/me/notifications/", params={"page": 2**63})
    assert response.status_code == 422


@pytest.mark.parametrize(
    "method, path, body",
    [
        ("POST", "/me/saved-searches/", '{"name": %s, "search_parameters": {}}'),
        ("PUT", "/me/saved-searches/1", '{"name": %s}'),
        ("PUT", "/me/watchlist-items/1", '{"notes": %s}'),
        ("POST", "/me/watchlist-items/", '{"type_id": 587, "notes": %s}'),
        ("POST", "/me/watchlist-items/", '{"type_name": %s}'),
        ("POST", "/me/saved-searches/", '{"name": "Frigates", "search_parameters": {"search": %s}}'),
        # As a key, it is echoed inside the rejected input and in the error's location.
        ("POST", "/me/saved-searches/", '{"name": "Frigates", "search_parameters": {%s: 1}}'),
    ],
)
async def test_text_that_cannot_be_encoded_is_refused(
    authed_user: tuple[object, AsyncClient], method, path, body
):
    _, client = authed_user
    response = await client.request(
        method, path, content=body % LONE_SURROGATE, headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 422
    assert response.json()["detail"]
