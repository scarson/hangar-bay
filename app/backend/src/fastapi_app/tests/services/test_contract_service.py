# --- Service-Level Test Setup ---
#
# The tests in this file focus on the business logic within the service layer.
# They follow patterns from `design/fastapi/guides/09-testing-strategies.md`.
#
# Key Fixture:
#
# - `db_session: AsyncSession`: Provided by `conftest.py`, this fixture gives
#   each test function a clean, isolated, PostgreSQL test-database session (the dedicated `hangar_bay_test` DB via `DATABASE_URL_TESTS`).
#   It handles the creation and teardown of the database schema, ensuring
#   tests do not interfere with each other and can run in parallel safely.
#
# Testing Approach:
# These tests call the service functions (e.g., `get_contracts`) directly,
# passing the `db_session` fixture to them. This allows for focused testing
# of data manipulation and business logic without the overhead of the HTTP
# request/response cycle.
#
# Data Persistence in Tests:
# To save data to the database within a test, use `await db_session.flush()`.
# Do NOT use `await db_session.commit()`, as the fixture manages the
# transaction lifecycle.

import pytest
import pytest_asyncio
from sqlalchemy.exc import StatementError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import event, select, text
from sqlalchemy.orm import selectinload

from datetime import datetime, timedelta, timezone
from fastapi_app.models.contracts import Contract, ContractItem
from fastapi_app.schemas.contracts import (
    ContractFilters,
    ContractType,
    SortableContractFields,
    SortDirection,
)
import fastapi_app.services.contract_service as contract_service
from fastapi_app.services.contract_service import (
    _TITLE_WHITESPACE,
    _offered_items,
    _primary_label,
    _primary_label_sort_key,
    get_contracts,
)

# Mark all tests in this file as asyncio
pytestmark = pytest.mark.asyncio





async def test_search_by_ship_name(db_session: AsyncSession, setup_contracts):
    """Test searching for contracts by a specific ship name."""
    filters = ContractFilters(search="Tristan")

    result = await get_contracts(db=db_session, filters=filters)

    assert result.total == 2
    assert len(result.items) == 2
    # Verify that both contracts containing a Tristan are returned
    contract_ids = {c.contract_id for c in result.items}
    assert 101 in contract_ids
    assert 103 in contract_ids


async def test_search_by_contract_title(db_session: AsyncSession, setup_contracts):
    """Test searching for contracts by a word in the title."""
    filters = ContractFilters(search="Starter")

    result = await get_contracts(db=db_session, filters=filters)

    assert result.total == 1
    assert result.items[0].contract_id == 103


async def test_item_name_search_can_use_the_name_index(db_session: AsyncSession, setup_contracts):
    """A search reads the matching items, not every item ever stored.

    The test tables are too small for PostgreSQL to prefer an index, so sequential
    scans are priced out. A query that cannot use the index still scans.
    """
    await db_session.execute(text("SET LOCAL enable_seqscan = off"))
    connection = await db_session.connection()
    query = contract_service._apply_contract_filters(
        select(Contract.contract_id), ContractFilters(search="Tristan")
    )
    statement = query.compile(
        dialect=connection.dialect, compile_kwargs={"literal_binds": True}
    )

    plan = (await connection.exec_driver_sql(f"EXPLAIN {statement}")).scalars().all()

    assert any("ix_contract_items_type_name_trigrams" in line for line in plan), "\n".join(plan)


async def test_a_search_never_looks_for_its_page_by_walking_the_sort_order(
    db_session: AsyncSession, setup_contracts
):
    """A search with few matches would walk every contract before it filled a page.

    PostgreSQL cannot estimate how many contracts a search matches. It guesses half, and
    then reads contracts in sort order expecting to stop early. Sorting is priced out
    here, so a page query that can be read in that order is.
    """
    connection = await db_session.connection()
    page_queries = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if "LIMIT" in statement and "contracts.price" in statement:
            page_queries.append(str(context.compiled.statement.compile(
                dialect=conn.dialect, compile_kwargs={"literal_binds": True}
            )))

    event.listen(connection.sync_connection, "before_cursor_execute", record)
    try:
        await get_contracts(db=db_session, filters=ContractFilters(
            search="Tristan",
            sort_by=SortableContractFields.price,
            sort_direction=SortDirection.asc,
        ))
    finally:
        event.remove(connection.sync_connection, "before_cursor_execute", record)

    [page_query] = page_queries
    await connection.exec_driver_sql("SET LOCAL enable_sort = off")
    await connection.exec_driver_sql("SET LOCAL enable_seqscan = off")
    plan = (await connection.exec_driver_sql(f"EXPLAIN {page_query}")).scalars().all()
    assert not any("using ix_contracts_price" in line for line in plan), "\n".join(plan)


@pytest.mark.parametrize(
    ("search", "plans", "hash_memory"),
    [("Tristan", "force_custom_plan", "1"), (None, "auto", "2")],
)
async def test_a_search_is_planned_for_its_own_text_and_within_a_memory_limit(
    db_session: AsyncSession, setup_contracts, search, plans, hash_memory
):
    """A plan reused for any text holds every matching item in memory, however many match."""
    await get_contracts(db=db_session, filters=ContractFilters(search=search))

    assert await db_session.scalar(text("SHOW plan_cache_mode")) == plans
    assert await db_session.scalar(text("SHOW hash_mem_multiplier")) == hash_memory


async def test_a_type_filter_and_a_search_may_be_met_by_different_items(
    db_session: AsyncSession, setup_contracts
):
    """Each filter asks about the contract, so one item need not satisfy both."""
    db_session.add(ContractItem(
        record_id=990001, contract_id=101, type_id=990001, quantity=1,
        is_included=True, is_singleton=False, type_name="Warp Core Stabilizer",
    ))
    await db_session.flush()

    result = await get_contracts(
        db=db_session, filters=ContractFilters(search="Tristan", type_ids=[990001])
    )

    assert [c.contract_id for c in result.items] == [101]
    assert result.total == 1


async def test_filter_by_min_price(db_session: AsyncSession, setup_contracts):
    """Test filtering contracts by a minimum price."""
    filters = ContractFilters(min_price=10_000_000)

    result = await get_contracts(db=db_session, filters=filters)

    assert result.total == 1
    assert result.items[0].contract_id == 104


async def test_filter_by_max_price(db_session: AsyncSession, setup_contracts):
    """Test filtering contracts by a maximum price."""
    filters = ContractFilters(max_price=1_500_000)

    result = await get_contracts(db=db_session, filters=filters)

    assert result.total == 1
    assert result.items[0].contract_id == 101


async def test_filter_by_price_and_collateral(db_session: AsyncSession, setup_contracts):
    """Test filtering with a combination of price and collateral."""
    filters = ContractFilters(min_price=4_000_000, max_collateral=1_000_000)

    result = await get_contracts(db=db_session, filters=filters)

    assert result.total == 1
    assert result.items[0].contract_id == 102


async def test_filter_by_type_id(db_session: AsyncSession, setup_contracts):
    """Test filtering by a specific ship type ID."""
    # Venture's type_id is 17480
    filters = ContractFilters(type_ids=[17480])

    result = await get_contracts(db=db_session, filters=filters)

    assert result.total == 1
    assert result.items[0].contract_id == 103


async def test_filter_by_region_id(db_session: AsyncSession, setup_contracts):
    """Test filtering by a specific region ID."""
    # Region ID for the "Mining Starter Pack"
    filters = ContractFilters(region_ids=[10000020])

    result = await get_contracts(db=db_session, filters=filters)

    assert result.total == 1
    assert result.items[0].contract_id == 103


