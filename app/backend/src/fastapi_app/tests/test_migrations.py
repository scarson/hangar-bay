# ABOUTME: Guards the alembic env.py contract — import-safe outside alembic, migration/model equivalence (Task 3.9).
import importlib.util
from pathlib import Path

import pytest

from fastapi_app.tests.conftest import TEST_DATABASE_URL


def test_alembic_env_import_is_side_effect_free():
    """Importing env.py outside an alembic EnvironmentContext must not run migrations
    (the invocation tail is guarded); reaching the end of the module without error IS the assertion."""
    env_path = Path(__file__).resolve().parents[2] / "alembic" / "env.py"
    spec = importlib.util.spec_from_file_location("alembic_env_import_check", env_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)   # raises if the tail fires without alembic context
    assert callable(module.do_run_migrations)


async def _settings_migrations_run_with(monkeypatch, url: str) -> dict[str, str]:
    """The memory settings in force on the connection a deploy's migrations use."""
    from sqlalchemy import text

    env_path = Path(__file__).resolve().parents[2] / "alembic" / "env.py"
    spec = importlib.util.spec_from_file_location("alembic_env_memory_check", env_path)
    env = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(env)
    seen: dict[str, str] = {}

    def record(connection):
        for name in ("maintenance_work_mem", "max_parallel_maintenance_workers"):
            seen[name] = connection.scalar(text(f"SHOW {name}"))

    monkeypatch.setattr(env.settings, "DATABASE_URL", url)
    monkeypatch.setattr(env, "do_run_migrations", record)
    await env.run_migrations_online_async_cli()
    return seen


@pytest.mark.asyncio
async def test_a_deploys_migrations_run_with_little_memory(monkeypatch):
    """Production's database has 256 MB in all, and the old code is still using most of it.
    With PostgreSQL's defaults a table rewrite had the whole server killed (DEPLOY-10)."""
    assert await _settings_migrations_run_with(monkeypatch, TEST_DATABASE_URL) == {
        "maintenance_work_mem": "16MB",
        "max_parallel_maintenance_workers": "0",
    }


def test_migrated_schema_matches_model_metadata(blank_migrated_sync_connection):
    """Baseline-migration <-> model-metadata equivalence: schema drift cannot accumulate
    silently once production schema flows through Alembic only (spec §5)."""
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext

    from fastapi_app.db import Base

    # Match env.py's comparison flags — without compare_server_default the guard is
    # blind to exactly the server-default autogen-hazard class spec §5 hand-reviews.
    ctx = MigrationContext.configure(
        blank_migrated_sync_connection,
        opts={"compare_type": True, "compare_server_default": True},
    )
    diff = compare_metadata(ctx, Base.metadata)
    assert diff == [], f"schema drift between migrations and models: {diff}"


def test_downgrade_refuses_while_priceless_contracts_exist(blank_migrated_sync_connection):
    """The price-nullable migration's downgrade must fail with a stated reason, not an
    incidental NotNullViolation: restoring NOT NULL would require deleting or zero-filling
    contracts ESI legitimately sent without a price (ESI-3). The guard is emitted SQL
    (a DO block), so the refusal surfaces as the database's RaiseException carrying the
    stated message."""
    from pathlib import Path

    import pytest
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    conn = blank_migrated_sync_connection
    conn.execute(
        text(
            """
            INSERT INTO contracts
                (contract_id, collateral, status, type, issuer_id,
                 issuer_corporation_id, for_corporation, date_issued, date_expired,
                 item_processing_status, is_ship_contract)
            VALUES
                (990001, 0, 'outstanding', 'item_exchange', 1, 1, FALSE,
                 '2026-07-01T00:00:00Z', '2026-12-31T00:00:00Z', 'PENDING_ITEMS',
                 FALSE)
            """
        )
    )
    conn.commit()

    cfg = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    cfg.attributes["connection"] = conn
    try:
        with pytest.raises(
            DBAPIError,
            match=r"cannot restore NOT NULL on contracts\.price: 1 stored "
                  r"contract\(s\) have no price.*data decision this migration "
                  r"refuses to make",
        ):
            # Explicit target, never "-1": a relative step silently re-targets
            # itself the moment a newer migration lands above this one. The
            # preceding migrations' downgrades run first on the walk; the
            # refusal aborts the one caller-managed transaction, so the
            # rollback below restores every step.
            command.downgrade(cfg, "685dab7d6df5")
    finally:
        # The fixture is SESSION-scoped (TEST-23): one database and one
        # connection shared by every consumer. Leave both exactly as found
        # WHATEVER this test's outcome — clear any open/aborted transaction,
        # remove the row this test committed, and restore head (the first
        # single-step downgrade above committed).
        conn.rollback()
        conn.execute(text("DELETE FROM contracts WHERE contract_id = 990001"))
        conn.commit()
        command.upgrade(cfg, "head")
        conn.commit()


