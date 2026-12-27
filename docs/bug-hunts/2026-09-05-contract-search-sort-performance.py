# ABOUTME: Diagnostic comparing two contract_service versions on one synthetic corpus: service time and EXPLAIN evidence.
# ABOUTME: Needs PERF_DATABASE_URL (a disposable database it creates tables in), PERF_BASELINE_SOURCE, PERF_CONTRACTS and PERF_OUTPUT.
"""Not a regression test: it asserts only that both versions answer the same question.

The corpus is seeded once per database and reused by later runs, so a case subset can be
repeated without paying for it again. Baseline and candidate calls alternate, swapping
which goes first on each sample, so machine load drifts over both alike.
"""
import importlib.util
import json
import os
import statistics
import sys
import time

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

import fastapi_app.services.contract_service as candidate
from fastapi_app.db import Base
from fastapi_app.models.contracts import Contract
from fastapi_app.schemas.contracts import ContractFilters

SAMPLES = 5
PAGE_SIZE = 50
STATEMENT_TIMEOUT_MS = 30_000
WIDGET_TYPE_ID = 97901
REGIONS = (10000002, 10000043, 10000030, 10000032, 10000042)

FILTERS = {
    "unrestricted": {},
    "ships-only": {"is_ship_contract": True},
    "region": {"region_ids": [REGIONS[0]]},
    "search": {"search": "Widget"},
    "type": {"type_ids": [WIDGET_TYPE_ID]},
    # A hundred ordinary types, a few percent of the corpus; "type" above matches half of it.
    "narrow-type": {"type_ids": list(range(1000, 1100))},
}

# One in five contracts is an item-less courier; the rest carry 1, 8 or 32 items in equal
# shares. Regions cycle independently of type. Half the item-bearing contracts hold a ship,
# recorded third (or alone). Every fourth item is a "Widget" of one type id, half of them
# requested, which is what the item filters match.
SEED_CONTRACTS = """
INSERT INTO contracts (
    contract_id, title, price, collateral, status, type, issuer_id, issuer_corporation_id,
    start_location_id, start_location_region_id, for_corporation, date_issued, date_expired,
    volume, end_location_name, is_ship_contract, item_processing_status, last_seen_at)
SELECT 900000000 + n, CASE WHEN n % 2 = 0 THEN '' ELSE 'Lot ' || md5(n::text) END,
       (n * 7919) % 1000000, 0, 'outstanding',
       CASE WHEN n % 5 = 0 THEN 'courier' WHEN n % 5 = 1 THEN 'auction' ELSE 'item_exchange' END,
       1, 1, 60003760, (ARRAY[{regions}])[1 + (n / 5) % 5], false,
       now() - (n % 20000) * interval '1 minute', now() + interval '30 days', n % 1000,
       'Station ' || n % 300, n % 5 <> 0 AND n % 2 = 0, 'COMPLETED', now()
FROM generate_series(1, {contracts}) AS n
"""
SEED_ITEMS = """
INSERT INTO contract_items (
    record_id, contract_id, type_id, quantity, is_included, is_singleton, type_name,
    category, category_id)
SELECT n * 100 + k, 900000000 + n,
       CASE WHEN k % 4 = 0 THEN {widget} ELSE 1000 + (n * 31 + k) % 5000 END, 1,
       NOT (k % 8 = 0), false,
       CASE WHEN k % 4 = 0 THEN 'Widget ' || md5((n * 100 + k)::text)
            WHEN n % 2 = 0 AND k = least(3, fanout) THEN 'Ship ' || md5(((n * 13) % 400)::text)
            ELSE 'Module ' || md5(((n * 31 + k) % 5000)::text) END,
       CASE WHEN n % 2 = 0 AND k = least(3, fanout) THEN 'ship' ELSE 'module' END,
       CASE WHEN n % 2 = 0 AND k = least(3, fanout) THEN 6 ELSE 7 END
FROM generate_series(1, {contracts}) AS n
CROSS JOIN LATERAL (SELECT (ARRAY[1, 8, 32])[1 + n % 3] AS fanout) AS f
CROSS JOIN LATERAL generate_series(1, fanout) AS k
WHERE n % 5 <> 0
"""


def _load_baseline(path: str):
    name = "fastapi_app.services.contract_service_baseline"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


async def _seed_once(engine, contracts: int) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        present = await conn.scalar(select(func.count()).select_from(Contract))
        if present == contracts:
            return
        assert present == 0, f"unexpected corpus of {present} contracts"
        await conn.execute(text(SEED_CONTRACTS.format(
            regions=",".join(map(str, REGIONS)), contracts=contracts)))
        await conn.execute(text(SEED_ITEMS.format(widget=WIDGET_TYPE_ID, contracts=contracts)))
    async with engine.connect() as conn:
        autocommit = await conn.execution_options(isolation_level="AUTOCOMMIT")
        await autocommit.execute(text("VACUUM ANALYZE contracts, contract_items"))


def _nodes(plan: dict):
    yield plan
    for child in plan.get("Plans", []):
        yield from _nodes(child)