async def test_filter_by_is_bpc(db_session: AsyncSession, setup_contracts):
    """Test filtering for contracts that are blueprint copies."""
    filters = ContractFilters(is_bpc=True)

    result = await get_contracts(db=db_session, filters=filters)

    assert result.total == 1
    assert result.items[0].contract_id == 102
    assert result.items[0].is_blueprint_copy_contract is True


async def test_sorting_by_price_asc(db_session: AsyncSession, setup_contracts):
    """Test sorting contracts by price in ascending order."""
    filters = ContractFilters(sort_by=SortableContractFields.price, sort_direction=SortDirection.asc)

    result = await get_contracts(db=db_session, filters=filters)

    assert result.total == 4
    prices = [c.price for c in result.items]
    assert prices == [1_000_000, 2_500_000, 5_000_000, 200_000_000]


async def test_pagination(db_session: AsyncSession, setup_contracts):
    """Test the pagination functionality."""
    # Get the second page, with 2 items per page
    filters = ContractFilters(page=2, size=2, sort_by=SortableContractFields.price, sort_direction=SortDirection.asc)

    result = await get_contracts(db=db_session, filters=filters)

    assert result.total == 4
    assert result.page == 2
    assert result.size == 2
    assert len(result.items) == 2
    # The second page should have the 3rd and 4th items from the sorted list
    contract_ids = {c.contract_id for c in result.items}
    assert 102 in contract_ids  # price 5,000,000
    assert 104 in contract_ids  # price 200,000,000


async def test_complex_query(db_session: AsyncSession, setup_contracts):
    """Test a complex query with multiple filters, sorting, and pagination."""
    # Search for "Tristan", in region 10000002, max price 2_000_000, sorted by price asc
    filters = ContractFilters(
        search="Tristan",
        region_ids=[10000002],
        max_price=2_000_000,
        sort_by=SortableContractFields.price,
        sort_direction=SortDirection.asc
    )

    result = await get_contracts(db=db_session, filters=filters)

    # Only contract 101 should match all these criteria
    assert result.total == 1
    assert len(result.items) == 1
    assert result.items[0].contract_id == 101


async def test_zero_results_returns_empty_page(
    db_session: AsyncSession, setup_contracts, monkeypatch
):
    """No matching contracts short-circuits to an empty page that still echoes page/size.

    The short-circuit is pinned by the key event it emits, not by the response alone.
    Deleting the early return would still yield an empty response through the normal
    pagination path, so the response assertions cannot tell the two branches apart. The
    early return's search_terms payload carries exactly four keys; the normal path's
    carries eleven, which is the difference this test locks.
    """
    events = []
    real_log_key_event = contract_service.log_key_event

    def recording_log_key_event(*args, **kwargs):
        events.append(kwargs)
        return real_log_key_event(*args, **kwargs)

    monkeypatch.setattr(contract_service, "log_key_event", recording_log_key_event)

    filters = ContractFilters(search="no-such-ship-name-anywhere", page=1, size=10)

    result = await get_contracts(db_session, filters)

    assert result.total == 0
    assert result.items == []
    assert result.page == 1
    assert result.size == 10

    assert len(events) == 1
    assert events[0]["event"] == "contract_search_executed"
    assert events[0]["success"] is True
    assert events[0]["results_count"] == 0
    assert set(events[0]["search_terms"]) == {"search_len", "type_ids", "page", "size"}
    assert events[0]["search_terms"]["search_len"] == len("no-such-ship-name-anywhere")
    assert events[0]["search_terms"]["page"] == 1
    assert events[0]["search_terms"]["size"] == 10


async def test_unmapped_sort_falls_back_to_date_issued(db_session: AsyncSession):
    """An unmapped sort key falls back to date_issued with the default desc direction.

    sort_by is NON-optional in the schema (default SortableContractFields.date_issued,
    sort_direction default desc), so SORT_MAP.get(filters.sort_by) can only return None
    if validation is bypassed — the fallback branch is defensive. It is characterized via
    model_construct, which skips validation while still populating declared defaults, so
    only the overrides need passing.

    TEST-3: setup_contracts is deliberately NOT used here — its date_issued values are
    independent datetime.now() calls (nondeterministic, possibly equal). These three
    contracts carry fixed, strictly distinct date_issued values in a region id no other
    fixture uses.

    date_expired is relative to now while date_issued stays fixed: the ordering under
    test needs stable, distinct issue dates, but the liveness filter needs the rows to
    outlive the clock. A fixed expiry silently empties this result set once real time
    passes it.
    """
    region_id = 99999901
    base_date = datetime(2026, 7, 1, tzinfo=timezone.utc)
    expiry_date = datetime.now(timezone.utc) + timedelta(days=30)
    db_session.add_all([
        Contract(
            contract_id=940000 + offset,
            title=f"Sort Fallback {offset}",
            price=1_000_000,
            collateral=0,
            status="outstanding",
            type="item_exchange",
            issuer_id=940,
            issuer_corporation_id=940,
            start_location_id=60003760,
            start_location_system_id=30000142,
            start_location_region_id=region_id,
            for_corporation=False,
            date_issued=base_date + timedelta(days=offset - 1),
            date_expired=expiry_date,
        )
        for offset in (1, 2, 3)
    ])
    await db_session.flush()

    filters = ContractFilters.model_construct(sort_by=None, region_ids=[region_id])

    result = await get_contracts(db_session, filters)

    # Fallback = Contract.date_issued, default direction desc, contract_id tiebreak:
    assert [item.contract_id for item in result.items] == [940003, 940002, 940001]


async def test_db_error_logs_failure_and_reraises(
    db_session: AsyncSession, setup_contracts, monkeypatch
):
    """A query failure logs a failure key event and the original exception propagates."""
    events = []
    real_log_key_event = contract_service.log_key_event

    def recording_log_key_event(*args, **kwargs):
        events.append(kwargs)
        return real_log_key_event(*args, **kwargs)

    monkeypatch.setattr(contract_service, "log_key_event", recording_log_key_event)

    boom_error = RuntimeError("simulated db failure")

    async def boom(*args, **kwargs):
        raise boom_error

    monkeypatch.setattr(db_session, "execute", boom)

    filters = ContractFilters(page=1, size=10)
    with pytest.raises(RuntimeError, match="simulated db failure") as excinfo:
        await get_contracts(db_session, filters)

    # The except block re-raises bare, so the ORIGINAL exception object propagates —
    # not an equivalent instance wrapped around the same message.
    assert excinfo.value is boom_error

    failure_events = [e for e in events if e.get("success") is False]
    assert len(failure_events) == 1
    assert failure_events[0]["event"] == "contract_search_executed"
    assert failure_events[0]["error_message"] == "simulated db failure"
    assert set(failure_events[0]["search_terms"]) == {
        "search_len",
        "type_ids",
        "min_price",
        "max_price",
        "page",
        "size",
    }


def _record_search_logs(monkeypatch) -> list:
    """Record every payload the service logs, and return the growing list.

    Recording `contract_service.logger` (rather than `log_key_event`) is what catches
    all four `search_terms` sites: `log_key_event` renders through `logger.info` /
    `logger.error`, so one seam sees the plain start log and the three key events alike.
    """
    captured = []
    real_logger = contract_service.logger

    class RecordingLogger:
        def info(self, *args, **kwargs):
            captured.append(kwargs)
            return real_logger.info(*args, **kwargs)

        def error(self, *args, **kwargs):
            captured.append(kwargs)
            return real_logger.error(*args, **kwargs)

        def __getattr__(self, name):
            return getattr(real_logger, name)

    monkeypatch.setattr(contract_service, "logger", RecordingLogger())
    return captured


