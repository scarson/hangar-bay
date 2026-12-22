# ABOUTME: HTTP-level (TEST-1) + app.openapi() schema tests for the F005 saved-searches CRUD surface.
# ABOUTME: Covers CRUD, 401 anon, cross-user 404, 409 duplicate/rename via real constraint, cap 400, 422s, ordering, PROXY-1.
import json

import pytest

from fastapi_app.main import app
from fastapi_app.models.account import SavedSearch
from fastapi_app.tests.conftest import login_as


def _body(name="Frigs", **params):
    return {"name": name, "search_parameters": params}


# ---------- happy-path CRUD ----------
@pytest.mark.asyncio
async def test_create_and_list_roundtrip(authed_user):
    user, client = authed_user
    resp = await client.post("/me/saved-searches/", json=_body(
        name="Cheap frigates", search="frigate", max_price=5_000_000, region_ids=[10000002], ships_only=True
    ))
    assert resp.status_code == 201
    created = resp.json()
    assert created["name"] == "Cheap frigates"
    assert created["search_parameters"]["search"] == "frigate"
    assert created["search_parameters"]["region_ids"] == [10000002]
    assert created["search_parameters"]["size"] == 50          # default materialized
    assert created["search_parameters"]["sort_by"] == "date_issued"
    assert "id" in created and "created_at" in created and "updated_at" in created

    listed = await client.get("/me/saved-searches/")
    assert listed.status_code == 200
    assert [s["id"] for s in listed.json()] == [created["id"]]


@pytest.mark.asyncio
async def test_type_taxonomy_and_blueprint_filters_roundtrip(authed_user):
    """A blob carrying the F008 filters survives storage and comes back on the list read."""
    user, client = authed_user
    resp = await client.post("/me/saved-searches/", json=_body(
        name="Courier BPCs", contract_type=["courier"], category_id=[6], group_id=[25],
        min_runs=1, min_me=10, max_te=20,
    ))
    assert resp.status_code == 201
    created = resp.json()["search_parameters"]
    assert created["contract_type"] == ["courier"]
    assert created["category_id"] == [6] and created["group_id"] == [25]
    assert created["min_runs"] == 1 and created["min_me"] == 10 and created["max_te"] == 20

    listed = (await client.get("/me/saved-searches/")).json()
    assert len(listed) == 1
    stored = listed[0]["search_parameters"]
    assert stored["contract_type"] == ["courier"]
    assert stored["category_id"] == [6] and stored["group_id"] == [25]
    assert stored["min_runs"] == 1 and stored["min_me"] == 10 and stored["max_te"] == 20


@pytest.mark.asyncio
async def test_rename_happy(authed_user):
    user, client = authed_user
    a = (await client.post("/me/saved-searches/", json=_body(name="Old"))).json()
    resp = await client.put(f"/me/saved-searches/{a['id']}", json={"name": "New"})
    assert resp.status_code == 200
    assert resp.json()["name"] == "New"


@pytest.mark.asyncio
async def test_delete_happy_then_404(authed_user):
    user, client = authed_user
    a = (await client.post("/me/saved-searches/", json=_body(name="Temp"))).json()
    assert (await client.delete(f"/me/saved-searches/{a['id']}")).status_code == 204
    assert (await client.delete(f"/me/saved-searches/{a['id']}")).status_code == 404


@pytest.mark.asyncio
async def test_list_ordered_name_asc(authed_user):
    user, client = authed_user
    for n in ["Zeta", "Alpha", "Mike"]:
        await client.post("/me/saved-searches/", json=_body(name=n))
    names = [s["name"] for s in (await client.get("/me/saved-searches/")).json()]
    assert names == ["Alpha", "Mike", "Zeta"]


# ---------- 401 anonymous on every route ----------
@pytest.mark.asyncio
async def test_all_routes_401_anonymous(auth_client):
    assert (await auth_client.get("/me/saved-searches/")).status_code == 401
    assert (await auth_client.post("/me/saved-searches/", json=_body())).status_code == 401
    assert (await auth_client.put("/me/saved-searches/1", json={"name": "x"})).status_code == 401
    assert (await auth_client.delete("/me/saved-searches/1")).status_code == 401


