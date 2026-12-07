"""The watched-folders migrations build what the models declare, and they can be undone.

Two migrations: the first adds the three tables, the second lets a folder link its files instead
of copying them (`storage_mode`, `media_files.linked_path`, an optional `s3_key_raw`).

Run on the test database inside the test's transaction (Postgres DDL is transactional), so the
tables are back after each test.
"""
import importlib.util
import pathlib

import pytest
import sqlalchemy as sa
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

import apps.api.models  # noqa: F401  (puts every table on Base.metadata)
from apps.api.database import Base
from apps.api.models.asset import AssetVersion, FileType, MediaFile, ProcessingStatus

TABLES = ("watched_folders", "watched_folder_files", "project_media_scopes")
# What the second migration changes on a table that is not one of ours.
LINK_COLUMNS = ("linked_path", "s3_key_raw")
VERSIONS = pathlib.Path(__file__).resolve().parents[1] / "alembic" / "versions"


def _load(filename, name):
    spec = importlib.util.spec_from_file_location(name, VERSIONS / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_migration():
    return _load("4be1d2a7c093_add_watched_folders.py", "add_watched_folders")


def _load_link_migration():
    return _load("5d2e8b6f1a47_link_watched_files_without_copying.py", "link_watched_files")


def _run(db, step):
    with Operations.context(MigrationContext.configure(db.connection())):
        step()


def _tables(db):
    return {name for name in sa.inspect(db.connection()).get_table_names() if name in TABLES}


def _indexes(db):
    rows = db.execute(sa.text(
        "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema() AND tablename = ANY(:t)"
    ), {"t": list(TABLES)})
    return {row[0] for row in rows}


def _checks(db, table):
    rows = db.execute(sa.text(
        "SELECT conname FROM pg_constraint WHERE contype = 'c' AND conrelid = CAST(:t AS regclass)"
    ), {"t": table})
    return {row[0] for row in rows}


def _differences_with_the_models(db):
    def ours(obj, name, type_, reflected, compare_to):
        if type_ == "table":
            return name in TABLES or name == "media_files"
        table = getattr(getattr(obj, "table", None), "name", None)
        if table == "media_files":
            return type_ == "column" and name in LINK_COLUMNS
        return table in TABLES

    context = MigrationContext.configure(db.connection(), opts={"include_object": ours})
    return compare_metadata(context, Base.metadata)


def _undo_both(db):
    _run(db, _load_link_migration().downgrade)
    _run(db, _load_migration().downgrade)


def test_the_migrations_build_the_tables_the_models_declare(real_db):
    _undo_both(real_db)
    assert _tables(real_db) == set()

    _run(real_db, _load_migration().upgrade)
    _run(real_db, _load_link_migration().upgrade)

    assert _tables(real_db) == set(TABLES)
    assert _differences_with_the_models(real_db) == []
    assert "ck_watched_folders_storage_mode" in _checks(real_db, "watched_folders")
    assert "ck_media_files_has_a_source" in _checks(real_db, "media_files")


def test_the_downgrades_leave_no_table_and_no_index_behind(real_db):
    assert _tables(real_db) == set(TABLES)
    assert _indexes(real_db)

    _undo_both(real_db)

    assert _tables(real_db) == set()
    assert _indexes(real_db) == set()
    assert "ck_media_files_has_a_source" not in _checks(real_db, "media_files")


def test_folders_that_exist_before_the_second_migration_keep_copying(real_db, seed):
    owner = seed.user()
    project = seed.project(owner)
    _run(real_db, _load_link_migration().downgrade)
    real_db.execute(sa.text(
        "INSERT INTO watched_folders (id, project_id, relative_path, enabled, include_subfolders, "
        "created_by, created_at) VALUES (gen_random_uuid(), :p, 'Clients/Acme', true, false, :u, now())"
    ), {"p": project.id, "u": owner.id})

    _run(real_db, _load_link_migration().upgrade)

    modes = real_db.execute(sa.text("SELECT storage_mode FROM watched_folders")).scalars().all()
    assert modes == ["copy"]
    default = real_db.execute(sa.text(
        "SELECT column_default FROM information_schema.columns "
        "WHERE table_name = 'watched_folders' AND column_name = 'storage_mode'"
    )).scalar()
    assert "link" in default


def _bare_version(seed, owner):
    """A version that has no media file yet."""
    asset = seed.asset(seed.project(owner), owner)
    version = AssetVersion(
        asset_id=asset.id, version_number=1, processing_status=ProcessingStatus.ready,
        created_by=owner.id,
    )
    seed.db.add(version)
    seed.db.flush()
    return version


def test_the_second_downgrade_refuses_to_lose_a_linked_file(real_db, seed):
    owner = seed.user()
    real_db.add(MediaFile(
        version_id=_bare_version(seed, owner).id, file_type=FileType.video,
        original_filename="clip.mp4", mime_type="video/mp4", file_size_bytes=10,
        s3_key_raw=None, linked_path="Clients/Acme/clip.mp4",
    ))
    real_db.flush()

    with pytest.raises(RuntimeError, match="linked to the media root"):
        _run(real_db, _load_link_migration().downgrade)


def test_a_media_file_needs_a_stored_original_or_a_link(real_db, seed):
    owner = seed.user()
    real_db.add(MediaFile(
        version_id=_bare_version(seed, owner).id, file_type=FileType.video,
        original_filename="clip.mp4", mime_type="video/mp4", file_size_bytes=10,
        s3_key_raw=None, linked_path=None,
    ))

    with pytest.raises(sa.exc.IntegrityError, match="ck_media_files_has_a_source"):
        real_db.flush()


def test_there_is_one_head_and_the_chain_reaches_the_watched_folders_migration():
    config = Config()
    config.set_main_option("script_location", str(VERSIONS.parent))
    script = ScriptDirectory.from_config(config)

    assert script.get_heads() == ["5d2e8b6f1a47"]
    assert script.get_revision("5d2e8b6f1a47").down_revision == "4be1d2a7c093"