async def test_no_search_log_site_echoes_the_raw_query_text(
    db_session: AsyncSession, setup_contracts, monkeypatch
):
    """Every search log reports the query's LENGTH, never the query text itself.

    A search string is user-typed free text and can carry anything the user pasted, so
    it is treated as PII and never lands in a log line; the length is the dimension the
    latency/quality analysis actually needs.

    Four sites emit a `search_terms` payload — the start log, the zero-result
    short-circuit, the success log, and the failure log — and no single call reaches
    more than two of them, so all three reachable paths are driven here.
    """
    captured = _record_search_logs(monkeypatch)

    def assert_length_only(secret: str) -> None:
        payloads = [c["search_terms"] for c in captured if "search_terms" in c]
        assert payloads, "no search_terms payload was captured"
        for payload in payloads:
            assert "search" not in payload
            assert payload["search_len"] == len(secret)
        # The whole record, not just its `search_terms`: the failure site logs an
        # `error_message` in the SAME call, and a scrub that covers one key while a
        # sibling key re-publishes the text is not a scrub.
        for record in captured:
            assert secret not in repr(record)

    # Start log + zero-result short-circuit.
    no_match = "Tristan sale"
    await get_contracts(db_session, ContractFilters(search=no_match, page=1, size=10))
    assert len(captured) == 2
    assert_length_only(no_match)

    # Start log + success log.
    captured.clear()
    a_match = "Tristan"
    result = await get_contracts(db_session, ContractFilters(search=a_match, page=1, size=10))
    assert result.total > 0
    assert len(captured) == 2
    assert_length_only(a_match)

    # Start log + failure log. Driven last: it disables the session's execute.
    captured.clear()

    async def boom(*args, **kwargs):
        raise RuntimeError("simulated db failure")

    monkeypatch.setattr(db_session, "execute", boom)
    with pytest.raises(RuntimeError, match="simulated db failure"):
        await get_contracts(db_session, ContractFilters(search=no_match, page=1, size=10))
    assert len(captured) == 2
    assert_length_only(no_match)


async def test_a_failing_statement_does_not_log_its_bound_search_text(
    db_session: AsyncSession, setup_contracts, monkeypatch
):
    """The failure log renders its exception without the statement's bind values.

    `search_terms` is scrubbed at all four sites, but the failure site logs the
    exception in the SAME record — and the exception a contract search realistically
    fails with is a `StatementError` (statement timeout, dropped connection,
    deadlock). Its `str()` appends `[parameters: ...]`, and the statement that failed
    is the one carrying the `ILIKE` bind holding the raw search text, so an
    unscrubbed rendering re-publishes into `error_message` exactly the text
    `search_terms` withheld one key earlier.
    """
    captured = _record_search_logs(monkeypatch)

    secret = "Tristan sale"
    statement_error = StatementError(
        "canceling statement due to statement timeout",
        "SELECT contracts.contract_id FROM contracts WHERE contracts.title ILIKE %(title_1)s",
        {"title_1": f"%{secret}%"},
        Exception("canceling statement due to statement timeout"),
    )
    # Guard against a vacuous run: the leak only exists because the default rendering
    # carries the binds. If that ever stopped being true the test would pass without
    # the service doing anything.
    assert secret in str(statement_error)

    async def boom(*args, **kwargs):
        raise statement_error

    monkeypatch.setattr(db_session, "execute", boom)
    with pytest.raises(StatementError):
        await get_contracts(db_session, ContractFilters(search=secret, page=1, size=10))

    assert captured, "no log record was captured"
    for record in captured:
        assert secret not in repr(record)

    # Scrubbed, not discarded: the driver's diagnosis is the reason the field exists.
    failures = [r for r in captured if r.get("success") is False]
    assert len(failures) == 1
    assert "statement timeout" in failures[0]["error_message"]


def _timeout_error_carrying(secret: str) -> StatementError:
    """A StatementError of the class the log site actually meets, holding `secret` as a bind.

    TEST-21: a hand-rolled RuntimeError renders parameter-free, so it cannot show whether
    the scrub did anything. The real failure class appends `[parameters: {...}]`, and on
    the search path those binds hold the user's raw query text.
    """
    return StatementError(
        "canceling statement due to statement timeout",
        "SELECT contracts.contract_id FROM contracts WHERE contracts.title ILIKE %(title_1)s",
        {"title_1": f"%{secret}%"},
        Exception("canceling statement due to statement timeout"),
    )


@pytest.mark.parametrize("initially_hidden", [False, True])
async def test_scrubbing_an_error_for_the_log_leaves_the_exception_as_it_found_it(
    initially_hidden: bool,
):
    """The scrub borrows `hide_parameters`; it must give back what it took.

    The exception is not consumed at the log site — `get_contracts` re-raises it, so the
    object outlives the render and travels on to whatever handles it. The restore must
    therefore return the SAVED value, not a constant, and both starting states are real:
    the application engine sets `hide_parameters=True` (`db.py`), so errors raised through
    it arrive already hidden, while an exception from a session built anywhere else
    arrives at the default False.

    Parametrized over both because a restore hardcoded to `False` — the obvious
    simplification of a save/restore pair — is invisible to the False case and is exactly
    backwards for the True one: it would UNHIDE the binds of every engine-raised error on
    every later rendering, which is the leak this function exists to prevent.

    Observed through the RENDERING as well as the flag (TEST-25): the flag pins the
    bookkeeping, re-rendering pins the behavior the bookkeeping controls.
    """
    secret = "Tristan sale"
    error = _timeout_error_carrying(secret)
    error.hide_parameters = initially_hidden

    # Vacuity guard: the whole property is only observable while an UNHIDDEN rendering
    # carries the binds. Checked on a fresh instance so the guard holds for both
    # parameter cases without depending on the one under test (TEST-12).
    assert secret in str(_timeout_error_carrying(secret))

    scrubbed = contract_service._error_without_bound_parameters(error)

    assert secret not in scrubbed, "the render did not scrub"
    assert "statement timeout" in scrubbed, "the render scrubbed the diagnosis too"
    assert error.hide_parameters is initially_hidden, "the flag was not restored as found"
    # The behavior the flag controls, re-derived rather than assumed.
    assert (secret in str(error)) is (not initially_hidden)


async def test_full_dimension_logs_carry_the_type_and_taxonomy_filters(
    db_session: AsyncSession, setup_contracts, monkeypatch
):
    """The start log and the success log report contract type and taxonomy as dimensions.

    Two of the four sites carry the whole filter shape; the type and taxonomy families
    are part of it, so a slow or empty search can be attributed to the segment and the
    category/group it was scoped to. Only the ids and the closed type enum travel — the
    taxonomy names, like the search text, do not.
    """
    tristan = (
        await db_session.execute(
            select(ContractItem).where(ContractItem.record_id == 1011)
        )
    ).scalar_one()
    tristan.category_id = 6
    tristan.group_id = 25
    await db_session.flush()

    captured = _record_search_logs(monkeypatch)

    filters = ContractFilters(
        contract_type=[ContractType.item_exchange],
        category_id=[6],
        group_id=[25, 26],
        page=1,
        size=10,
    )
    result = await get_contracts(db_session, filters)
    assert result.total > 0

    start_payload, success_payload = (c["search_terms"] for c in captured)
    for payload in (start_payload, success_payload):
        assert set(payload) == {
            "search_len",
            "type_ids",
            "contract_type",
            "category_id",
            "group_id",
            "min_price",
            "max_price",
            "page",
            "size",
            "sort_by",
            "sort_direction",
        }
        assert payload["contract_type"] == ["item_exchange"]
        assert payload["category_id"] == [6]
        assert payload["group_id"] == [25, 26]


