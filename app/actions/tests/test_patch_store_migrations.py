"""The migration runner: it builds the store from nothing, is safe to run
again and in parallel, and never goes backwards."""
import asyncio
import multiprocessing
import pathlib
from concurrent.futures import ProcessPoolExecutor

import shutil

import psycopg
import pytest
from alembic import command
from alembic.script import ScriptDirectory

from app.actions.patches_store import db, migrate, store

from .patch_store_fixtures import DATASET, make_patch

TABLES = {
    "aoi", "watched_tile", "aoi_tile", "patch", "patch_pixel", "patch_change_head",
    "patch_change", "aoi_patch", "delivery", "delivery_cursor", "alembic_version",
}


async def _tables(url):
    async with db.connect(url) as conn:
        cur = await conn.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'gnw_patches'")
        return {row[0] for row in await cur.fetchall()}


def test_revisions_form_one_line_numbered_in_order():
    scripts = ScriptDirectory.from_config(migrate._config())
    assert len(scripts.get_heads()) == 1
    revisions = [s.revision for s in scripts.walk_revisions()][::-1]
    assert revisions == [f"{n:04d}" for n in range(1, len(revisions) + 1)]
    assert migrate.head() == revisions[-1]


@pytest.mark.asyncio
async def test_upgrade_builds_the_store_from_an_empty_database(empty_db_url):
    assert migrate.current(empty_db_url) is None

    migrate.upgrade(empty_db_url)

    assert migrate.current(empty_db_url) == migrate.head()
    assert await _tables(empty_db_url) == TABLES
    # Spec P2-3 names these two columns.
    async with db.connect(empty_db_url) as conn:
        cur = await conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'gnw_patches' AND table_name = 'patch'")
        assert {"driver_source", "driver_coverage"} <= {row[0] for row in await cur.fetchall()}


@pytest.mark.asyncio
async def test_upgrade_again_changes_nothing_and_keeps_the_data(store_url):
    async with db.connect(store_url) as conn:
        patch = await store.insert_patch(conn, make_patch())
        await store.append_change(conn, DATASET, patch.patch_id, 1, ["created"])
        await conn.commit()

    migrate.upgrade(store_url)

    assert migrate.current(store_url) == migrate.head()
    async with db.connect(store_url) as conn:
        assert await store.get_patch(conn, patch.patch_id) == patch
        assert await store.feed_head(conn, DATASET) == 1


@pytest.mark.asyncio
async def test_simultaneous_upgrades_both_succeed(empty_db_url):
    # Separate processes, as separate deploys would be: Alembic keeps its
    # running context in a module global, so threads cannot share it.
    loop = asyncio.get_running_loop()
    spawn = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(max_workers=3, mp_context=spawn) as pool:
        await asyncio.gather(*(
            loop.run_in_executor(pool, migrate.upgrade, empty_db_url) for _ in range(3)))

    assert migrate.current(empty_db_url) == migrate.head()
    assert await _tables(empty_db_url) == TABLES


@pytest.mark.asyncio
async def test_migrations_do_not_go_backwards(store_url):
    config = migrate._config()
    with migrate._connection(store_url) as connection:
        config.attributes["connection"] = connection
        with pytest.raises(NotImplementedError):
            command.downgrade(config, "base")

    assert migrate.current(store_url) == migrate.head()
    assert await _tables(store_url) == TABLES


@pytest.fixture
def scratch_migrations(tmp_path, mocker):
    """A copy of the migrations to add revisions to, so a test leaves no file
    in the real versions folder."""
    copy = tmp_path / "migrations"
    shutil.copytree(migrate.MIGRATIONS_DIR, copy)
    mocker.patch.object(migrate, "MIGRATIONS_DIR", copy)
    return copy


def _write_revision(migrations, body):
    path = pathlib.Path(migrate.new_revision("next"))
    text = path.read_text()
    start = text.index("def upgrade()")
    end = text.index("def downgrade()")
    path.write_text(text[:start] + "def upgrade() -> None:\n" + body + "\n\n" + text[end:])


