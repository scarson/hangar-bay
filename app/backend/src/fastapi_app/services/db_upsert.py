from typing import AbstractSet, Any, Dict, Iterable, Iterator, List, Optional

from sqlalchemy import func, inspect
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

# asyncpg caps a statement at 32767 bind parameters; a single UPDATE ... WHERE
# contract_id IN (<all ids>) over a whole run (production scale ~35k contracts)
# blows that ceiling and rolls back the entire aggregation transaction. Chunk the
# id-list UPDATEs so no statement ever exceeds the cap.
UPDATE_ID_CHUNK_SIZE = 1000


def chunk_ids(ids: Iterable[int]) -> Iterator[list[int]]:
    """Yield id-list slices capped at UPDATE_ID_CHUNK_SIZE (asyncpg bind limit)."""
    id_list = list(ids)
    for start in range(0, len(id_list), UPDATE_ID_CHUNK_SIZE):
        yield id_list[start : start + UPDATE_ID_CHUNK_SIZE]


def _on_conflict(stmt, table, name: str, preserve_on_null, never_lowered):
    """What an upsert writes to one column of a row that exists already."""
    if name in preserve_on_null:
        return func.coalesce(stmt.excluded[name], table.c[name])
    if name in never_lowered:
        return func.greatest(stmt.excluded[name], table.c[name])
    return stmt.excluded[name]


async def bulk_upsert(
    db: AsyncSession,
    model_class,
    values: List[Dict[str, Any]],
    preserve_on_null: Optional[AbstractSet[str]] = None,
    never_lowered: Optional[AbstractSet[str]] = None,
):
    """
    Performs a bulk "upsert" (insert on conflict update) operation.

    This function is compatible with both PostgreSQL and SQLite backends.

    Args:
        db: The SQLAlchemy AsyncSession.
        model_class: The SQLAlchemy ORM model class for the table.
        values: A list of dictionaries, where each dictionary represents a row to upsert.
        preserve_on_null: Column names for which NULL in an update row means
            "unknown this run", not "clear the value". On conflict these compile
            to COALESCE(excluded.col, table.col), so a degraded enrichment run
            (e.g. a partial /universe/names map) cannot blank a previously
            stored value; a non-NULL value still overwrites. Fresh inserts are
            unaffected — NULL inserts as NULL. Supported on PostgreSQL and
            SQLite only; other dialects raise NotImplementedError.
        never_lowered: Column names whose stored value an update row may raise but
            not lower, whichever of two writers commits last. A NULL on either side
            loses to a value. PostgreSQL only; other dialects raise
            NotImplementedError.
    """
    if not values:
        return

    preserve_on_null = preserve_on_null or frozenset()
    never_lowered = never_lowered or frozenset()

    table = model_class.__table__
    primary_key_cols = [c.name for c in inspect(model_class).primary_key]
    # Only update columns the caller actually supplied. `stmt.excluded`
    # enumerates EVERY table column, so building set_ from it wholesale
    # clobbers omitted columns with their defaults on conflict — that decayed
    # enrichment-maintained fields (is_ship_contract) on ETag-304 re-ingestion.
    supplied_cols = [name for name in values[0] if name not in primary_key_cols]

    def _update_cols(stmt):
        return {
            name: _on_conflict(stmt, table, name, preserve_on_null, never_lowered)
            for name in supplied_cols
        }

    dialect = db.bind.dialect.name
    if never_lowered and dialect != "postgresql":
        raise NotImplementedError(
            f"never_lowered is not supported on dialect {dialect!r}"
        )
    if dialect == "postgresql":
        stmt = pg_insert(table).values(values)
        stmt = stmt.on_conflict_do_update(
            index_elements=primary_key_cols,
            set_=_update_cols(stmt),
        )
    elif dialect == "sqlite":
        stmt = sqlite_insert(table).values(values)
        stmt = stmt.on_conflict_do_update(
            index_elements=primary_key_cols,
            set_=_update_cols(stmt),
        )
    else:
        # A basic fallback for other dialects, though less performant. It cannot
        # honor preserve_on_null: merge cannot tell an insert from an update, so
        # dropping a NULL-valued key would let a column default replace the
        # requested NULL on fresh inserts.
        if preserve_on_null:
            raise NotImplementedError(
                f"preserve_on_null is not supported on dialect {dialect!r}"
            )
        for value in values:
            await db.merge(model_class(**value))
        await db.flush()
        return

    await db.execute(stmt)