async def test_joined_pagination_tiebreaks_equal_sort_keys_by_contract_id(
    db_session: AsyncSession, setup_contracts
):
    """Equal sort keys under the item join split deterministically on contract_id ASC.

    SQLA-1 net: 930001 carries TWO matching items, so the joined row count (3) exceeds the
    contract count (2). Every item shares one type_name, so the headline sort key ties and
    930001's second row lands at offset 1 — paginating the joined rows directly repeats
    930001 on page 2 and drops 930002 entirely. This is the assertion that bites: merging
    the joined fetch path into the simple one turns page 2 into [930001]. The pages are
    also asserted to partition the result set exactly, with no contract skipped or repeated
    across the boundary (TEST-4).

    Scope limit — what this test does NOT lock: the `Contract.contract_id.asc()` tiebreaker
    on the joined path's id_query. At this fixture size Postgres feeds the final sort from a
    GroupAggregate that is already sorted by contract_id, so tied keys emerge ascending
    whether or not the tiebreaker is present and its removal is unobservable here. The
    tiebreaker matters at scale, where a HashAggregate emits groups in arbitrary order; it
    is covered behaviorally by test_a_new_sort_survives_the_grouped_joined_pagination_path
    in tests/api/test_contract_filters.py, whose tied rows come out of order without it.
    """
    ship_name = "Tiebreakship"

    def tiebreak_item(record_id: int, type_id: int) -> ContractItem:
        return ContractItem(
            record_id=record_id,
            type_id=type_id,
            type_name=ship_name,
            quantity=1,
            is_included=True,
            is_singleton=False,
            is_blueprint_copy=False,
        )

    def tiebreak_contract(contract_id: int, items: list[ContractItem]) -> Contract:
        return Contract(
            contract_id=contract_id,
            title="Tiebreak Listing",
            price=500.0,
            collateral=0,
            status="outstanding",
            type="item_exchange",
            issuer_id=930,
            issuer_corporation_id=930,
            start_location_id=60003760,
            start_location_system_id=30000142,
            start_location_region_id=10000002,
            for_corporation=False,
            date_issued=datetime.now(timezone.utc),
            date_expired=datetime.now(timezone.utc) + timedelta(days=7),
            items=items,
        )

    db_session.add_all([
        tiebreak_contract(930002, [tiebreak_item(9300021, 587)]),
        tiebreak_contract(930001, [
            tiebreak_item(9300011, 587),
            tiebreak_item(9300012, 588),
        ]),
    ])
    await db_session.flush()

    filters_p1 = ContractFilters(search=ship_name, sort_by=SortableContractFields.ship_name,
                                 sort_direction=SortDirection.asc, page=1, size=1)
    filters_p2 = filters_p1.model_copy(update={"page": 2})

    page1 = await get_contracts(db_session, filters_p1)
    page2 = await get_contracts(db_session, filters_p2)

    assert page1.total == 2 and page2.total == 2
    assert [c.contract_id for c in page1.items] == [930001]
    assert [c.contract_id for c in page2.items] == [930002]

    page1_ids = {c.contract_id for c in page1.items}
    page2_ids = {c.contract_id for c in page2.items}
    assert page1_ids | page2_ids == {930001, 930002}
    assert page1_ids & page2_ids == set()


# --- Expiry filtering -------------------------------------------------------
#
# A contract past date_expired cannot be accepted in game, so listing it wastes a
# slot in a result set and, worse, sorting by "Time left" ascending puts every dead
# contract ahead of every live one. These use a dedicated region id so no other
# fixture's rows leak in, and expiry offsets are whole days so app/DB clock skew
# cannot flip an assertion.

EXPIRY_REGION_ID = 99999902


def _expiry_contract(contract_id: int, *, expired: bool, items: list[ContractItem] | None = None) -> Contract:
    now = datetime.now(timezone.utc)
    return Contract(
        contract_id=contract_id,
        title=f"Expiry Case {contract_id}",
        price=1_000_000,
        collateral=0,
        status="outstanding",
        type="item_exchange",
        issuer_id=941,
        issuer_corporation_id=941,
        start_location_id=60003760,
        start_location_system_id=30000142,
        start_location_region_id=EXPIRY_REGION_ID,
        for_corporation=False,
        date_issued=now - timedelta(days=20),
        date_expired=now - timedelta(days=2) if expired else now + timedelta(days=5),
        items=items or [],
    )


async def test_expired_contracts_are_excluded_from_the_list(db_session: AsyncSession):
    """The simple (unjoined) path drops contracts whose date_expired has passed."""
    db_session.add_all([
        _expiry_contract(941001, expired=False),
        _expiry_contract(941002, expired=True),
        _expiry_contract(941003, expired=False),
    ])
    await db_session.flush()

    result = await get_contracts(db_session, ContractFilters(region_ids=[EXPIRY_REGION_ID]))

    # Sorted, not positional: these fixtures' date_issued values come from separate
    # datetime.now() calls microseconds apart, so their order under the default
    # date_issued-desc sort is not deterministic (TEST-3). Exclusion is what this pins.
    assert sorted(item.contract_id for item in result.items) == [941001, 941003]
    # total comes from a separate count query; if the predicate reaches only the fetch
    # path the pages shrink while total keeps counting the dead rows (SQLA-1's shape).
    assert result.total == 2


async def test_expired_exclusion_also_applies_on_the_item_joined_path(db_session: AsyncSession):
    """`search` forces an outer join to ContractItem, which is a different query plan
    and a different fetch function — the predicate must hold there too."""
    def item(record_id: int) -> ContractItem:
        return ContractItem(
            record_id=record_id, type_id=587, type_name="Rifter", quantity=1,
            is_included=True, is_singleton=False, is_blueprint_copy=False,
        )

    db_session.add_all([
        _expiry_contract(941011, expired=False, items=[item(9411)]),
        _expiry_contract(941012, expired=True, items=[item(9412)]),
    ])
    await db_session.flush()

    result = await get_contracts(
        db_session,
        ContractFilters(region_ids=[EXPIRY_REGION_ID], search="Rifter"),
    )

    assert [item_.contract_id for item_ in result.items] == [941011]
    assert result.total == 1


async def test_expired_exclusion_holds_across_page_boundaries(db_session: AsyncSession):
    """TEST-4: a filter that leaks on later pages is invisible to a single-page test.
    Five live and four dead contracts, paged two at a time — the union of pages must be
    exactly the live set, with no duplicates and no dead rows anywhere."""
    live_ids = [941101, 941103, 941105, 941107, 941109]
    dead_ids = [941102, 941104, 941106, 941108]
    db_session.add_all(
        [_expiry_contract(cid, expired=False) for cid in live_ids]
        + [_expiry_contract(cid, expired=True) for cid in dead_ids]
    )
    await db_session.flush()

    seen: list[int] = []
    for page in (1, 2, 3):
        result = await get_contracts(
            db_session,
            ContractFilters(region_ids=[EXPIRY_REGION_ID], page=page, size=2),
        )
        assert result.total == len(live_ids)
        seen.extend(item.contract_id for item in result.items)

    assert sorted(seen) == live_ids           # every live contract, exactly once
    assert not set(seen) & set(dead_ids)      # and no dead one on any page


# --- Delisted (sold) contract filtering ------------------------------------
#
# Expiry only catches contracts that ran out of time. A contract that is ACCEPTED
# vanishes from ESI's public list while keeping a future date_expired, so it passes
# the expiry filter and shows as available for up to two weeks. Ingestion stamps
# last_seen_at on every upsert; a contract is present if its stamp matches the newest
# stamp IN ITS OWN REGION. Per-region, not global, so a region whose fetch failed
# stalls its own watermark instead of erasing every contract it holds.

DELISTED_REGION_A = 99999911
DELISTED_REGION_B = 99999912