def test_clean_downgrade_restores_not_null_on_price(blank_migrated_sync_connection):
    """With no price-less rows the downgrade must actually restore the constraint —
    the guard test alone would stay green if the alteration itself were dropped."""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import text

    conn = blank_migrated_sync_connection
    cfg = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    cfg.attributes["connection"] = conn
    # Explicit targets, never "-1" — a relative step silently re-targets
    # itself the moment a newer migration lands above this one.
    command.downgrade(cfg, "685dab7d6df5")
    conn.commit()

    try:
        nullable = conn.execute(
            text(
                "SELECT is_nullable FROM information_schema.columns "
                "WHERE table_name = 'contracts' AND column_name = 'price'"
            )
        ).scalar_one()
        assert nullable == "NO"
    finally:
        # Session-scoped fixture: restore head so any later consumer sees the
        # schema the fixture promises, whatever this test's outcome.
        command.upgrade(cfg, "head")
        conn.commit()


def test_offline_downgrade_renders_a_transaction_wrapped_locked_guard():
    """`alembic downgrade --sql` must emit a script that is executable as rendered:
    LOCK TABLE is only legal inside a transaction block, so BEGIN/COMMIT must wrap
    the guard, and the lock must precede the check for guard+alteration atomicity
    against concurrent writers. This pins both the env.py offline transaction
    wrapper and the lock's presence — deleting either regresses silently
    otherwise."""
    import io
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    buffer = io.StringIO()
    cfg = Config(
        str(Path(__file__).resolve().parents[2] / "alembic.ini"),
        output_buffer=buffer,
    )
    command.downgrade(cfg, "f2a91c3b7e04:685dab7d6df5", sql=True)
    rendered = buffer.getvalue()

    begin = rendered.index("BEGIN")
    lock = rendered.index("LOCK TABLE contracts IN ACCESS EXCLUSIVE MODE")
    guard = rendered.index("cannot restore NOT NULL on contracts.price")
    alter = rendered.index("ALTER COLUMN price SET NOT NULL")
    commit = rendered.index("COMMIT")
    assert begin < lock < guard < alter < commit


def test_offline_issuer_downgrade_renders_a_locked_guard_then_drops_the_indexes():
    """The issuer downgrade's emitted SQL carries the same atomicity contract as the
    price one, plus a step order of its own.

    a7c44d19e582 reuses the f2a91c3b7e04 shape — LOCK TABLE is only legal inside a
    transaction block, and the lock must precede the guard so the check and the
    alteration cannot be split by a concurrent writer — but only the price migration's
    rendering was pinned. Deleting a7c's LOCK TABLE line, or its lock_timeout preamble,
    regressed silently.

    The step order is the exact inverse of the upgrade (which sets the timeout, creates
    the system_id index, creates the location_id index, then widens): narrow first, then
    drop the indexes in reverse creation order. Pinned so a reordering has to be
    deliberate.
    """
    import io
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    buffer = io.StringIO()
    cfg = Config(
        str(Path(__file__).resolve().parents[2] / "alembic.ini"),
        output_buffer=buffer,
    )
    command.downgrade(cfg, "a7c44d19e582:f2a91c3b7e04", sql=True)
    rendered = buffer.getvalue()

    begin = rendered.index("BEGIN;")
    timeout = rendered.index("SET lock_timeout")
    lock = rendered.index("LOCK TABLE contracts IN ACCESS EXCLUSIVE MODE")
    guard = rendered.index("cannot narrow issuer columns to int32")
    narrow = rendered.index("ALTER COLUMN issuer_corporation_id TYPE INTEGER")
    drop_location = rendered.index("DROP INDEX ix_contracts_start_location_id")
    drop_system = rendered.index("DROP INDEX ix_contracts_start_location_system_id")
    commit = rendered.index("COMMIT")

    assert begin < timeout < lock < guard < narrow < drop_location < drop_system < commit
    # Both columns narrow in ONE statement: a width change rewrites the table, so two
    # ALTERs would rewrite it twice under the same exclusive lock.
    assert rendered.count("ALTER TABLE contracts ALTER COLUMN") == 1