# ---------- cross-user isolation (404, indistinguishable from not-found) ----------
@pytest.mark.asyncio
async def test_cross_user_isolation(authed_user, db_session):
    user_a, client = authed_user
    a = (await client.post("/me/saved-searches/", json=_body(name="A-secret"))).json()
    # Switch to user B (login_as overwrites the cookie on the same client).
    await login_as(client, db_session, character_id=91000002, character_name="Bravo", owner_hash="OWN2")
    b_list = (await client.get("/me/saved-searches/")).json()
    assert all(s["id"] != a["id"] for s in b_list)  # B never sees A's row
    assert (await client.put(f"/me/saved-searches/{a['id']}", json={"name": "hijack"})).status_code == 404
    assert (await client.delete(f"/me/saved-searches/{a['id']}")).status_code == 404


# ---------- 409 duplicate name via the real constraint (no pre-check) ----------
@pytest.mark.asyncio
async def test_duplicate_name_409_and_leaves_one_row(authed_user):
    user, client = authed_user
    assert (await client.post("/me/saved-searches/", json=_body(name="Dup"))).status_code == 201
    assert (await client.post("/me/saved-searches/", json=_body(name="Dup"))).status_code == 409
    # The 409 must NOT have rolled back the first row (savepoint discipline).
    dups = [s for s in (await client.get("/me/saved-searches/")).json() if s["name"] == "Dup"]
    assert len(dups) == 1


@pytest.mark.asyncio
async def test_rename_to_existing_name_409(authed_user):
    user, client = authed_user
    a = (await client.post("/me/saved-searches/", json=_body(name="A"))).json()
    b = (await client.post("/me/saved-searches/", json=_body(name="B"))).json()
    assert (await client.put(f"/me/saved-searches/{b['id']}", json={"name": "A"})).status_code == 409
    # B keeps its own name; A untouched.
    by_id = {s["id"]: s["name"] for s in (await client.get("/me/saved-searches/")).json()}
    assert by_id[b["id"]] == "B" and by_id[a["id"]] == "A"


# ---------- per-user cap (best-effort, sequential — design §3.5) ----------
@pytest.mark.asyncio
async def test_cap_returns_400(authed_user, monkeypatch):
    from fastapi_app.core.config import settings
    monkeypatch.setattr(settings, "MAX_SAVED_SEARCHES_PER_USER", 2)
    user, client = authed_user
    for i in range(2):
        assert (await client.post("/me/saved-searches/", json=_body(name=f"S{i}"))).status_code == 201
    resp = await client.post("/me/saved-searches/", json=_body(name="S2"))
    assert resp.status_code == 400
    assert "limit" in resp.json()["detail"].lower()


# ---------- 422 validation (bad search_parameters + name) ----------
@pytest.mark.asyncio
async def test_validation_422(authed_user):
    user, client = authed_user
    assert (await client.post("/me/saved-searches/", json=_body(search="ab"))).status_code == 422       # short search
    assert (await client.post("/me/saved-searches/", json=_body(min_price=-1))).status_code == 422      # negative price
    assert (await client.post("/me/saved-searches/", json=_body(min_me_typo=5))).status_code == 422     # unknown key (extra=forbid)
    assert (await client.post("/me/saved-searches/", json=_body(min_me=-1))).status_code == 422         # ge 0
    assert (await client.post("/me/saved-searches/", json=_body(contract_type=["bogus"]))).status_code == 422  # closed enum
    assert (await client.post("/me/saved-searches/", json={"search_parameters": {}})).status_code == 422  # missing name
    assert (await client.post("/me/saved-searches/", json=_body(name="   "))).status_code == 422         # blank name


# ---------- search text bounds: creation is narrower than stored reads ----------
ROCKET = "\U0001F680"  # one code point, two UTF-16 units


@pytest.mark.parametrize(
    "accepted",
    ["x" * 100, ROCKET * 3, ROCKET * 100],
    ids=["100-ascii", "3-astral", "100-astral"],
)
@pytest.mark.asyncio
async def test_create_accepts_text_up_to_100_code_points(authed_user, accepted):
    user, client = authed_user
    resp = await client.post("/me/saved-searches/", json=_body(name="At the bound", search=accepted))
    assert resp.status_code == 201
    assert resp.json()["search_parameters"]["search"] == accepted