# The predicate has two branches that must agree. A region named in
# AGGREGATION_REGION_IDS is judged by an UNCORRELATED per-region watermark, evaluated
# once per query; any other region falls back to the correlated form. Configuration is an
# optimization hint, so every delisting case below runs under both branches and must give
# the same answer. Without this parametrisation the fast branch has no coverage at all —
# the default config names only The Forge, and these fixtures use two private region ids.
@pytest.fixture(params=["region-configured", "region-not-configured"])
def liveness_branch(request, monkeypatch):
    """Run a delisting case under the fast branch and the fallback branch alike."""
    configured = (
        [DELISTED_REGION_A, DELISTED_REGION_B] if request.param == "region-configured" else []
    )
    monkeypatch.setattr(
        contract_service.get_settings(), "AGGREGATION_REGION_IDS", configured
    )
    return request.param


def _seen_contract(contract_id: int, *, region: int, seen: datetime | None) -> Contract:
    now = datetime.now(timezone.utc)
    return Contract(
        contract_id=contract_id,
        title=f"Seen Case {contract_id}",
        price=1_000_000,
        collateral=0,
        status="outstanding",
        type="item_exchange",
        issuer_id=943,
        issuer_corporation_id=943,
        start_location_id=60003760,
        start_location_system_id=30000142,
        start_location_region_id=region,
        for_corporation=False,
        date_issued=now - timedelta(days=1),
        date_expired=now + timedelta(days=5),   # live, so only delisting can hide it
        last_seen_at=seen,
    )


async def test_contracts_missing_from_the_latest_run_are_excluded(db_session: AsyncSession, liveness_branch):
    """A contract not restamped by the most recent run for its region was not in ESI's
    public list any more — sold or withdrawn — so it must stop being offered."""
    latest = datetime.now(timezone.utc)
    stale = latest - timedelta(hours=2)
    db_session.add_all([
        _seen_contract(943001, region=DELISTED_REGION_A, seen=latest),
        _seen_contract(943002, region=DELISTED_REGION_A, seen=stale),   # sold
        _seen_contract(943003, region=DELISTED_REGION_A, seen=latest),
    ])
    await db_session.flush()

    result = await get_contracts(db_session, ContractFilters(region_ids=[DELISTED_REGION_A]))

    assert sorted(c.contract_id for c in result.items) == [943001, 943003]
    assert result.total == 2


async def test_a_region_whose_run_failed_keeps_all_its_contracts(db_session: AsyncSession, liveness_branch):
    """THE case that can take the site down. Region A refreshed; region B's fetch failed,
    so nothing in B was restamped. B's contracts must all remain visible — judging them
    against A's newer watermark would erase an entire region at once."""
    fresh = datetime.now(timezone.utc)
    older = fresh - timedelta(hours=3)
    db_session.add_all([
        _seen_contract(943101, region=DELISTED_REGION_A, seen=fresh),
        _seen_contract(943102, region=DELISTED_REGION_B, seen=older),
        _seen_contract(943103, region=DELISTED_REGION_B, seen=older),
    ])
    await db_session.flush()

    result = await get_contracts(
        db_session, ContractFilters(region_ids=[DELISTED_REGION_A, DELISTED_REGION_B])
    )

    assert sorted(c.contract_id for c in result.items) == [943101, 943102, 943103]
    assert result.total == 3


async def test_never_stamped_contracts_stay_visible(db_session: AsyncSession, liveness_branch):
    """Rows predating the last_seen_at column carry NULL. Treating NULL as 'not in the
    latest run' would blank the entire site between the migration and the first run —
    the migration backfills, and this pins the belt-and-braces behaviour besides."""
    db_session.add_all([
        _seen_contract(943201, region=DELISTED_REGION_A, seen=None),
        _seen_contract(943202, region=DELISTED_REGION_A, seen=None),
    ])
    await db_session.flush()

    result = await get_contracts(db_session, ContractFilters(region_ids=[DELISTED_REGION_A]))

    assert result.total == 2


# --- system_ids coverage ----------------------------------------------------
#
# start_location_system_id is populated for NPC stations and NULL for player-owned
# structures, which have no tokenless location→system route. So system_ids has
# PARTIAL coverage by construction, and a bare "N results" hides that: rows the
# user's other criteria selected are dropped for a reason unrelated to their query.
# The list response publishes the size of that residual alongside the total, the
# same convention the ecosystem uses (Adam4EVE's NoP column, EVE Tycoon's per-row
# appraisal method).

SYSTEM_COVERAGE_REGION_ID = 99999911
JITA_SYSTEM_ID = 30000142


def _coverage_contract(
    contract_id: int, *, system_id: int | None, price: float = 1_000_000
) -> Contract:
    now = datetime.now(timezone.utc)
    return Contract(
        contract_id=contract_id,
        title=f"Coverage Case {contract_id}",
        price=price,
        collateral=0,
        status="outstanding",
        type="item_exchange",
        issuer_id=951,
        issuer_corporation_id=951,
        start_location_id=60003760 if system_id is not None else 1_035_466_617_946,
        start_location_system_id=system_id,
        start_location_region_id=SYSTEM_COVERAGE_REGION_ID,
        for_corporation=False,
        date_issued=now - timedelta(days=1),
        date_expired=now + timedelta(days=5),
    )


async def test_system_ids_matches_resolved_contracts_and_reports_the_residual(
    db_session: AsyncSession,
):
    """The filter selects the rows with a known system and says how many it dropped
    for want of one — so "1 result" is readable as "1 of 3 locations we can place"."""
    db_session.add_all([
        _coverage_contract(951001, system_id=JITA_SYSTEM_ID),
        _coverage_contract(951002, system_id=None),
        _coverage_contract(951003, system_id=None),
    ])
    await db_session.flush()

    result = await get_contracts(
        db_session,
        ContractFilters(
            region_ids=[SYSTEM_COVERAGE_REGION_ID], system_ids=[JITA_SYSTEM_ID]
        ),
    )

    assert [item.contract_id for item in result.items] == [951001]
    assert result.total == 1
    assert result.unknown_system_excluded == 2


async def test_the_residual_is_absent_when_system_ids_is_not_applied(
    db_session: AsyncSession,
):
    """Nothing was excluded for want of a system, so there is no coverage figure to
    publish. Null, not 0 — 0 would assert full coverage of a filter never applied."""
    db_session.add_all([
        _coverage_contract(951011, system_id=JITA_SYSTEM_ID),
        _coverage_contract(951012, system_id=None),
    ])
    await db_session.flush()

    result = await get_contracts(
        db_session, ContractFilters(region_ids=[SYSTEM_COVERAGE_REGION_ID])
    )

    assert result.total == 2
    assert result.unknown_system_excluded is None


async def test_the_residual_counts_only_rows_the_other_filters_kept(
    db_session: AsyncSession,
):
    """The figure answers "what did the SYSTEM filter cost me", so a system-less row
    that the user's own criteria already rejected must not inflate it. Counting every
    system-less row in the corpus instead would make the number meaningless."""
    db_session.add_all([
        _coverage_contract(951021, system_id=JITA_SYSTEM_ID, price=1_000_000),
        _coverage_contract(951022, system_id=None, price=1_000_000),
        # Excluded by max_price, not by the system filter.
        _coverage_contract(951023, system_id=None, price=900_000_000),
    ])
    await db_session.flush()

    result = await get_contracts(
        db_session,
        ContractFilters(
            region_ids=[SYSTEM_COVERAGE_REGION_ID],
            system_ids=[JITA_SYSTEM_ID],
            max_price=5_000_000,
        ),
    )

    assert result.total == 1
    assert result.unknown_system_excluded == 1