def test_downgrade_refuses_while_an_issuer_id_exceeds_int32(blank_migrated_sync_connection):
    """The issuer-narrowing downgrade must fail with a stated reason once CCP has
    allocated beyond int32 — not with an incidental out-of-range error, and for
    EITHER column (dropping one arm of the guard must fail one variant). Same
    emitted-SQL guard shape as the price migration; TEST-23: arrangement,
    assertion, and restoration all inside one cleanup scope, so a regression in
    the tested code still leaves the session fixture exactly as found."""
    from pathlib import Path

    import pytest
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    conn = blank_migrated_sync_connection
    cfg = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    cfg.attributes["connection"] = conn

    for column in ("issuer_id", "issuer_corporation_id"):
        try:
            conn.execute(
                text(
                    f"""
                    INSERT INTO contracts
                        (contract_id, collateral, status, type, issuer_id,
                         issuer_corporation_id, for_corporation, date_issued,
                         date_expired, item_processing_status, is_ship_contract)
                    VALUES
                        (990002, 0, 'outstanding', 'item_exchange',
                         {'3000000000' if column == 'issuer_id' else '1'},
                         {'3000000000' if column == 'issuer_corporation_id' else '1'},
                         FALSE, '2026-07-01T00:00:00Z', '2026-12-31T00:00:00Z',
                         'PENDING_ITEMS', FALSE)
                    """
                )
            )
            conn.commit()
            with pytest.raises(DBAPIError, match="cannot narrow issuer columns to int32"):
                command.downgrade(cfg, "f2a91c3b7e04")
        finally:
            conn.rollback()
            conn.execute(text("DELETE FROM contracts WHERE contract_id = 990002"))
            conn.commit()
            command.upgrade(cfg, "head")
            conn.commit()


def test_clean_downgrade_restores_int32_issuer_columns(blank_migrated_sync_connection):
    """With no oversized ids the downgrade must actually narrow AND drop both indexes
    it created — the guard test alone stays green if either step is dropped.

    The index half was previously caught only by accident: a retained index makes the
    `finally` re-upgrade fail on a duplicate name, so the regression surfaced as a
    teardown error naming neither the migration step nor the index, in whichever test
    happened to run the restore. Read from pg_indexes it is a stated assertion instead.

    Their PRESENCE is asserted first: an empty result from a query that never could
    have matched is not evidence of absence (TEST-15), and these index names are
    exactly the sort of string a rename would quietly invalidate. Head restored in
    `finally` because the fixture is session-scoped (TEST-23).
    """
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import text

    conn = blank_migrated_sync_connection
    cfg = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    cfg.attributes["connection"] = conn

    location_indexes = {
        "ix_contracts_start_location_id",
        "ix_contracts_start_location_system_id",
    }

    def contract_indexes() -> set[str]:
        """EVERY index on contracts, not just the two by name.

        A probe that asks only about the two names reads empty when the downgrade
        RENAMES them instead of dropping them, so the schema is wrong and the
        assertion agrees with it. Comparing whole sets makes a surviving index visible
        under any name it might have taken.
        """
        return set(
            conn.execute(
                text("SELECT indexname FROM pg_indexes WHERE tablename = 'contracts'")
            ).scalars()
        )

    at_head = contract_indexes()
    assert location_indexes <= at_head, (
        "precondition: the instrument must be able to see these indexes at head"
    )

    try:
        command.downgrade(cfg, "f2a91c3b7e04")
        conn.commit()

        types = dict(
            conn.execute(
                text(
                    "SELECT column_name, data_type FROM information_schema.columns "
                    "WHERE table_name = 'contracts' "
                    "AND column_name IN ('issuer_id', 'issuer_corporation_id')"
                )
            ).all()
        )
        assert types == {"issuer_id": "integer", "issuer_corporation_id": "integer"}
        assert contract_indexes() == at_head - location_indexes
    finally:
        # The downgrade is INSIDE the try so a failure in it still reaches this
        # restoration, and the rollback precedes the upgrade so an aborted
        # transaction — which a failed assertion above can leave open — cannot turn
        # the restore into a second failure. The fixture is session-scoped (TEST-23):
        # one database and one connection shared by every later consumer, so leaving
        # it unrestored breaks tests that never touched migrations.
        conn.rollback()
        command.upgrade(cfg, "head")
        conn.commit()