@pytest.mark.parametrize(
    "rejected",
    ["x" * 101, ROCKET * 2, ROCKET * 101, " " + "x" * 99 + " "],
    ids=["101-ascii", "2-astral", "101-astral", "101-with-padding"],
)
@pytest.mark.asyncio
async def test_create_rejects_unqueryable_text_without_saving(authed_user, rejected):
    """A search the contract list would 422 must not become a saved row."""
    user, client = authed_user
    resp = await client.post("/me/saved-searches/", json=_body(name="Unqueryable", search=rejected))
    assert resp.status_code == 422
    assert [e["loc"] for e in resp.json()["detail"]] == [["body", "search_parameters", "search"]]
    assert (await client.get("/me/saved-searches/")).json() == []


@pytest.mark.asyncio
async def test_already_stored_overlong_text_stays_readable_renamable_and_deletable(authed_user, db_session):
    """Seeded through the ORM because creation now refuses the text; such rows can
    predate that bound, and one must not take the whole list down with it."""
    user, client = authed_user
    overlong = "x" * 101
    row = SavedSearch(user_id=user.id, name="Long", search_parameters={"search": overlong, "ships_only": False})
    db_session.add(row)
    await db_session.flush()
    row_id = row.id
    sibling = (await client.post("/me/saved-searches/", json=_body(name="Ordinary", search="rifter"))).json()

    listed = {s["name"]: s for s in (await client.get("/me/saved-searches/")).json()}
    assert set(listed) == {"Long", "Ordinary"}
    assert listed["Long"]["search_parameters"]["search"] == overlong
    assert listed["Ordinary"]["search_parameters"]["search"] == "rifter"

    renamed = await client.put(f"/me/saved-searches/{row_id}", json={"name": "Still long"})
    assert renamed.status_code == 200
    assert renamed.json()["name"] == "Still long"
    assert renamed.json()["search_parameters"] == listed["Long"]["search_parameters"]

    assert (await client.delete(f"/me/saved-searches/{row_id}")).status_code == 204
    assert [s["id"] for s in (await client.get("/me/saved-searches/")).json()] == [sibling["id"]]


# ---------- criteria the contract list cannot query: creation is narrower than stored reads ----------
INT32_MAX = 2**31 - 1
UNQUERYABLE = {
    "search": "rifter\x00",
    "region_ids": [10000002, INT32_MAX + 1],
    "category_id": [INT32_MAX + 1],
    "group_id": [INT32_MAX + 1],
    "min_runs": INT32_MAX + 1,
    "max_runs": INT32_MAX + 1,
    "min_me": INT32_MAX + 1,
    "max_me": INT32_MAX + 1,
    "min_te": INT32_MAX + 1,
    "max_te": INT32_MAX + 1,
}


@pytest.mark.parametrize("field, value", UNQUERYABLE.items(), ids=UNQUERYABLE)
@pytest.mark.asyncio
async def test_create_rejects_criteria_the_contract_list_rejects(authed_user, field, value):
    user, client = authed_user
    resp = await client.post("/me/saved-searches/", json=_body(name="Unqueryable", **{field: value}))
    assert resp.status_code == 422
    assert [e["loc"][:3] for e in resp.json()["detail"]] == [["body", "search_parameters", field]]
    assert (await client.get("/me/saved-searches/")).json() == []


@pytest.mark.asyncio
async def test_create_accepts_the_largest_values_the_columns_hold(authed_user):
    user, client = authed_user
    largest = {
        field: [INT32_MAX] if isinstance(value, list) else INT32_MAX
        for field, value in UNQUERYABLE.items() if field != "search"
    }
    resp = await client.post("/me/saved-searches/", json=_body(name="At the bound", **largest))
    assert resp.status_code == 201
    assert largest.items() <= resp.json()["search_parameters"].items()


@pytest.mark.asyncio
async def test_already_stored_unqueryable_criteria_stay_readable_renamable_and_deletable(authed_user, db_session):
    """Seeded through the ORM because creation refuses these values."""
    user, client = authed_user
    row = SavedSearch(user_id=user.id, name="Unqueryable", search_parameters=UNQUERYABLE)
    db_session.add(row)
    await db_session.flush()
    row_id = row.id

    (listed,) = (await client.get("/me/saved-searches/")).json()
    assert UNQUERYABLE.items() <= listed["search_parameters"].items()

    renamed = await client.put(f"/me/saved-searches/{row_id}", json={"name": "Renamed"})
    assert renamed.status_code == 200
    assert renamed.json()["search_parameters"] == listed["search_parameters"]

    assert (await client.delete(f"/me/saved-searches/{row_id}")).status_code == 204
    assert (await client.get("/me/saved-searches/")).json() == []