async def test_the_residual_is_still_reported_when_nothing_matched(
    db_session: AsyncSession,
):
    """The empty result is exactly where the figure matters most: without it, a system
    with only structure-hosted contracts is indistinguishable from an empty one."""
    db_session.add_all([
        _coverage_contract(951031, system_id=None),
        _coverage_contract(951032, system_id=None),
    ])
    await db_session.flush()

    result = await get_contracts(
        db_session,
        ContractFilters(
            region_ids=[SYSTEM_COVERAGE_REGION_ID], system_ids=[JITA_SYSTEM_ID]
        ),
    )

    assert result.total == 0
    assert result.items == []
    assert result.unknown_system_excluded == 2


async def test_the_residual_holds_on_the_item_joined_path(db_session: AsyncSession):
    """`search` forces an outer join to ContractItem — a different query plan whose
    duplicated rows would inflate a naive count. The residual counts DISTINCT
    contracts, so a contract with three items still counts once."""
    def item(record_id: int, contract: Contract) -> ContractItem:
        return ContractItem(
            record_id=record_id, type_id=587, type_name="Rifter", quantity=1,
            is_included=True, is_singleton=False, is_blueprint_copy=False,
        )

    matched = _coverage_contract(951041, system_id=JITA_SYSTEM_ID)
    unresolved = _coverage_contract(951042, system_id=None)
    matched.items = [item(9511, matched)]
    unresolved.items = [item(9512, unresolved), item(9513, unresolved), item(9514, unresolved)]
    db_session.add_all([matched, unresolved])
    await db_session.flush()

    result = await get_contracts(
        db_session,
        ContractFilters(
            region_ids=[SYSTEM_COVERAGE_REGION_ID],
            system_ids=[JITA_SYSTEM_ID],
            search="Rifter",
        ),
    )

    assert result.total == 1
    assert result.unknown_system_excluded == 1


# --- Segment counts and the derived total -----------------------------------
#
# The list envelope publishes a per-type count, and `total` is derived from the
# same grouped statement rather than from a second corpus-scale aggregate. That
# makes the total a computation instead of a query result, so the property that
# matters is equivalence: whatever the caller asked for, the derived total must
# equal the count the pre-existing flat count query would have produced for the
# very same filters.
#
# The corpus deliberately sits in DELISTED_REGION_A/DELISTED_REGION_B — the two
# regions `liveness_branch` names in AGGREGATION_REGION_IDS. Seeding it anywhere
# else makes the parametrisation vacuous: rows outside the configured set take
# the correlated fallback under BOTH params, so the fast branch would never be
# exercised and an equivalence break confined to it would pass unnoticed.

_SEGMENT_KEYS = {"item_exchange", "auction", "courier", "loan", "unknown"}


def _segment_item(
    record_id: int, type_id: int, type_name: str, *, is_copy: bool = False
) -> ContractItem:
    return ContractItem(
        record_id=record_id,
        type_id=type_id,
        type_name=type_name,
        quantity=1,
        is_included=True,
        is_singleton=False,
        # ESI sends is_blueprint_copy only for actual copies, so non-copies carry
        # NULL rather than False (the shape production really has).
        is_blueprint_copy=True if is_copy else None,
    )


@pytest_asyncio.fixture(scope="function")
async def segment_corpus(db_session: AsyncSession):
    """Mixed types, ships and non-ships, multi-item contracts, one stale row.

    Every live row shares one `last_seen_at` value so it sits exactly at its
    region's watermark under either liveness branch; 962007 is stamped earlier and
    is therefore delisted, which keeps the liveness predicate load-bearing rather
    than trivially true for the whole corpus.
    """
    now = datetime.now(timezone.utc)
    stale = now - timedelta(hours=2)

    def _contract(
        contract_id: int,
        *,
        region: int,
        contract_type: str,
        is_ship: bool,
        price: float,
        seen: datetime | None = None,
        items: list[ContractItem] | None = None,
    ) -> Contract:
        return Contract(
            contract_id=contract_id,
            title=f"Segment Case {contract_id}",
            price=price,
            collateral=0,
            status="outstanding",
            type=contract_type,
            issuer_id=962,
            issuer_corporation_id=962,
            start_location_id=60003760,
            start_location_system_id=30000142,
            start_location_region_id=region,
            for_corporation=False,
            date_issued=now - timedelta(days=1),
            date_expired=now + timedelta(days=7),
            last_seen_at=seen if seen is not None else now,
            is_ship_contract=is_ship,
            items=items or [],
        )

    db_session.add_all([
        # Two matching items, so a joined-path filter duplicates this contract's
        # rows and a count without DISTINCT over the join reports it twice.
        _contract(
            962001, region=DELISTED_REGION_A, contract_type="item_exchange",
            is_ship=True, price=1_500_000,
            items=[
                _segment_item(9620011, 587, "Rifter"),
                _segment_item(9620012, 588, "Rifter"),
            ],
        ),
        _contract(
            962002, region=DELISTED_REGION_A, contract_type="item_exchange",
            is_ship=False, price=2_000_000,
            items=[_segment_item(9620021, 448, "Warp Scrambler II")],
        ),
        _contract(
            962003, region=DELISTED_REGION_A, contract_type="auction",
            is_ship=True, price=5_000_000,
            items=[
                _segment_item(9620031, 587, "Rifter"),
                _segment_item(9620032, 621, "Caracal Blueprint", is_copy=True),
            ],
        ),
        _contract(
            962004, region=DELISTED_REGION_A, contract_type="courier",
            is_ship=False, price=0,
        ),
        _contract(
            962005, region=DELISTED_REGION_A, contract_type="loan",
            is_ship=False, price=0,
        ),
        _contract(
            962006, region=DELISTED_REGION_A, contract_type="item_exchange",
            is_ship=True, price=200_000_000,
            items=[_segment_item(9620061, 587, "Rifter")],
        ),
        # Delisted: not restamped by its region's latest run.
        _contract(
            962007, region=DELISTED_REGION_A, contract_type="item_exchange",
            is_ship=True, price=3_000_000, seen=stale,
            items=[_segment_item(9620071, 587, "Rifter")],
        ),
        _contract(
            962011, region=DELISTED_REGION_B, contract_type="auction",
            is_ship=True, price=4_000_000,
            items=[
                _segment_item(9620111, 587, "Rifter"),
                _segment_item(9620112, 448, "Warp Scrambler II"),
                _segment_item(9620113, 621, "Caracal Blueprint", is_copy=True),
            ],
        ),
        _contract(
            962012, region=DELISTED_REGION_B, contract_type="courier",
            is_ship=False, price=0,
        ),
        _contract(
            962013, region=DELISTED_REGION_B, contract_type="item_exchange",
            is_ship=False, price=800_000,
            items=[_segment_item(9620131, 621, "Caracal Blueprint", is_copy=True)],
        ),
        _contract(
            962014, region=DELISTED_REGION_B, contract_type="unknown",
            is_ship=False, price=1_000_000,
        ),
        # A type ESI could add after this enum was written. Contract.type is an
        # unconstrained string, so the row is storable and must stay counted.
        _contract(
            962015, region=DELISTED_REGION_B, contract_type="somenewtype",
            is_ship=False, price=1_000_000,
        ),
    ])
    await db_session.flush()


# Each case is the filter set a caller could actually send. They cover the
# unjoined path, both joined paths (search and type_ids), the EXISTS path
# (is_bpc), both values of the ships-only flag, contract_type alone and combined,
# and a value outside the corpus's designed types.
_EQUIVALENCE_CASES = {
    "unfiltered": {},
    "search-joins-items": {"search": "Rifter"},
    "type-ids-joins-items": {"type_ids": [587]},
    "is-bpc-true": {"is_bpc": True},
    "is-bpc-false": {"is_bpc": False},
    "ships-only": {"is_ship_contract": True},
    "ships-excluded": {"is_ship_contract": False},
    "one-contract-type": {"contract_type": [ContractType.courier]},
    "several-contract-types": {
        "contract_type": [ContractType.item_exchange, ContractType.auction]
    },
    "unknown-contract-type": {"contract_type": [ContractType.unknown]},
    "contract-type-with-ships-only": {
        "contract_type": [ContractType.item_exchange],
        "is_ship_contract": True,
    },
    "price-bounds": {"min_price": 1_000_000, "max_price": 50_000_000},
    "search-with-ships-only": {"search": "Rifter", "is_ship_contract": True},
}