@pytest.mark.asyncio
async def test_a_revision_that_fails_part_way_leaves_nothing_behind(store_url, scratch_migrations):
    _write_revision(scratch_migrations, (
        '    run_sql("CREATE TABLE gnw_patches.half_done (id int)")\n'
        '    raise RuntimeError("second half failed")'
    ))

    with pytest.raises(RuntimeError, match="second half failed"):
        migrate.upgrade(store_url)

    assert migrate.current(store_url) == "0001"
    assert await _tables(store_url) == TABLES
    # The failed run let go of the migration lock.
    async with db.connect(store_url) as conn:
        cur = await conn.execute("SELECT pg_try_advisory_lock(%s)", (migrate.LOCK_KEY,))
        assert (await cur.fetchone())[0] is True


@pytest.mark.asyncio
async def test_a_revision_nobody_filled_in_is_not_recorded(store_url, scratch_migrations):
    migrate.new_revision("forgotten")

    with pytest.raises(ValueError, match="no SQL"):
        migrate.upgrade(store_url)

    assert migrate.current(store_url) == "0001"


@pytest.mark.asyncio
async def test_revision_sql_runs_as_written(store_url, scratch_migrations):
    # A colon followed by a word would be a bind parameter to op.execute.
    _write_revision(scratch_migrations, (
        "    run_sql(\"\"\"CREATE TABLE gnw_patches.opening (at time DEFAULT '12:30');\n"
        "    COMMENT ON TABLE gnw_patches.opening IS 'ratio 1:many';\"\"\")"
    ))

    migrate.upgrade(store_url)

    assert migrate.current(store_url) == "0002"
    assert "opening" in await _tables(store_url)


@pytest.mark.asyncio
async def test_a_migration_blocked_by_a_table_lock_fails_instead_of_queueing(
    store_url, scratch_migrations, mocker
):
    mocker.patch("app.settings.GNW_PATCHES_DB_MIGRATION_LOCK_TIMEOUT", 1)
    _write_revision(
        scratch_migrations, '    run_sql("ALTER TABLE gnw_patches.aoi ADD COLUMN note text")')

    async with db.connect(store_url) as busy:
        await busy.execute("SELECT count(*) FROM gnw_patches.aoi")   # open transaction
        with pytest.raises(psycopg.errors.LockNotAvailable):
            await asyncio.get_running_loop().run_in_executor(None, migrate.upgrade, store_url)

    assert migrate.current(store_url) == "0001"


@pytest.mark.asyncio
async def test_an_upgrade_waits_for_one_already_running(empty_db_url):
    spawn = multiprocessing.get_context("spawn")
    async with db.connect(empty_db_url) as running:
        # Stand in for a run in progress by holding its lock.
        await running.execute("SELECT pg_advisory_lock(%s)", (migrate.LOCK_KEY,))
        await running.commit()
        with ProcessPoolExecutor(max_workers=1, mp_context=spawn) as pool:
            waiting = asyncio.get_running_loop().run_in_executor(
                pool, migrate.upgrade, empty_db_url)
            await asyncio.sleep(2)
            assert not waiting.done()
            assert await _tables(empty_db_url) == set()

            await running.execute("SELECT pg_advisory_unlock(%s)", (migrate.LOCK_KEY,))
            await running.commit()
            await asyncio.wait_for(waiting, timeout=30)

    assert migrate.current(empty_db_url) == migrate.head()


@pytest.mark.asyncio
async def test_the_command_upgrades_by_default_and_reports_failure(empty_db_url, mocker, capsys):
    mocker.patch.object(migrate, "conninfo_from_settings", return_value=empty_db_url)

    assert migrate.main([]) == 0
    assert f"None -> {migrate.head()}" in capsys.readouterr().out
    assert migrate.main(["current"]) == 0
    assert f"database: {migrate.head()}" in capsys.readouterr().out

    # A failure is an exception, so the process exits non-zero and the job fails.
    mocker.patch.object(migrate, "upgrade", side_effect=RuntimeError("no database"))
    with pytest.raises(RuntimeError):
        migrate.main([])


def test_new_revision_follows_the_head(scratch_migrations):
    copy = scratch_migrations
    following = f"{int(migrate.head()) + 1:04d}"

    path = migrate.new_revision("Add a thing")

    assert path == str(copy / "versions" / f"{following}_add_a_thing.py")
    assert migrate.head() == following
    assert "forward-only" in (copy / "versions" / f"{following}_add_a_thing.py").read_text()


def test_upgrade_needs_a_configured_store(mocker):
    mocker.patch("app.settings.GNW_PATCHES_DB_HOST", None)
    with pytest.raises(db.PatchStoreNotConfigured):
        migrate.upgrade()