@pytest.mark.asyncio
async def test_name_rejects_text_postgresql_cannot_store(authed_user):
    user, client = authed_user
    assert (await client.post("/me/saved-searches/", json=_body(name="Fri\x00gs"))).status_code == 422
    saved = (await client.post("/me/saved-searches/", json=_body(name="Frigs"))).json()
    assert (await client.put(f"/me/saved-searches/{saved['id']}", json={"name": "Fri\x00gs"})).status_code == 422
    assert [s["name"] for s in (await client.get("/me/saved-searches/")).json()] == ["Frigs"]


# ---------- non-finite / storage-overflow prices (finding 4; TEST-1 HTTP-level) ----------
# httpx's json= encoder refuses inf/nan client-side (allow_nan=False), so send raw JSON bytes: the
# server-side parser accepts Infinity/NaN tokens, exercising the schema's allow_inf_nan guard.
@pytest.mark.parametrize("field", ["min_price", "max_price"])
@pytest.mark.parametrize("bad", [1e309, float("nan"), 1e20])  # inf, nan, over NUMERIC(20,2) / 1e15 cap
@pytest.mark.asyncio
async def test_price_rejects_non_finite_and_overflow_422(authed_user, field, bad):
    user, client = authed_user
    resp = await client.post(
        "/me/saved-searches/",
        content=json.dumps(_body(name="P", **{field: bad})),
        headers={"content-type": "application/json"},
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_price_accepts_1e15_boundary(authed_user):
    user, client = authed_user
    resp = await client.post("/me/saved-searches/", json=_body(name="Boundary", min_price=1e15, max_price=1e15))
    assert resp.status_code == 201
    params = resp.json()["search_parameters"]
    assert params["min_price"] == 1e15 and params["max_price"] == 1e15


# ---------- app.openapi() schema assertions ----------
def test_saved_searches_schema_bare_and_declares_errors():
    schema = app.openapi()
    assert "/me/saved-searches/" in schema["paths"]
    assert "/me/saved-searches/{search_id}" in schema["paths"]
    assert not any(p.startswith("/api/v1") for p in schema["paths"])  # PROXY-1 sentinel
    post_responses = schema["paths"]["/me/saved-searches/"]["post"]["responses"]
    for code in ("400", "401", "409"):
        assert code in post_responses
        assert post_responses[code]["content"]["application/json"]["schema"]["$ref"].endswith("ErrorDetail")
    put_responses = schema["paths"]["/me/saved-searches/{search_id}"]["put"]["responses"]
    assert "404" in put_responses and "409" in put_responses
    comps = schema["components"]["schemas"]
    assert comps["SavedSearchParameters"]["additionalProperties"] is False  # extra="forbid"


def _string_member(schema, component):
    """The string arm of a component's Optional[str] `search`, which serializes as anyOf."""
    members = schema["components"]["schemas"][component]["properties"]["search"]["anyOf"]
    return next(member for member in members if member["type"] == "string")


def test_schema_bounds_text_on_creation_only():
    schema = app.openapi()
    comps = schema["components"]["schemas"]
    collection = schema["paths"]["/me/saved-searches/"]
    item = schema["paths"]["/me/saved-searches/{search_id}"]

    def json_schema(container):
        return container["content"]["application/json"]["schema"]

    assert json_schema(collection["post"]["requestBody"])["$ref"].endswith("/SavedSearchCreate")
    assert json_schema(collection["post"]["responses"]["201"])["$ref"].endswith("/SavedSearchSchema")
    assert json_schema(collection["get"]["responses"]["200"])["items"]["$ref"].endswith("/SavedSearchSchema")
    assert json_schema(item["put"]["responses"]["200"])["$ref"].endswith("/SavedSearchSchema")

    created = comps["SavedSearchCreate"]["properties"]["search_parameters"]["$ref"].rsplit("/", 1)[1]
    stored = comps["SavedSearchSchema"]["properties"]["search_parameters"]["$ref"].rsplit("/", 1)[1]
    assert (created, stored) == ("SavedSearchCreateParameters", "SavedSearchParameters")

    assert _string_member(schema, created) == {"type": "string", "minLength": 3, "maxLength": 100}
    assert _string_member(schema, stored) == {"type": "string", "minLength": 3}
    assert comps[created]["additionalProperties"] is False
    assert comps[stored]["additionalProperties"] is False