@pytest.mark.parametrize("case", sorted(_EQUIVALENCE_CASES), ids=sorted(_EQUIVALENCE_CASES))
async def test_the_derived_total_equals_the_flat_count_for_the_same_filters(
    db_session: AsyncSession, segment_corpus, liveness_branch, case
):
    """`total` is now derived from the grouped statement, so it must still agree
    with counting the filtered query directly.

    The reference is built here rather than borrowed from the service, the way the
    list path built it before this change: base select, the item join iff the
    filters need one, both filter helpers, count DISTINCT contract ids. A
    derivation that lifts the wrong predicate, folds the wrong bucket, or picks the
    wrong aggregate under the ships-only flag disagrees with it.
    """
    overrides = _EQUIVALENCE_CASES[case]
    filters = ContractFilters(
        region_ids=[DELISTED_REGION_A, DELISTED_REGION_B], **overrides
    )

    reference = select(Contract)
    if contract_service._needs_item_join(filters):
        reference = reference.outerjoin(ContractItem)
    reference = contract_service._apply_contract_filters(reference, filters)
    reference = contract_service._apply_item_filters(reference, filters)
    expected = await contract_service._count_distinct_contracts(db_session, reference)

    # A case matching nothing would satisfy the equality vacuously.
    assert expected > 0, f"{case} selects no contracts; the corpus no longer covers it"

    result = await get_contracts(db_session, filters)

    assert result.total == expected, f"{case} ({liveness_branch})"
    assert set(result.segment_counts) == _SEGMENT_KEYS


async def test_segment_counts_are_zero_filled_over_every_contract_type(
    db_session: AsyncSession,
):
    """SQL emits no group for a type nothing matched, and a client rendering a
    stable set of segments needs the key anyway — so the zeros are filled in here
    rather than guessed at by each consumer."""
    result = await get_contracts(db_session, ContractFilters(region_ids=[99999962]))

    assert result.total == 0
    assert result.segment_counts == {
        "item_exchange": 0,
        "auction": 0,
        "courier": 0,
        "loan": 0,
        "unknown": 0,
    }


async def test_a_stored_type_outside_the_enum_is_counted_under_unknown(
    db_session: AsyncSession, segment_corpus
):
    """Contract.type is written straight from ESI with no constraint, so a type
    added after this enum was written must stay counted and reachable rather than
    dropping out of the sum — a total short of the corpus would also fire the
    empty-page short-circuit while rows exist."""
    filters = ContractFilters(region_ids=[DELISTED_REGION_A, DELISTED_REGION_B], size=100)

    result = await get_contracts(db_session, filters)

    # 962014 is a stored "unknown"; 962015 is the unrecognised string folded in
    # beside it.
    assert result.segment_counts["unknown"] == 2
    assert 962015 in {item.contract_id for item in result.items}
    assert sum(result.segment_counts.values()) == result.total


# --- Observed region coverage on the list envelope --------------------------
#
# Regions 99999967 (A), 99999968 (B), 99999969 (configured but never ingested),
# 99999970 (ingested but never stamped) — Task B4's claim under the plan's
# 99999960–99999979 allocation.
#
# The envelope reports which regions the corpus ACTUALLY holds, so a client can
# distinguish "that region is not covered" from "nothing there matched" without
# embedding a region literal of its own. The distinction only has teeth if the
# figure is read off observed rows: AGGREGATION_REGION_IDS states intent, and for
# the whole ingestion window after a coverage change it names a region holding
# nothing at all.

OBSERVED_REGION_A = 99999967
OBSERVED_REGION_B = 99999968
OBSERVED_REGION_CONFIGURED_ONLY = 99999969
OBSERVED_REGION_UNSTAMPED = 99999970


def _region_contract(
    contract_id: int, *, region: int, seen: datetime | None
) -> Contract:
    now = datetime.now(timezone.utc)
    return Contract(
        contract_id=contract_id,
        title=f"Coverage Case {contract_id}",
        price=1_000_000,
        collateral=0,
        status="outstanding",
        type="item_exchange",
        issuer_id=967,
        issuer_corporation_id=967,
        start_location_id=60003760,
        start_location_system_id=30000142,
        start_location_region_id=region,
        for_corporation=False,
        date_issued=now - timedelta(days=1),
        date_expired=now + timedelta(days=7),
        last_seen_at=seen,
    )


async def test_coverage_reports_every_region_the_corpus_holds(db_session: AsyncSession):
    """`ingested_region_ids` is every distinct region with rows, ascending, and
    `as_of` is the newest ingestion stamp across all of them — not the newest in the
    region the caller filtered on, which would read as staleness the corpus does not
    have."""
    newest = datetime.now(timezone.utc)
    older = newest - timedelta(hours=3)
    db_session.add_all([
        _region_contract(967001, region=OBSERVED_REGION_A, seen=older),
        _region_contract(967002, region=OBSERVED_REGION_A, seen=older),
        _region_contract(968001, region=OBSERVED_REGION_B, seen=newest),
    ])
    await db_session.flush()

    result = await get_contracts(
        db_session, ContractFilters(region_ids=[OBSERVED_REGION_A])
    )

    # The page is region A alone; the coverage figure is corpus-wide.
    assert {item.contract_id for item in result.items} == {967001, 967002}
    assert result.coverage.ingested_region_ids == [OBSERVED_REGION_A, OBSERVED_REGION_B]
    assert result.coverage.as_of == newest


async def test_coverage_on_an_empty_corpus_is_empty_rather_than_absent(
    db_session: AsyncSession,
):
    """Nothing ingested is a state the client must be able to render, so the field is
    present and empty rather than omitted — and `as_of` is None, not the epoch."""
    result = await get_contracts(db_session, ContractFilters())

    assert result.total == 0
    assert result.coverage.ingested_region_ids == []
    assert result.coverage.as_of is None


async def test_coverage_is_carried_onto_an_empty_page(db_session: AsyncSession):
    """The empty-page short-circuit builds its own response, and coverage is exactly
    what an empty page needs: a reader who filtered into an uncovered region can only
    tell that apart from "covered but nothing matched" by reading this field."""
    stamped = datetime.now(timezone.utc)
    db_session.add(_region_contract(967101, region=OBSERVED_REGION_A, seen=stamped))
    await db_session.flush()

    result = await get_contracts(
        db_session, ContractFilters(region_ids=[OBSERVED_REGION_CONFIGURED_ONLY])
    )

    assert result.total == 0
    assert result.items == []
    assert result.coverage.ingested_region_ids == [OBSERVED_REGION_A]
    assert result.coverage.as_of == stamped


async def test_a_configured_but_uningested_region_is_absent_from_coverage(
    db_session: AsyncSession, monkeypatch
):
    """Coverage is observed reality, never configured intent. The two diverge for the
    whole ingestion window after a coverage change, and during that window the
    configured value would tell a reader a region is covered while it holds nothing —
    the exact misreport this field exists to prevent."""
    stamped = datetime.now(timezone.utc)
    db_session.add_all([
        _region_contract(967201, region=OBSERVED_REGION_A, seen=stamped),
        _region_contract(968201, region=OBSERVED_REGION_B, seen=stamped),
    ])
    await db_session.flush()
    monkeypatch.setattr(
        contract_service.get_settings(),
        "AGGREGATION_REGION_IDS",
        [OBSERVED_REGION_A, OBSERVED_REGION_B, OBSERVED_REGION_CONFIGURED_ONLY],
    )

    result = await get_contracts(
        db_session, ContractFilters(region_ids=[OBSERVED_REGION_A])
    )

    assert OBSERVED_REGION_CONFIGURED_ONLY not in result.coverage.ingested_region_ids
    assert result.coverage.ingested_region_ids == [OBSERVED_REGION_A, OBSERVED_REGION_B]