def _reads(document: dict) -> dict:
    """The parts of an EXPLAIN document the comparison argues from."""
    plan = document["Plan"]
    nodes = list(_nodes(plan))
    item_nodes = [n for n in nodes if n.get("Relation Name") == "contract_items"]
    return {
        "execution_ms": round(document["Execution Time"], 2),
        "planning_ms": round(document["Planning Time"], 2),
        "jit_ms": round(document.get("JIT", {}).get("Timing", {}).get("Total", 0.0), 2),
        "buffers": plan["Shared Hit Blocks"] + plan["Shared Read Blocks"],
        "read_blocks": plan["Shared Read Blocks"],
        "temp_blocks": plan["Temp Read Blocks"] + plan["Temp Written Blocks"],
        "rows": plan["Actual Rows"],
        "widest_join_rows": max(
            (n["Actual Rows"] * n["Actual Loops"] for n in nodes
             if n["Node Type"] in ("Hash Join", "Nested Loop", "Merge Join")), default=0),
        "grouped_rows": max(
            (n["Actual Rows"] for n in nodes if n["Node Type"] == "Aggregate"), default=None),
        "item_scans": [
            {"alias": n["Alias"], "node": n["Node Type"], "index": n.get("Index Name"),
             "loops": n["Actual Loops"], "rows_per_loop": n["Actual Rows"],
             "removed_by_filter": n.get("Rows Removed by Filter", 0)}
            for n in item_nodes
        ],
    }


@pytest.mark.asyncio
async def test_compare_sort_cost():
    contracts = int(os.environ["PERF_CONTRACTS"])
    chosen = os.environ.get("PERF_FILTERS", ",".join(FILTERS)).split(",")
    services = {
        "baseline": _load_baseline(os.environ["PERF_BASELINE_SOURCE"]),
        "candidate": candidate,
    }
    engine = create_async_engine(os.environ["PERF_DATABASE_URL"], pool_size=1, max_overflow=0)
    await _seed_once(engine, contracts)

    statements: list[tuple[str, tuple]] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append((statement, parameters))

    async with engine.connect() as conn:
        await conn.execute(text(f"SET statement_timeout = {STATEMENT_TIMEOUT_MS}"))

        async def call(variant: str, filters: ContractFilters):
            statements.clear()
            async with AsyncSession(bind=conn, expire_on_commit=False) as session:
                started = time.perf_counter()
                response = await services[variant].get_contracts(session, filters)
                elapsed = (time.perf_counter() - started) * 1000
            return response, elapsed, list(statements)

        cases = [(name, "ship_name", d) for name in chosen for d in ("asc", "desc")]
        if "unrestricted" in chosen:
            cases.append(("unrestricted", "date_issued", "desc"))
        results = []
        for name, sort_by, direction in cases:
            def filters_for(page: int) -> ContractFilters:
                return ContractFilters(
                    **FILTERS[name], sort_by=sort_by, sort_direction=direction,
                    page=page, size=PAGE_SIZE)

            total = (await call("candidate", filters_for(1)))[0].total
            assert total > PAGE_SIZE, f"{name} has no later page"
            for page in (1, max(2, -(-total // PAGE_SIZE) // 2)):
                filters = filters_for(page)
                record = {"filter": name, "sort": sort_by, "direction": direction,
                          "page": page, "total": total}
                served = {}
                for variant in services:  # Warm-up, and the statements to explain.
                    served[variant], _, issued = await call(variant, filters)
                    counting = next(s for s in issued if "GROUP BY contracts.type" in s[0])
                    paging = next(s for s in issued if " LIMIT " in s[0] and "ORDER BY" in s[0])
                    explained = {}
                    for label, (statement, parameters) in (
                        ("page_query", paging), ("count_query", counting),
                    ):
                        raw = await conn.exec_driver_sql(
                            "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + statement, parameters)
                        document = raw.scalar_one()
                        document = json.loads(document) if isinstance(document, str) else document
                        explained[label] = _reads(document[0])
                    record[variant] = {"statements": len(issued), **explained}
                assert served["baseline"].total == served["candidate"].total == total
                assert served["baseline"].segment_counts == served["candidate"].segment_counts
                if sort_by == "date_issued":
                    assert [i.contract_id for i in served["baseline"].items] == [
                        i.contract_id for i in served["candidate"].items]
                timings = {variant: [] for variant in services}
                for sample in range(SAMPLES):
                    order = list(services) if sample % 2 == 0 else list(services)[::-1]
                    for variant in order:
                        timings[variant].append((await call(variant, filters))[1])
                for variant, samples in timings.items():
                    record[variant]["service_ms"] = [round(s, 1) for s in samples]
                    record[variant]["service_median_ms"] = round(statistics.median(samples), 1)
                results.append(record)
        environment = {
            "server": await conn.scalar(text("SHOW server_version")),
            "shared_buffers": await conn.scalar(text("SHOW shared_buffers")),
            "work_mem": await conn.scalar(text("SHOW work_mem")),
            "jit": await conn.scalar(text("SHOW jit")),
            "collation": await conn.scalar(text(
                "SELECT datcollate FROM pg_database WHERE datname = current_database()")),
            "contracts": contracts,
            "items": await conn.scalar(text("SELECT count(*) FROM contract_items")),
        }
    await engine.dispose()
    with open(os.environ["PERF_OUTPUT"], "w") as output:
        json.dump({"environment": environment, "results": results}, output, indent=1)