def test_item_fetch_retry_migration_makes_every_stored_contract_due_now(
    blank_migrated_sync_connection,
):
    """A contract stored before the upgrade must come out of it with no attempts and no
    waiting time: anything else would hold its items back for a failure that never happened.

    The insert after the upgrade names neither column, as the release before this one does.
    It must still succeed, because that release keeps running until the deploy finishes and
    is what a rollback returns to. Session-scoped fixture: undone in `finally` (TEST-23).
    """
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import text

    conn = blank_migrated_sync_connection
    cfg = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    cfg.attributes["connection"] = conn
    migration = next(
        script
        for script in ScriptDirectory.from_config(cfg).walk_revisions()
        if script.path.endswith("_contracts_item_fetch_retry.py")
    )

    def insert_contract(contract_id: int) -> None:
        conn.execute(
            text(
                """
                INSERT INTO contracts
                    (contract_id, collateral, status, type, issuer_id,
                     issuer_corporation_id, for_corporation, date_issued, date_expired,
                     item_processing_status, is_ship_contract)
                VALUES
                    (:contract_id, 0, 'outstanding', 'item_exchange', 1, 1, FALSE,
                     '2026-07-01T00:00:00Z', '2026-12-31T00:00:00Z', 'PENDING_ITEMS',
                     FALSE)
                """
            ),
            {"contract_id": contract_id},
        )
        conn.commit()

    def retry_columns() -> dict[str, tuple]:
        """Name to (type, nullable), for whichever of the two columns exist."""
        rows = conn.execute(
            text(
                "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
                "WHERE table_name = 'contracts' "
                "AND column_name IN ('item_fetch_attempts', 'next_item_fetch_at')"
            )
        )
        return {name: (kind, nullable) for name, kind, nullable in rows}

    added = {
        "item_fetch_attempts": ("integer", "NO"),
        "next_item_fetch_at": ("timestamp with time zone", "YES"),
    }
    assert retry_columns() == added
    try:
        command.downgrade(cfg, migration.down_revision)
        conn.commit()
        assert retry_columns() == {}
        insert_contract(990010)

        command.upgrade(cfg, "head")
        conn.commit()
        insert_contract(990011)
        assert retry_columns() == added
        assert conn.execute(
            text(
                "SELECT contract_id, item_fetch_attempts, next_item_fetch_at "
                "FROM contracts ORDER BY contract_id"
            )
        ).all() == [(990010, 0, None), (990011, 0, None)]
    finally:
        conn.rollback()
        command.upgrade(cfg, "head")
        conn.execute(text("DELETE FROM contracts WHERE contract_id IN (990010, 990011)"))
        conn.commit()