async def test_a_region_whose_rows_are_all_unstamped_still_counts_as_covered(
    db_session: AsyncSession,
):
    """`last_seen_at` is nullable — rows predating the column carry no stamp, and
    still_listed_by_esi keeps them visible. The region holds contracts, so it is
    covered; its missing stamp must not remove it from the list nor collide with a
    real stamp when the newest is picked."""
    stamped = datetime.now(timezone.utc)
    db_session.add_all([
        _region_contract(967301, region=OBSERVED_REGION_A, seen=stamped),
        _region_contract(970301, region=OBSERVED_REGION_UNSTAMPED, seen=None),
    ])
    await db_session.flush()

    result = await get_contracts(db_session, ContractFilters())

    assert result.coverage.ingested_region_ids == [
        OBSERVED_REGION_A,
        OBSERVED_REGION_UNSTAMPED,
    ]
    assert result.coverage.as_of == stamped


# --- The Name sort's SQL headline against the displayed one -----------------
#
# _primary_label_sort_key restates _primary_label in SQL. Each case is held to a literal
# as well as to the Python function, so the two cannot drift together unnoticed.


def _label_contract(contract_id: int, **overrides) -> Contract:
    now = datetime.now(timezone.utc)
    fields = dict(
        contract_id=contract_id, title="", price=1, collateral=0, status="outstanding",
        type="item_exchange", issuer_id=1, issuer_corporation_id=1, for_corporation=False,
        date_issued=now, date_expired=now + timedelta(days=7),
    )
    fields.update(overrides)
    return Contract(**fields)


def _label_item(record_id: int, type_name: str | None, category: str | None = "module", **overrides):
    fields = dict(
        record_id=record_id, type_id=1, type_name=type_name, category=category, quantity=1,
        is_included=True, is_singleton=False,
    )
    fields.update(overrides)
    return ContractItem(**fields)


async def _sort_keys(db_session: AsyncSession) -> dict[int, str]:
    rows = await db_session.execute(select(Contract.contract_id, _primary_label_sort_key()))
    return dict(rows.tuples().all())


async def test_primary_label_sort_key_matches_displayed_headline(db_session: AsyncSession):
    """One corpus, one contract per branch of the headline rule."""
    huge_id = 2**63 - 1
    cases = [
        ("requested ship is no headline", "Offered Module", {}, [
            _label_item(1, "Requested Ship", "ship", is_included=False),
            _label_item(2, "Offered Module"),
        ]),
        ("ship outranks an earlier module", "Rokh", {}, [
            _label_item(11, "Adaptive Module"), _label_item(12, "Rokh", "ship"),
        ]),
        ("first-recorded ship, not first by name", "Zealot", {}, [
            _label_item(22, "Atron", "ship"), _label_item(21, "Zealot", "ship"),
        ]),
        ("first-recorded module, not first by name", "Zulu Module", {}, [
            _label_item(32, "Alpha Module"), _label_item(31, "Zulu Module"),
        ]),
        ("unnamed ships yield to a named module", "Named Module", {}, [
            _label_item(41, None, "ship"), _label_item(42, "", "ship"),
            _label_item(43, "Named Module"),
        ]),
        ("no item has a name", "Titled Lot", {"title": "Titled Lot"}, [
            _label_item(51, None, "ship"), _label_item(52, ""),
        ]),
        ("only requested items", "Wanted Lot", {"title": "Wanted Lot"}, [
            _label_item(61, "Requested Ship", "ship", is_included=False),
        ]),
        ("the category word decides, exactly", "First Module", {}, [
            _label_item(71, "First Module", None, category_id=6),
            _label_item(72, "Capitalized Category", "Ship", category_id=6),
        ]),
        ("the category word outranks its id", "Worded Ship", {}, [
            _label_item(81, "Numbered Ship", "module", category_id=6),
            _label_item(82, "Worded Ship", "ship", category_id=7),
        ]),
        ("item names are not trimmed", "  Padded Name  ", {"title": "Unused"}, [
            _label_item(91, "  Padded Name  "),
        ]),
        ("a whitespace item name is a name", "   ", {"title": "Unused"}, [
            _label_item(101, "   "),
        ]),
        ("case and accents survive", "\u00c9lan mIxEd \u8239", {}, [
            _label_item(111, "\u00c9lan mIxEd \u8239", "ship"),
        ]),
        ("title is trimmed outside only", "Two  words", {"title": " \t Two  words \n"}, []),
        ("titled courier", "Haul this", {
            "type": "courier", "title": "Haul this", "end_location_name": "Jita"}, []),
        ("courier with a destination", "Courier to Jita", {
            "type": "courier", "end_location_name": "Jita"}, []),
        ("courier with a whitespace destination", "Courier to   ", {
            "type": "courier", "title": "   ", "end_location_name": "  "}, []),
        ("courier with an empty destination", "Courier", {
            "type": "courier", "title": None, "end_location_name": ""}, []),
        ("courier with no destination", "Courier", {
            "type": "courier", "end_location_name": None}, []),
        ("null title", "Contract 119", {"title": None}, []),
        ("empty title", "Contract 120", {"title": ""}, []),
        ("whitespace title", "Contract 121", {"title": " \u3000\t"}, []),
        ("loan with a destination", "Contract 122", {
            "type": "loan", "end_location_name": "Jita"}, []),
        ("type outside the enum", "Contract 123", {"type": "barter"}, []),
        ("largest id", f"Contract {huge_id}", {"contract_id": huge_id}, []),
    ]
    literal = {}
    for contract_id, (label, headline, fields, items) in enumerate(cases, start=101):
        fields = {"contract_id": contract_id, "items": items, **fields}
        db_session.add(_label_contract(**fields))
        literal[fields["contract_id"]] = (label, headline)
    await db_session.flush()

    keys = await _sort_keys(db_session)
    stored = await db_session.execute(
        select(Contract).options(selectinload(Contract.items))
        .execution_options(populate_existing=True)
    )
    displayed = {
        contract.contract_id: _primary_label(contract, _offered_items(contract))
        for contract in stored.scalars()
    }

    assert {cid: (literal[cid][0], key) for cid, key in keys.items()} == literal
    assert {cid: (literal[cid][0], text) for cid, text in displayed.items()} == literal


async def test_primary_label_sort_key_matches_python_title_whitespace(db_session: AsyncSession):
    """The trimmed set is exactly what str.strip() strips, and PostgreSQL trims all of it.

    U+200B and U+FEFF look blank and are not whitespace to Python, so a title of nothing
    else still headlines its contract.
    """
    stripped = [chr(point) for point in range(0x110000) if chr(point).isspace()]
    assert len(stripped) == 29
    assert sorted(_TITLE_WHITESPACE) == stripped

    expected = {}
    for index, character in enumerate(stripped + ["\u200b", "\ufeff"]):
        kept = "" if character in stripped else character
        for contract_id, title, headline in (
            (1000 + index, f"{character}Alpha{character}", f"{kept}Alpha{kept}"),
            (2000 + index, character, kept or f"Contract {2000 + index}"),
            (3000 + index, f"Al{character}pha", f"Al{character}pha"),
        ):
            db_session.add(_label_contract(contract_id, title=title))
            expected[contract_id] = headline
            assert (title.strip() or f"Contract {contract_id}") == headline
    await db_session.flush()

    assert await _sort_keys(db_session) == expected