def test_discord_delivery_migration_round_trips_and_leaves_existing_alerts_unqueued(
    blank_migrated_sync_connection,
):
    """A notification written before the upgrade must come out of it unqueued: a NULL
    discord_state is what stops a new webhook from being flooded with old alerts.

    The CHECK constraints are probed here as well as on the models, because Alembic's
    metadata comparison ignores CHECKs and so cannot notice one missing from the migration.
    Session-scoped fixture: everything is undone in `finally` (TEST-23).
    """
    from pathlib import Path

    import pytest
    from alembic import command
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError

    conn = blank_migrated_sync_connection
    cfg = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    cfg.attributes["connection"] = conn
    scripts = ScriptDirectory.from_config(cfg)
    migration = next(
        s for s in scripts.walk_revisions() if s.path.endswith("_discord_alert_delivery.py")
    )

    def table_exists() -> bool:
        return conn.execute(text("SELECT to_regclass('discord_webhooks')")).scalar() is not None

    def discord_columns() -> set[str]:
        return set(
            conn.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'notifications' AND column_name LIKE 'discord%'"
                )
            ).scalars()
        )

    added = {"discord_state", "discord_attempts", "discord_delivered_at"}
    assert table_exists() and discord_columns() == added
    try:
        command.downgrade(cfg, migration.down_revision)
        assert not table_exists() and discord_columns() == set()

        user_id = conn.execute(
            text(
                "INSERT INTO users (character_id, character_name, owner_hash) "
                "VALUES (990003, 'Pilot', 'OWN') RETURNING id"
            )
        ).scalar_one()
        conn.execute(
            text(
                "INSERT INTO notifications (user_id, type, message) "
                "VALUES (:user_id, 'watchlist_match', 'written before the upgrade')"
            ),
            {"user_id": user_id},
        )
        conn.commit()

        command.upgrade(cfg, "head")
        conn.commit()
        assert conn.execute(
            text("SELECT discord_state, discord_attempts, discord_delivered_at FROM notifications")
        ).all() == [(None, 0, None)]

        refused = {
            "ck_notifications_discord_state": "UPDATE notifications SET discord_state = 'sent'",
            "ck_discord_webhooks_status": (
                "INSERT INTO discord_webhooks "
                "(user_id, credential_ciphertext, id_hint, owner_hash, status) "
                f"VALUES ({user_id}, 'c', '0001', 'OWN', 'paused')"
            ),
            "ck_discord_webhooks_disabled_reason": (
                "INSERT INTO discord_webhooks "
                "(user_id, credential_ciphertext, id_hint, owner_hash, disabled_reason) "
                f"VALUES ({user_id}, 'c', '0001', 'OWN', 'unavailable')"
            ),
        }
        for constraint, statement in refused.items():
            with pytest.raises(IntegrityError, match=constraint):
                conn.execute(text(statement))
            conn.rollback()

        assert conn.execute(
            text("SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_notifications_discord_pending'")
        ).scalar_one().endswith("WHERE ((discord_state)::text = 'pending'::text)")
    finally:
        conn.rollback()
        command.upgrade(cfg, "head")
        conn.execute(text("DELETE FROM users WHERE character_id = 990003"))
        conn.commit()


def test_downgrading_past_courier_jump_counts_removes_only_those_columns(
    blank_migrated_sync_connection,
):
    """The counts are derived data that ingestion rebuilds, so their downgrade drops them
    without a refusal guard. Whole column sets are compared, so a column left behind under
    another name is visible, and presence at head is asserted first (TEST-15). Head is
    restored in `finally` because the fixture is session-scoped (TEST-23)."""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import text

    conn = blank_migrated_sync_connection
    cfg = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    cfg.attributes["connection"] = conn
    jump_columns = {"shortest_jumps", "high_sec_jumps"}
    migration = next(
        s
        for s in ScriptDirectory.from_config(cfg).walk_revisions()
        if s.path.endswith("_courier_jump_counts.py")
    )

    def contract_columns() -> set[str]:
        return set(
            conn.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'contracts'"
                )
            ).scalars()
        )

    at_head = contract_columns()
    assert jump_columns <= at_head

    try:
        command.downgrade(cfg, migration.down_revision)
        conn.commit()
        assert contract_columns() == at_head - jump_columns
    finally:
        conn.rollback()
        command.upgrade(cfg, "head")
        conn.commit()
