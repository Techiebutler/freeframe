"""The watched-folder importer, against a real Postgres and an in-memory object store.

The importer opens a short session of its own for every step, so the tests hand it a factory
whose sessions join the test's transaction through savepoints: what a step commits is seen by
the next one, and all of it is rolled back with the test. Storage is replaced by `Store`, and
the transcode dispatch by a list.
"""
import hashlib
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from botocore.exceptions import ClientError
from sqlalchemy.orm import Session

from apps.api.config import settings
from apps.api.models.asset import Asset, AssetVersion, MediaFile, ProcessingStatus
from apps.api.models.media_source import (
    ProjectMediaScope, StorageMode, WatchedFileStatus, WatchedFolder, WatchedFolderFile,
)
from apps.api.models.project import ProjectMember, ProjectRole
from apps.api.services import media_import as importer
from apps.api.services import media_source as source
from apps.api.services import s3_service
from apps.api.tasks import cleanup_tasks


class Crash(BaseException):
    """The worker dies here: nothing in the importer may catch it."""


class Store:
    """The multipart calls of `s3_service`, kept in memory."""

    def __init__(self):
        self.uploads = {}
        self.objects = {}
        self.aborted = []
        self.sent = []
        self.before_part = None
        self.part_error = None

    @staticmethod
    def etag(body):
        return '"%s"' % hashlib.md5(body).hexdigest()

    def create_multipart_upload(self, key, mime):
        upload_id = "up-" + uuid.uuid4().hex[:8]
        self.uploads[upload_id] = {"key": key, "mime": mime, "parts": {}}
        return upload_id

    def upload_part(self, key, upload_id, number, body):
        if self.before_part is not None:
            self.before_part(number)
        if self.part_error is not None:
            raise self.part_error
        self.uploads[upload_id]["parts"][number] = bytes(body)
        self.sent.append((upload_id, number))
        return self.etag(body)

    def list_upload_parts(self, key, upload_id):
        upload = self.uploads.get(upload_id)
        if upload is None:
            raise s3_service.MultipartUploadGone(key)
        return [
            {"PartNumber": n, "ETag": self.etag(b), "Size": len(b)}
            for n, b in sorted(upload["parts"].items())
        ]

    def complete_multipart_upload(self, key, upload_id, parts):
        upload = self.uploads.pop(upload_id, None)
        if upload is None:
            raise ClientError({"Error": {"Code": "NoSuchUpload"}}, "CompleteMultipartUpload")
        self.objects[key] = b"".join(upload["parts"][p["PartNumber"]] for p in parts)

    def abort_multipart_upload(self, key, upload_id):
        self.uploads.pop(upload_id, None)
        self.aborted.append((key, upload_id))

    def head_object_size(self, key):
        data = self.objects.get(key)
        return None if data is None else len(data)

    def put_object(self, key, body, **_options):
        self.objects[key] = bytes(body)

    def delete_object(self, key):
        self.objects.pop(key, None)

    def list_keys(self, prefix, client=None):
        return [(key, None, len(data)) for key, data in sorted(self.objects.items()) if key.startswith(prefix)]

    def delete_keys(self, keys):
        for key in keys:
            self.objects.pop(key, None)
        return []


@pytest.fixture
def store(monkeypatch):
    fake = Store()
    for name in (
        "create_multipart_upload", "upload_part", "list_upload_parts",
        "complete_multipart_upload", "abort_multipart_upload", "head_object_size",
        "put_object", "delete_object", "list_keys", "delete_keys",
    ):
        monkeypatch.setattr(s3_service, name, getattr(fake, name))
    monkeypatch.setattr(cleanup_tasks, "abort_multipart_upload", fake.abort_multipart_upload)
    monkeypatch.setattr(cleanup_tasks, "delete_object", lambda key: fake.objects.pop(key, None))
    monkeypatch.setattr(cleanup_tasks, "delete_prefix", lambda prefix: None)
    return fake


@pytest.fixture
def root(tmp_path, monkeypatch):
    """A media root where every file counts as stable at once and a folder is always due."""
    media = tmp_path / "media"
    media.mkdir()
    monkeypatch.setattr(settings, "media_source_root", str(media))
    monkeypatch.setattr(settings, "media_import_enabled", True)
    monkeypatch.setattr(settings, "media_import_stable_seconds", 0)
    monkeypatch.setattr(settings, "media_import_scan_interval_seconds", 0)
    return media


@pytest.fixture
def factory(real_db):
    conn = real_db.get_bind()
    return lambda: Session(bind=conn, join_transaction_mode="create_savepoint")


@pytest.fixture
def run(factory, store):
    """Run one pass the way the task does, with the transcode dispatch and the "ready"
    announcement of a linked file recorded."""
    dispatched = []
    announced = []

    def go(**kwargs):
        kwargs.setdefault("dispatch", lambda asset_id, version_id: dispatched.append((asset_id, version_id)))
        kwargs.setdefault(
            "announce", lambda project_id, asset_id, version_id: announced.append((project_id, asset_id, version_id)),
        )
        return importer.run_pass(factory, **kwargs)

    go.dispatched = dispatched
    go.announced = announced
    return go


@pytest.fixture
def world(seed):
    owner = seed.user(name="Olive Owner")
    project = seed.project(owner)
    return owner, project


def put(root, rel, data=None, size=300, mtime=None):
    """Write a file under the media root and return its bytes."""
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    body = data if data is not None else os.urandom(size)
    path.write_bytes(body)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return body


def watch(db, project, owner, path, *, recursive=False, enabled=True, mode=StorageMode.copy):
    folder = WatchedFolder(
        project_id=project.id, relative_path=path, include_subfolders=recursive,
        enabled=enabled, storage_mode=mode, created_by=owner.id,
    )
    db.add(folder)
    db.flush()
    return folder


def rows(db, project=None):
    db.expire_all()
    query = db.query(WatchedFolderFile).order_by(WatchedFolderFile.relative_path)
    if project is not None:
        query = query.filter(WatchedFolderFile.project_id == project.id)
    return query.all()


def assets_of(db, project):
    db.expire_all()
    return db.query(Asset).filter(Asset.project_id == project.id).order_by(Asset.name).all()


def versions_of(db, project):
    db.expire_all()
    return (
        db.query(AssetVersion).join(Asset, Asset.id == AssetVersion.asset_id)
        .filter(Asset.project_id == project.id).all()
    )


def one_row(db, project):
    found = rows(db, project)
    assert len(found) == 1, [(r.relative_path, r.status) for r in found]
    return found[0]


def small_parts(monkeypatch, size=1024):
    monkeypatch.setattr(importer, "choose_part_size", lambda db, file_size: (size, None))


def crash(*_args):
    raise Crash()


def crash_at(store, number):
    """Make the worker die when it is about to send part `number`."""
    def hook(sending):
        if sending == number:
            store.before_part = None
            raise Crash()
    store.before_part = hook


def long_ago():
    return datetime.now(timezone.utc) - timedelta(days=1)


# ── The first import ─────────────────────────────────────────────────────────

def test_a_video_already_in_the_folder_is_imported(real_db, world, root, run, store):
    owner, project = world
    body = put(root, "Clients/Acme/Exports/Final cut v2.mp4", size=700)
    watch(real_db, project, owner, "Clients/Acme/Exports")

    stats = run()

    assert (stats.queued, stats.imported, stats.failed) == (1, 1, 0)
    [asset] = assets_of(real_db, project)
    assert asset.name == "Final cut v2"
    assert asset.created_by == owner.id
    [version] = versions_of(real_db, project)
    assert version.processing_status == ProcessingStatus.processing
    media = real_db.query(MediaFile).filter(MediaFile.version_id == version.id).one()
    assert media.original_filename == "Final cut v2.mp4"
    assert media.mime_type == "video/mp4"
    assert media.file_size_bytes == 700
    assert media.s3_key_raw == f"raw/{project.id}/{asset.id}/{version.id}/original.mp4"
    assert store.objects[media.s3_key_raw] == body
    row = one_row(real_db, project)
    assert (row.status, row.asset_id, row.version_id) == (WatchedFileStatus.imported, asset.id, version.id)
    assert row.imported_at is not None and row.fingerprint
    assert run.dispatched == [(asset.id, version.id)]


def test_the_source_file_is_left_where_it_is(real_db, world, root, run):
    owner, project = world
    body = put(root, "in/a.mov", size=500, mtime=1_700_000_000)
    watch(real_db, project, owner, "in")

    run()

    path = root / "in" / "a.mov"
    assert path.read_bytes() == body
    assert int(path.stat().st_mtime) == 1_700_000_000


def test_a_second_pass_imports_nothing_again(real_db, world, root, run, store):
    owner, project = world
    put(root, "in/a.mp4")
    watch(real_db, project, owner, "in")
    run()

    stats = run()

    assert (stats.queued, stats.imported) == (0, 0)
    assert len(assets_of(real_db, project)) == 1
    assert len(run.dispatched) == 1
    assert len(store.objects) == 1


def test_a_file_arriving_later_is_picked_up(real_db, world, root, run):
    owner, project = world
    watch(real_db, project, owner, "in")
    (root / "in").mkdir()
    assert run().imported == 0

    put(root, "in/new.webm")

    assert run().imported == 1
    assert [a.name for a in assets_of(real_db, project)] == ["new"]


def test_a_large_file_goes_to_storage_in_parts(real_db, world, root, run, store, monkeypatch):
    owner, project = world
    small_parts(monkeypatch, 1024)
    body = put(root, "in/big.mp4", size=3500)
    watch(real_db, project, owner, "in")

    run()

    [version] = versions_of(real_db, project)
    assert version.chunk_size_bytes == 1024
    assert [n for _, n in store.sent] == [1, 2, 3, 4]
    [key] = store.objects
    assert store.objects[key] == body


def test_only_videos_are_imported_and_temporary_names_are_ignored(real_db, world, root, run):
    owner, project = world
    for name in (
        "clip.mp4.part", "clip.part.mp4", "clip.tmp.mov", ".hidden.mp4", "~lock.mp4", "notes.txt",
        "photo.jpg", "audio.wav", "movie.mp4.crdownload",
    ):
        put(root, f"in/{name}")
    put(root, "in/@eaDir/thumb.mp4")
    put(root, "in/#recycle/old.mp4")
    put(root, "in/real.MP4")
    watch(real_db, project, owner, "in", recursive=True)

    run()

    assert [r.relative_path for r in rows(real_db, project)] == ["in/real.MP4"]
    assert [a.name for a in assets_of(real_db, project)] == ["real"]


def test_an_empty_file_is_not_imported(real_db, world, root, run):
    owner, project = world
    put(root, "in/empty.mp4", data=b"")
    watch(real_db, project, owner, "in")

    run()

    assert rows(real_db, project) == []


def test_subfolders_are_only_watched_when_asked(real_db, world, root, run):
    owner, project = world
    put(root, "in/top.mp4")
    put(root, "in/deeper/down.mp4")
    put(root, "in/deeper/still/further.mp4")
    folder = watch(real_db, project, owner, "in")

    run()
    assert [r.relative_path for r in rows(real_db, project)] == ["in/top.mp4"]

    folder.include_subfolders = True
    real_db.flush()
    run()
    assert [r.relative_path for r in rows(real_db, project)] == [
        "in/deeper/down.mp4", "in/deeper/still/further.mp4", "in/top.mp4",
    ]
    assert all(r.status == WatchedFileStatus.imported for r in rows(real_db, project))


def test_the_asset_is_named_like_a_web_upload_names_it(real_db, world, root, run):
    owner, project = world
    put(root, "in/Scene 2.5.final.mov")
    put(root, "in/Cafe\u0301.mp4")
    watch(real_db, project, owner, "in")

    run()

    assert [a.name for a in assets_of(real_db, project)] == ["Café", "Scene 2.5.final"]


@pytest.mark.parametrize("path,name", [
    ("a/clip.mp4", "clip"),
    ("a/two.dots.mkv", "two.dots"),
    ("a/" + "x" * 300 + ".mp4", "x" * 255),
])
def test_asset_names(path, name):
    assert importer._asset_name(path) == name


# ── Several folders, several projects ────────────────────────────────────────

def test_two_folders_of_a_project_feed_the_project(real_db, world, root, run):
    owner, project = world
    put(root, "Clients/Acme/Exports/one.mp4")
    put(root, "Clients/Acme/Validations/two.mp4")
    watch(real_db, project, owner, "Clients/Acme/Exports")
    watch(real_db, project, owner, "Clients/Acme/Validations")

    stats = run()

    assert stats.imported == 2
    assert [a.name for a in assets_of(real_db, project)] == ["one", "two"]


def test_a_folder_watched_by_two_projects_is_imported_into_each(real_db, seed, world, root, run, store):
    owner, project = world
    other_owner = seed.user(name="Other")
    other = seed.project(other_owner)
    put(root, "shared/clip.mp4", size=400)
    watch(real_db, project, owner, "shared")
    watch(real_db, other, other_owner, "shared")

    stats = run()

    assert stats.imported == 2
    assert [a.name for a in assets_of(real_db, project)] == ["clip"]
    assert [a.name for a in assets_of(real_db, other)] == ["clip"]
    assert len(store.objects) == 2
    assert {r.project_id for r in rows(real_db)} >= {project.id, other.id}
    assert {a.created_by for a in assets_of(real_db, project) + assets_of(real_db, other)} == {
        owner.id, other_owner.id,
    }


def test_the_same_folder_in_another_project_does_not_block_or_repeat(real_db, seed, world, root, run):
    owner, project = world
    other_owner = seed.user()
    other = seed.project(other_owner)
    put(root, "shared/clip.mp4")
    watch(real_db, project, owner, "shared")
    run()
    watch(real_db, other, other_owner, "shared")

    assert run().imported == 1
    assert run().imported == 0
    assert len(assets_of(real_db, project)) == len(assets_of(real_db, other)) == 1


# ── A copy that is still going ───────────────────────────────────────────────

def test_a_file_waits_until_its_size_and_date_have_been_stable(real_db, world, root, run, monkeypatch):
    owner, project = world
    monkeypatch.setattr(settings, "media_import_stable_seconds", 60)
    put(root, "in/copying.mp4", size=400)
    watch(real_db, project, owner, "in")

    stats = run()
    assert (stats.queued, stats.imported) == (1, 0)
    assert one_row(real_db, project).status == WatchedFileStatus.pending

    # Still being written: bigger at the next scan, so the wait starts over.
    with open(root / "in" / "copying.mp4", "ab") as handle:
        handle.write(os.urandom(100))
    row = one_row(real_db, project)
    row.stable_since = datetime.now(timezone.utc) - timedelta(minutes=5)
    real_db.flush()
    stats = run()
    assert (stats.changed, stats.imported) == (1, 0)
    row = one_row(real_db, project)
    assert row.status == WatchedFileStatus.pending and row.size_bytes == 500
    assert row.stable_since > datetime.now(timezone.utc) - timedelta(minutes=1)
    assert assets_of(real_db, project) == []

    # Quiet for long enough: imported.
    row.stable_since = datetime.now(timezone.utc) - timedelta(minutes=2)
    real_db.flush()
    assert run().imported == 1


def test_a_file_that_changes_just_before_it_is_sent_is_not_imported_yet(real_db, world, root, run, monkeypatch):
    owner, project = world
    put(root, "in/clip.mp4", size=400)
    watch(real_db, project, owner, "in")
    # The scan saw 400 bytes; by the time the file is opened it has grown.
    original = importer._select_candidate

    def grow_then_select(ctx):
        found = original(ctx)
        if found is not None:
            with open(root / "in" / "clip.mp4", "ab") as handle:
                handle.write(os.urandom(50))
        return found

    monkeypatch.setattr(importer, "_select_candidate", grow_then_select)

    stats = run()

    assert (stats.imported, stats.changed) == (0, 1)
    row = one_row(real_db, project)
    assert (row.status, row.size_bytes, row.attempts) == (WatchedFileStatus.pending, 450, 0)
    assert assets_of(real_db, project) == []


def test_a_file_that_changes_while_it_is_sent_starts_over(real_db, world, root, run, store, monkeypatch):
    owner, project = world
    small_parts(monkeypatch, 1024)
    put(root, "in/clip.mp4", size=3000)
    watch(real_db, project, owner, "in")

    def append_once(number):
        if number == 2:
            store.before_part = None
            with open(root / "in" / "clip.mp4", "ab") as handle:
                handle.write(os.urandom(500))

    store.before_part = append_once
    stats = run()

    assert (stats.imported, stats.changed) == (0, 1)
    # The half-sent upload was aborted and its version put in the trash.
    assert len(store.aborted) == 1
    [version] = versions_of(real_db, project)
    assert version.deleted_at is not None
    [asset] = assets_of(real_db, project)
    assert asset.deleted_at is not None
    row = one_row(real_db, project)
    assert (row.status, row.version_id, row.size_bytes) == (WatchedFileStatus.pending, None, 3500)

    final = (root / "in" / "clip.mp4").read_bytes()
    assert run().imported == 1
    live = [a for a in assets_of(real_db, project) if a.deleted_at is None]
    assert len(live) == 1
    [key] = [k for k in store.objects]
    assert store.objects[key] == final


@pytest.mark.parametrize("mode", StorageMode.ALL)
def test_a_replaced_file_adds_versions_to_its_existing_asset(
    real_db, world, root, run, store, tools, as_user, mode,
):
    owner, project = world
    original = put(root, "in/clip.mp4", size=400, mtime=1_700_000_000)
    watch(real_db, project, owner, "in", mode=mode)
    assert run().imported == 1
    [asset] = assets_of(real_db, project)
    [first] = versions_of(real_db, project)
    asset.name = "Renamed in FreeFrame"
    asset.description = "Keep this review"
    real_db.flush()
    client = as_user(owner)

    for number in (2, 3):
        # A new export need not change size; its content and date do.
        put(root, "in/clip.mp4", size=400, mtime=1_700_000_000 + number)
        stats = run()
        assert (stats.queued, stats.imported, stats.failed) == (1, 1, 0)
        versions = sorted(versions_of(real_db, project), key=lambda v: v.version_number)
        assert [v.version_number for v in versions] == list(range(1, number + 1))
        assert {v.asset_id for v in versions} == {asset.id}
        assert versions[0].id == first.id
        response = client.get(f"/assets/{asset.id}")
        assert response.status_code == 200
        assert response.json()["latest_version"]["version_number"] == number
        history = client.get(f"/assets/{asset.id}/versions")
        assert history.status_code == 200
        assert [v["version_number"] for v in history.json()] == list(range(number, 0, -1))
        assert run().imported == 0

    [kept] = assets_of(real_db, project)
    assert (kept.id, kept.name, kept.description) == (
        asset.id, "Renamed in FreeFrame", "Keep this review",
    )
    assert {r.asset_id for r in rows(real_db, project)} == {asset.id}
    assert [r.status for r in rows(real_db, project)] == [WatchedFileStatus.imported] * 3
    media = media_of(real_db, project)
    if mode == StorageMode.copy:
        old = next(m for m in media if m.version_id == first.id)
        assert store.objects[old.s3_key_raw] == original
        assert len(run.dispatched) == 3
    else:
        assert all(m.s3_key_raw is None for m in media)
        assert set(store.objects) == {m.s3_key_thumbnail for m in media}
        assert len(run.announced) == 3


@pytest.mark.parametrize("mode", StorageMode.ALL)
def test_new_names_and_other_source_folders_keep_their_own_assets(
    real_db, seed, world, root, run, tools, mode,
):
    owner, project = world
    other = seed.project(owner)
    for target in (project, other):
        watch(real_db, target, owner, "in", recursive=True, mode=mode)
    for path in ("in/clip.mp4", "in/clip.mov", "in/another.mp4", "in/sub/clip.mp4"):
        put(root, path, size=400)
    assert run().imported == 8
    original_assets = {p.id: {a.id for a in assets_of(real_db, p)} for p in (project, other)}

    put(root, "in/clip.mp4", size=450)
    assert run().imported == 2

    for target in (project, other):
        assert {a.id for a in assets_of(real_db, target)} == original_assets[target.id]
        assert len(original_assets[target.id]) == 4
        versions = versions_of(real_db, target)
        assert sorted(v.version_number for v in versions) == [1, 1, 1, 1, 2]
        replaced = [r for r in rows(real_db, target) if r.relative_path == "in/clip.mp4"]
        assert len({r.asset_id for r in replaced}) == 1


def test_touching_a_file_without_changing_it_does_not_import_it_again(real_db, world, root, run):
    owner, project = world
    put(root, "in/clip.mp4", size=400, mtime=1_700_000_000)
    watch(real_db, project, owner, "in")
    run()

    os.utime(root / "in" / "clip.mp4", (1_800_000_000, 1_800_000_000))
    stats = run()

    assert (stats.queued, stats.imported) == (1, 0)
    assert len(assets_of(real_db, project)) == 1
    row = one_row(real_db, project)
    assert row.status == WatchedFileStatus.imported
    assert row.mtime_ns == 1_800_000_000 * 1_000_000_000
    assert len(run.dispatched) == 1


# ── A restart in the middle ──────────────────────────────────────────────────

def test_a_restart_in_the_middle_of_an_import_resumes_the_same_version(real_db, world, root, run, store, monkeypatch):
    owner, project = world
    small_parts(monkeypatch, 1024)
    body = put(root, "in/clip.mp4", size=4000)
    watch(real_db, project, owner, "in")

    crash_at(store, 3)
    with pytest.raises(Crash):
        run()
    [version] = versions_of(real_db, project)
    row = one_row(real_db, project)
    assert version.processing_status == ProcessingStatus.uploading
    assert (row.status, row.version_id) == (WatchedFileStatus.importing, version.id)
    assert [n for _, n in store.sent] == [1, 2]

    stats = run()

    assert stats.imported == 1
    assert [n for _, n in store.sent] == [1, 2, 3, 4]
    assert len(assets_of(real_db, project)) == 1
    assert len(versions_of(real_db, project)) == 1
    assert versions_of(real_db, project)[0].id == version.id
    assert versions_of(real_db, project)[0].processing_status == ProcessingStatus.processing
    assert list(store.objects.values()) == [body]
    assert len(run.dispatched) == 1


def test_a_restart_right_after_the_version_was_created_creates_no_second_one(real_db, world, root, run, store, monkeypatch):
    owner, project = world
    put(root, "in/clip.mp4", size=500)
    watch(real_db, project, owner, "in")

    store.before_part = crash
    with pytest.raises(Crash):
        run()
    [first] = versions_of(real_db, project)

    store.before_part = None
    run()

    assert [v.id for v in versions_of(real_db, project)] == [first.id]
    assert len(assets_of(real_db, project)) == 1


def test_a_replacement_resumes_v2_and_keeps_the_original(real_db, world, root, run, store, monkeypatch):
    owner, project = world
    small_parts(monkeypatch)
    original = put(root, "in/clip.mp4", size=400)
    watch(real_db, project, owner, "in")
    run()
    [asset] = assets_of(real_db, project)

    replacement = put(root, "in/clip.mp4", size=4000)
    crash_at(store, 2)
    with pytest.raises(Crash):
        run()
    versions = sorted(versions_of(real_db, project), key=lambda v: v.version_number)
    assert [(v.asset_id, v.version_number) for v in versions] == [(asset.id, 1), (asset.id, 2)]
    second_id = versions[1].id

    assert run().imported == 1
    assert run().imported == 0
    assert {v.id for v in versions_of(real_db, project)} == {versions[0].id, second_id}
    assert [a.id for a in assets_of(real_db, project)] == [asset.id]
    assert sorted(store.objects.values(), key=len) == [original, replacement]


def test_a_changing_replacement_discards_only_its_unfinished_version(
    real_db, world, root, run, store, monkeypatch,
):
    owner, project = world
    small_parts(monkeypatch)
    original = put(root, "in/clip.mp4", size=400)
    watch(real_db, project, owner, "in")
    run()
    [asset] = assets_of(real_db, project)
    [first] = versions_of(real_db, project)
    put(root, "in/clip.mp4", size=3000)

    def append_once(number):
        if number == 2:
            store.before_part = None
            with (root / "in" / "clip.mp4").open("ab") as handle:
                handle.write(b"more")

    store.before_part = append_once
    assert run().changed == 1
    assert run().imported == 1
    [kept] = assets_of(real_db, project)
    assert kept.id == asset.id and kept.deleted_at is None
    versions = sorted(versions_of(real_db, project), key=lambda v: v.version_number)
    assert [v.version_number for v in versions] == [1, 2, 3]
    assert [v.deleted_at is not None for v in versions] == [False, True, False]
    assert versions[0].id == first.id
    assert original in store.objects.values()


def test_a_restart_before_the_version_is_recorded_leaves_nothing_behind(real_db, world, root, run, store, monkeypatch):
    owner, project = world
    put(root, "in/clip.mp4", size=500)
    watch(real_db, project, owner, "in")

    calls = []
    original = importer.next_version_number

    def crash_once(db, asset_id):
        if not calls:
            calls.append(1)
            raise Crash()
        return original(db, asset_id)

    monkeypatch.setattr(importer, "next_version_number", crash_once)
    with pytest.raises(Crash):
        run()

    # The multipart upload made for the attempt was aborted, and no asset exists.
    assert len(store.aborted) == 1 and store.uploads == {}
    assert assets_of(real_db, project) == []
    assert one_row(real_db, project).version_id is None

    assert run().imported == 1
    assert len(assets_of(real_db, project)) == 1


def test_a_version_another_process_made_in_the_meantime_is_not_duplicated(real_db, seed, world, root, run, store, monkeypatch):
    # The task's lock keeps two passes apart. Should it ever fail, only one may make the version.
    owner, project = world
    put(root, "in/clip.mp4", size=500)
    watch(real_db, project, owner, "in")
    theirs = seed.asset(project, owner, name="clip")
    their_version, _ = seed.version(theirs, owner, status=ProcessingStatus.uploading)
    create = store.create_multipart_upload

    def create_while_the_other_process_wins(key, mime):
        upload_id = create(key, mime)
        row = real_db.query(WatchedFolderFile).one()
        row.asset_id, row.version_id = theirs.id, their_version.id
        row.status = WatchedFileStatus.importing
        real_db.flush()
        return upload_id

    monkeypatch.setattr(s3_service, "create_multipart_upload", create_while_the_other_process_wins)

    stats = run()

    assert (stats.paused, stats.imported) == (1, 0)
    assert len(store.aborted) == 1 and store.uploads == {}
    assert [v.id for v in versions_of(real_db, project)] == [their_version.id]
    assert [a.id for a in assets_of(real_db, project)] == [theirs.id]
    assert one_row(real_db, project).version_id == their_version.id


def test_a_restart_after_the_upload_was_completed_does_not_send_it_again(real_db, world, root, run, store, monkeypatch):
    owner, project = world
    body = put(root, "in/clip.mp4", size=500)
    watch(real_db, project, owner, "in")
    real_finish = importer._finish

    def die(ctx, job):
        raise Crash()

    monkeypatch.setattr(importer, "_finish", die)
    with pytest.raises(Crash):
        run()
    assert list(store.objects.values()) == [body]
    assert one_row(real_db, project).status == WatchedFileStatus.importing
    sent_before = list(store.sent)

    monkeypatch.setattr(importer, "_finish", real_finish)
    stats = run()

    assert stats.imported == 1
    assert store.sent == sent_before
    assert len(assets_of(real_db, project)) == 1
    assert one_row(real_db, project).status == WatchedFileStatus.imported
    assert len(run.dispatched) == 1


def test_a_version_the_storage_lost_is_started_again_after_a_delay(real_db, world, root, run, store, monkeypatch):
    owner, project = world
    small_parts(monkeypatch, 1024)
    put(root, "in/clip.mp4", size=3000)
    watch(real_db, project, owner, "in")
    crash_at(store, 2)
    with pytest.raises(Crash):
        run()
    # The reaper aborted the upload, and nothing was assembled.
    store.uploads.clear()

    stats = run()

    assert (stats.imported, stats.failed) == (0, 1)
    row = one_row(real_db, project)
    assert row.status == WatchedFileStatus.failed and row.attempts == 1
    assert row.version_id is None
    assert "starts again" in row.last_error
    row.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    real_db.flush()
    assert run().imported == 1
    assert len([a for a in assets_of(real_db, project) if a.deleted_at is None]) == 1


def test_a_slice_that_runs_out_pauses_a_large_file_and_the_next_pass_resumes(real_db, world, root, run, store, monkeypatch):
    owner, project = world
    small_parts(monkeypatch, 1024)
    body = put(root, "in/clip.mp4", size=5000)
    watch(real_db, project, owner, "in")
    now = [0.0]

    def tick(number):
        now[0] += 10.0

    store.before_part = tick

    stats = run(slice_seconds=25, clock=lambda: now[0])

    assert (stats.imported, stats.paused) == (0, 1)
    assert 0 < len(store.sent) < 5
    row = one_row(real_db, project)
    assert row.status == WatchedFileStatus.importing and row.version_id is not None
    assert run.dispatched == []
    version_id = row.version_id

    stats = run(slice_seconds=10_000, clock=lambda: now[0])

    assert stats.imported == 1
    assert sorted(n for _, n in store.sent) == [1, 2, 3, 4, 5]
    assert one_row(real_db, project).version_id == version_id
    assert list(store.objects.values()) == [body]


# ── Switching a folder off ───────────────────────────────────────────────────

def test_a_disabled_folder_imports_nothing_and_keeps_what_it_imported(real_db, world, root, run):
    owner, project = world
    put(root, "in/first.mp4")
    folder = watch(real_db, project, owner, "in")
    run()
    put(root, "in/second.mp4")
    folder.enabled = False
    real_db.flush()

    stats = run()

    assert (stats.folders, stats.imported) == (0, 0)
    assert [a.name for a in assets_of(real_db, project)] == ["first"]
    assert [r.relative_path for r in rows(real_db, project)] == ["in/first.mp4"]

    folder.enabled = True
    real_db.flush()
    assert run().imported == 1
    assert [a.name for a in assets_of(real_db, project)] == ["first", "second"]


def test_a_file_waiting_in_a_disabled_folder_is_imported_when_it_is_switched_back_on(real_db, world, root, run, monkeypatch):
    owner, project = world
    monkeypatch.setattr(settings, "media_import_stable_seconds", 3600)
    put(root, "in/clip.mp4")
    folder = watch(real_db, project, owner, "in")
    run()
    row = one_row(real_db, project)
    row.stable_since = long_ago()
    folder.enabled = False
    real_db.flush()

    assert run().imported == 0
    assert one_row(real_db, project).status == WatchedFileStatus.pending
    assert assets_of(real_db, project) == []

    folder.enabled = True
    real_db.flush()
    assert run().imported == 1


def test_removing_a_folder_keeps_the_media_and_the_memory_of_what_was_imported(real_db, world, root, run):
    owner, project = world
    put(root, "in/clip.mp4")
    folder = watch(real_db, project, owner, "in")
    run()
    real_db.delete(folder)
    real_db.flush()

    stats = run()
    assert stats.imported == 0
    assert len(assets_of(real_db, project)) == 1
    assert [r.watched_folder_id for r in rows(real_db, project)] == [None]

    # Added back: the file is known, and nothing is imported a second time.
    watch(real_db, project, owner, "in")
    assert run().imported == 0
    assert len(assets_of(real_db, project)) == 1
    assert len(run.dispatched) == 1


def test_removing_a_folder_drops_its_waiting_files(real_db, world, root, run, monkeypatch):
    owner, project = world
    monkeypatch.setattr(settings, "media_import_stable_seconds", 3600)
    put(root, "in/clip.mp4")
    folder = watch(real_db, project, owner, "in")
    run()
    assert one_row(real_db, project).status == WatchedFileStatus.pending

    real_db.delete(folder)
    real_db.flush()
    stats = run()

    assert stats.forgotten == 1
    assert rows(real_db, project) == []


def test_disabling_a_folder_pauses_a_transfer_in_progress(real_db, world, root, run, store, monkeypatch):
    owner, project = world
    small_parts(monkeypatch, 1024)
    monkeypatch.setattr(importer, "HEARTBEAT_SECONDS", 0.0)
    body = put(root, "in/clip.mp4", size=4000)
    folder = watch(real_db, project, owner, "in")

    def switch_off(number):
        if number == 2:
            store.before_part = None
            folder.enabled = False
            real_db.flush()

    store.before_part = switch_off
    stats = run()

    assert (stats.imported, stats.paused) == (0, 1)
    assert run.dispatched == []
    [version] = versions_of(real_db, project)
    assert version.processing_status == ProcessingStatus.uploading
    assert one_row(real_db, project).status == WatchedFileStatus.importing
    assert [n for _, n in store.sent] == [1, 2]

    folder.enabled = True
    real_db.flush()
    stats = run()
    assert stats.imported == 1
    assert [n for _, n in store.sent] == [1, 2, 3, 4]
    assert versions_of(real_db, project)[0].id == version.id
    assert list(store.objects.values()) == [body]


def test_a_folder_of_a_deleted_project_is_left_alone(real_db, world, root, run):
    owner, project = world
    put(root, "in/clip.mp4")
    watch(real_db, project, owner, "in")
    project.deleted_at = datetime.now(timezone.utc)
    real_db.flush()

    stats = run()

    assert (stats.folders, stats.imported) == (0, 0)
    assert rows(real_db, project) == []


def test_manual_uploads_are_not_affected(real_db, world, root, run, seed):
    owner, project = world
    manual = seed.asset(project, owner, name="by hand")
    pending, _ = seed.version(manual, owner, status=ProcessingStatus.uploading)
    put(root, "in/clip.mp4")
    watch(real_db, project, owner, "in")

    run()

    assert [a.name for a in assets_of(real_db, project)] == ["by hand", "clip"]
    real_db.refresh(pending)
    assert pending.processing_status == ProcessingStatus.uploading
    assert pending.deleted_at is None
    assert [v.asset_id for v in versions_of(real_db, project) if v.id == pending.id] == [manual.id]


# ── Who may be imported where ────────────────────────────────────────────────

def test_a_folder_outside_the_projects_limit_imports_nothing(real_db, world, root, run, seed):
    owner, project = world
    put(root, "Clients/Acme/clip.mp4")
    put(root, "Clients/Other/clip.mp4")
    real_db.add(ProjectMediaScope(project_id=project.id, relative_path="Clients/Acme"))
    watch(real_db, project, owner, "Clients/Other")
    watch(real_db, project, owner, "Clients/Acme")

    stats = run()

    assert stats.imported == 1
    assert [r.relative_path for r in rows(real_db, project)] == ["Clients/Acme/clip.mp4"]
    outside = real_db.query(WatchedFolder).filter(WatchedFolder.relative_path == "Clients/Other").one()
    assert outside.last_error and "outside" in outside.last_error.lower()


def test_a_limit_set_while_files_are_waiting_holds_them_back(real_db, world, root, run, monkeypatch):
    owner, project = world
    monkeypatch.setattr(settings, "media_import_stable_seconds", 3600)
    put(root, "Clients/Other/clip.mp4")
    watch(real_db, project, owner, "Clients/Other")
    run()
    row = one_row(real_db, project)
    row.stable_since = datetime.now(timezone.utc) - timedelta(days=1)
    real_db.add(ProjectMediaScope(project_id=project.id, relative_path="Clients/Acme"))
    real_db.flush()

    assert run().imported == 0
    assert assets_of(real_db, project) == []


@pytest.mark.parametrize("reason", ["the folder is off", "the project is deleted", "the file is outside the limit"])
def test_a_file_that_stops_being_allowed_right_after_it_was_chosen_is_not_imported(
    real_db, world, root, run, store, monkeypatch, reason
):
    # The choice of the next file and the start of its import are two steps; what the owner or
    # an administrator changes between them must still count.
    owner, project = world
    monkeypatch.setattr(settings, "media_import_stable_seconds", 3600)
    put(root, "in/clip.mp4")
    folder = watch(real_db, project, owner, "in")
    run()
    one_row(real_db, project).stable_since = long_ago()
    real_db.flush()
    choose = importer._select_candidate
    changed = []

    def change():
        if reason == "the folder is off":
            folder.enabled = False
        elif reason == "the project is deleted":
            project.deleted_at = datetime.now(timezone.utc)
        else:
            real_db.add(ProjectMediaScope(project_id=project.id, relative_path="Elsewhere"))
        real_db.flush()

    def choose_then_change(ctx):
        chosen = choose(ctx)
        if chosen is not None and not changed:
            changed.append(chosen)
            change()
        return chosen

    monkeypatch.setattr(importer, "_select_candidate", choose_then_change)

    stats = run()

    assert len(changed) == 1
    assert (stats.imported, stats.paused) == (0, 0)
    assert assets_of(real_db, project) == []
    assert store.uploads == {} and store.sent == []


def test_a_limit_that_is_a_prefix_of_a_name_does_not_cover_the_sibling(real_db, world, root, run):
    owner, project = world
    put(root, "Clients/Acme2/clip.mp4")
    real_db.add(ProjectMediaScope(project_id=project.id, relative_path="Clients/Acme"))
    watch(real_db, project, owner, "Clients/Acme2")

    assert run().imported == 0
    assert rows(real_db, project) == []


def test_a_root_limit_means_the_whole_root(real_db, world, root, run):
    owner, project = world
    put(root, "any/clip.mp4")
    real_db.add(ProjectMediaScope(project_id=project.id, relative_path=""))
    watch(real_db, project, owner, "any")

    assert run().imported == 1


def test_symbolic_links_are_never_followed(real_db, world, root, run, tmp_path):
    owner, project = world
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.mp4").write_bytes(os.urandom(300))
    put(root, "in/real.mp4")
    try:
        os.symlink(outside / "secret.mp4", root / "in" / "link.mp4")
        os.symlink(outside, root / "in" / "linked-dir", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("this system does not let the test make symbolic links")
    watch(real_db, project, owner, "in", recursive=True)

    run()

    assert [r.relative_path for r in rows(real_db, project)] == ["in/real.mp4"]


def test_a_link_made_after_the_scan_is_refused_when_the_file_is_opened(real_db, world, root, run, tmp_path, monkeypatch):
    owner, project = world
    monkeypatch.setattr(settings, "media_import_stable_seconds", 3600)
    put(root, "in/clip.mp4")
    watch(real_db, project, owner, "in")
    run()
    secret = tmp_path / "secret.mp4"
    secret.write_bytes(os.urandom(300))
    (root / "in" / "clip.mp4").unlink()
    try:
        os.symlink(secret, root / "in" / "clip.mp4")
    except (OSError, NotImplementedError):
        pytest.skip("this system does not let the test make symbolic links")
    row = one_row(real_db, project)
    row.stable_since = long_ago()
    real_db.flush()
    # The link appears between a scan and the import: the import must not rely on the scan.
    monkeypatch.setattr(importer, "_discover", lambda ctx: None)

    stats = run()

    assert stats.imported == 0
    assert assets_of(real_db, project) == []
    assert one_row(real_db, project).status == WatchedFileStatus.failed


def test_an_unmounted_root_does_nothing(real_db, world, root, run, monkeypatch, tmp_path):
    owner, project = world
    put(root, "in/clip.mp4")
    watch(real_db, project, owner, "in")
    monkeypatch.setattr(settings, "media_source_root", str(tmp_path / "missing"))

    stats = run()

    assert stats.as_dict() == importer.PassStats().as_dict()
    assert rows(real_db, project) == []


def test_the_switch_turns_the_importer_off(real_db, world, root, run, monkeypatch):
    owner, project = world
    put(root, "in/clip.mp4")
    watch(real_db, project, owner, "in")
    monkeypatch.setattr(settings, "media_import_enabled", False)

    assert run().as_dict() == importer.PassStats().as_dict()
    assert rows(real_db, project) == []


def test_a_folder_that_is_gone_is_reported_on_the_folder(real_db, world, root, run):
    owner, project = world
    folder = watch(real_db, project, owner, "nowhere")

    stats = run()

    assert stats.imported == 0
    real_db.refresh(folder)
    assert folder.last_error and "does not exist" in folder.last_error
    assert folder.last_scan_at is not None


def test_a_scan_does_not_count_as_a_change_of_the_folder(real_db, world, root, run):
    owner, project = world
    put(root, "in/clip.mp4")
    folder = watch(real_db, project, owner, "in")
    real_db.execute(
        WatchedFolder.__table__.update().where(WatchedFolder.id == folder.id)
        .values(updated_at=datetime(2020, 1, 1, tzinfo=timezone.utc))
    )
    real_db.expire_all()

    run()

    real_db.refresh(folder)
    assert folder.last_scan_at is not None and folder.last_error is None
    assert folder.updated_at == datetime(2020, 1, 1, tzinfo=timezone.utc)


# ── Who the assets belong to ─────────────────────────────────────────────────

def test_the_assets_belong_to_the_person_who_set_the_folder_up(real_db, seed, world, root):
    owner, project = world
    editor = seed.user(name="Edith Editor")
    seed.member(project, editor, ProjectRole.editor)
    folder = watch(real_db, project, editor, "in")

    assert importer._importing_user(real_db, project.id, folder) == editor.id


def test_when_that_person_can_no_longer_add_media_the_owner_gets_the_assets(real_db, seed, world, root):
    owner, project = world
    viewer = seed.user(name="Vic Viewer")
    seed.member(project, viewer, ProjectRole.viewer)
    folder = watch(real_db, project, viewer, "in")
    assert importer._importing_user(real_db, project.id, folder) == owner.id

    gone = seed.user(name="Gone", deleted=True)
    folder.created_by = gone.id
    real_db.flush()
    assert importer._importing_user(real_db, project.id, folder) == owner.id


def test_a_superadmin_who_set_the_folder_up_keeps_the_assets_without_being_a_member(real_db, seed, world, root):
    owner, project = world
    boss = seed.user(superadmin=True, name="Boss")
    folder = watch(real_db, project, boss, "in")

    assert importer._importing_user(real_db, project.id, folder) == boss.id


def test_without_any_owner_the_projects_creator_gets_the_assets(real_db, seed, world, root):
    owner, project = world
    real_db.query(ProjectMember).filter(ProjectMember.project_id == project.id).delete()
    folder = watch(real_db, project, owner, "in")
    folder.created_by = None
    real_db.flush()

    assert importer._importing_user(real_db, project.id, folder) == owner.id


def test_a_project_nobody_can_import_into_reports_it_on_the_file(real_db, seed, world, root, run):
    owner, project = world
    put(root, "in/clip.mp4")
    watch(real_db, project, owner, "in")
    real_db.query(ProjectMember).filter(ProjectMember.project_id == project.id).delete()
    owner.deleted_at = datetime.now(timezone.utc)
    real_db.flush()

    stats = run()

    assert (stats.imported, stats.failed) == (0, 1)
    row = one_row(real_db, project)
    assert row.status == WatchedFileStatus.failed
    assert "owner or editor" in row.last_error
    assert assets_of(real_db, project) == []


# ── Failures ─────────────────────────────────────────────────────────────────

def storage_error(code="InternalError"):
    return ClientError({"Error": {"Code": code, "Message": "secret details raw/abc"}}, "UploadPart")


def test_a_storage_failure_is_retried_later_and_resumes_the_same_version(real_db, world, root, run, store):
    owner, project = world
    body = put(root, "in/clip.mp4", size=500)
    watch(real_db, project, owner, "in")
    store.part_error = storage_error()

    stats = run()

    assert (stats.imported, stats.failed) == (0, 1)
    row = one_row(real_db, project)
    assert row.status == WatchedFileStatus.failed and row.attempts == 1
    assert row.last_error == "Storage refused the request (InternalError)."
    assert "raw/" not in row.last_error and "secret" not in row.last_error
    assert row.next_attempt_at > datetime.now(timezone.utc) + timedelta(seconds=30)
    [version] = versions_of(real_db, project)
    assert version.processing_status == ProcessingStatus.uploading

    # Not retried before its time ...
    store.part_error = None
    assert run().imported == 0
    # ... and resumed, not recreated, after it.
    row.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    real_db.flush()
    assert run().imported == 1
    assert [v.id for v in versions_of(real_db, project)] == [version.id]
    assert list(store.objects.values()) == [body]
    final = one_row(real_db, project)
    assert final.status == WatchedFileStatus.imported and final.last_error is None


def test_the_delay_grows_with_every_failure():
    delays = [importer._backoff(n).total_seconds() for n in (1, 2, 3, 4)]
    assert delays == [60, 120, 240, 480]
    assert importer._backoff(50).total_seconds() == importer.BACKOFF_MAX_SECONDS


def test_storage_that_keeps_refusing_ends_the_pass(real_db, world, root, run, store):
    owner, project = world
    for n in range(6):
        put(root, f"in/clip{n}.mp4")
    watch(real_db, project, owner, "in")
    store.part_error = storage_error()

    stats = run()

    assert stats.failed == importer.STORAGE_FAILURES_BEFORE_STOP
    failed = [r for r in rows(real_db, project) if r.status == WatchedFileStatus.failed]
    assert len(failed) == importer.STORAGE_FAILURES_BEFORE_STOP


def test_one_bad_file_does_not_block_the_others(real_db, world, root, run, store, monkeypatch):
    owner, project = world
    put(root, "in/a-bad.mp4")
    put(root, "in/b-good.mp4")
    watch(real_db, project, owner, "in")
    real_open = source.open_source_file

    def open_file(path):
        if path.endswith("a-bad.mp4"):
            raise source.MediaSourceError("The server cannot read this folder.", 503, "unreadable")
        return real_open(path)

    monkeypatch.setattr(source, "open_source_file", open_file)

    stats = run()

    assert (stats.imported, stats.failed) == (1, 1)
    by_path = {r.relative_path: r for r in rows(real_db, project)}
    assert by_path["in/a-bad.mp4"].status == WatchedFileStatus.failed
    assert by_path["in/b-good.mp4"].status == WatchedFileStatus.imported
    assert [a.name for a in assets_of(real_db, project)] == ["b-good"]


def test_an_unexpected_error_is_reported_without_details(real_db, world, root, run, store, monkeypatch):
    owner, project = world
    put(root, "in/clip.mp4")
    watch(real_db, project, owner, "in")
    monkeypatch.setattr(importer, "_fingerprint", lambda ctx, job, src: 1 / 0)

    stats = run()

    assert stats.failed == 1
    assert one_row(real_db, project).last_error == importer.UNEXPECTED_MESSAGE


def test_a_file_that_vanishes_before_it_is_imported_is_forgotten(real_db, world, root, run, monkeypatch):
    owner, project = world
    monkeypatch.setattr(settings, "media_import_stable_seconds", 3600)
    put(root, "in/gone.mp4")
    put(root, "in/stays.mp4")
    watch(real_db, project, owner, "in")
    run()
    assert len(rows(real_db, project)) == 2

    (root / "in" / "gone.mp4").unlink()
    stats = run()

    assert stats.forgotten == 1
    assert [r.relative_path for r in rows(real_db, project)] == ["in/stays.mp4"]


def test_a_file_that_vanishes_in_the_middle_of_a_transfer_waits_for_its_return(real_db, world, root, run, store, monkeypatch):
    owner, project = world
    small_parts(monkeypatch, 1024)
    body = put(root, "in/clip.mp4", size=3000)
    watch(real_db, project, owner, "in")
    crash_at(store, 2)
    with pytest.raises(Crash):
        run()
    (root / "in" / "clip.mp4").rename(root / "in" / "clip.hidden")

    stats = run()

    assert stats.failed == 1
    row = one_row(real_db, project)
    assert row.status == WatchedFileStatus.failed and row.last_error == importer.VANISHED_MESSAGE
    assert row.version_id is not None

    (root / "in" / "clip.hidden").rename(root / "in" / "clip.mp4")
    row.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    real_db.flush()
    assert run().imported == 1
    assert list(store.objects.values()) == [body]


def test_a_file_the_storage_cap_refuses_reports_why(real_db, world, root, run, seed):
    owner, project = world
    put(root, "in/clip.mp4", size=2000)
    watch(real_db, project, owner, "in")
    seed.limit(1)

    stats = run()

    assert (stats.imported, stats.failed) == (0, 1)
    row = one_row(real_db, project)
    assert row.status == WatchedFileStatus.failed and row.last_error
    assert assets_of(real_db, project) == []


# ── Fairness and housekeeping ────────────────────────────────────────────────

def test_projects_take_turns(real_db, seed, world, root, run, monkeypatch):
    owner, project = world
    other_owner = seed.user()
    other = seed.project(other_owner)
    monkeypatch.setattr(settings, "media_import_stable_seconds", 3600)
    for name in ("a1", "a2", "a3"):
        put(root, f"a/{name}.mp4")
    put(root, "b/b1.mp4")
    watch(real_db, project, owner, "a")
    watch(real_db, other, other_owner, "b")
    run()
    base = datetime.now(timezone.utc) - timedelta(days=1)
    order = {"a1": 0, "b1": 30, "a2": 60, "a3": 120}
    for row in rows(real_db):
        name = os.path.splitext(os.path.basename(row.relative_path))[0]
        row.stable_since = base
        real_db.execute(
            WatchedFolderFile.__table__.update().where(WatchedFolderFile.id == row.id)
            .values(updated_at=base + timedelta(seconds=order[name]))
        )
    real_db.expire_all()
    monkeypatch.setattr(settings, "media_import_stable_seconds", 0)

    run()

    imported = sorted(rows(real_db), key=lambda r: r.imported_at)
    assert [os.path.basename(r.relative_path) for r in imported] == ["a1.mp4", "b1.mp4", "a2.mp4", "a3.mp4"]


def test_rows_nobody_watches_are_cleaned_up_but_an_open_upload_is_kept(real_db, world, root, run, store, monkeypatch):
    owner, project = world
    small_parts(monkeypatch, 1024)
    put(root, "in/clip.mp4", size=3000)
    folder = watch(real_db, project, owner, "in")
    crash_at(store, 2)
    with pytest.raises(Crash):
        run()
    real_db.delete(folder)
    real_db.flush()
    orphan = WatchedFolderFile(
        project_id=project.id, relative_path="in/other.mp4", size_bytes=10, mtime_ns=1,
        status=WatchedFileStatus.pending,
    )
    real_db.add(orphan)
    real_db.flush()

    stats = run()

    assert stats.forgotten == 1
    assert [r.relative_path for r in rows(real_db, project)] == ["in/clip.mp4"]
    assert one_row(real_db, project).status == WatchedFileStatus.importing


def test_a_scan_that_stopped_early_does_not_forget_files(real_db, world, root, run, monkeypatch):
    owner, project = world
    monkeypatch.setattr(settings, "media_import_stable_seconds", 3600)
    put(root, "in/a.mp4")
    put(root, "in/b.mp4")
    watch(real_db, project, owner, "in")
    run()
    monkeypatch.setattr(settings, "media_import_max_files_per_folder", 1)
    (root / "in" / "a.mp4").unlink()
    (root / "in" / "b.mp4").unlink()
    put(root, "in/c.mp4")
    put(root, "in/d.mp4")

    run()

    paths = [r.relative_path for r in rows(real_db, project)]
    assert "in/a.mp4" in paths and "in/b.mp4" in paths
    folder = real_db.query(WatchedFolder).one()
    assert folder.last_error and "narrower" in folder.last_error


def test_a_subfolder_that_cannot_be_read_does_not_make_its_files_forgotten(real_db, world, root, run, monkeypatch):
    owner, project = world
    monkeypatch.setattr(settings, "media_import_stable_seconds", 3600)
    put(root, "in/a.mp4")
    put(root, "in/Locked/b.mp4")
    watch(real_db, project, owner, "in", recursive=True)
    run()
    assert [r.relative_path for r in rows(real_db, project)] == ["in/Locked/b.mp4", "in/a.mp4"]
    real_scandir = os.scandir

    def scandir(path="."):
        if os.path.basename(os.fspath(path)) == "Locked":
            raise PermissionError(13, "Permission denied")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)

    run()

    assert [r.relative_path for r in rows(real_db, project)] == ["in/Locked/b.mp4", "in/a.mp4"]
    assert real_db.query(WatchedFolder).one().last_error == (
        "Some files or subfolders could not be read and were skipped."
    )

    monkeypatch.setattr(os, "scandir", real_scandir)
    (root / "in" / "Locked" / "b.mp4").unlink()
    run()

    assert [r.relative_path for r in rows(real_db, project)] == ["in/a.mp4"]
    assert real_db.query(WatchedFolder).one().last_error is None


def test_a_run_of_the_task_does_one_pass_and_gives_the_lock_back(real_db, world, root, store, monkeypatch):
    owner, project = world
    from apps.api.tasks import media_import_tasks as tasks

    calls = []
    monkeypatch.setattr(tasks.media_import, "run_pass", lambda: calls.append(1) or importer.PassStats(imported=2))

    result = tasks.scan_watched_folders()

    assert calls == [1] and result["imported"] == 2


def test_a_run_of_the_task_does_nothing_when_nothing_is_mounted(monkeypatch, tmp_path):
    from apps.api.tasks import media_import_tasks as tasks

    monkeypatch.setattr(settings, "media_source_root", str(tmp_path / "nothing"))
    monkeypatch.setattr(tasks.media_import, "run_pass", lambda: pytest.fail("no pass without a root"))

    assert tasks.scan_watched_folders() == {"skipped": "not_mounted"}


def test_a_run_of_the_task_does_nothing_when_the_feature_is_off(monkeypatch):
    from apps.api.tasks import media_import_tasks as tasks

    monkeypatch.setattr(settings, "media_import_enabled", False)

    assert tasks.scan_watched_folders() == {"skipped": "disabled"}


def test_two_runs_of_the_task_do_not_overlap(root, monkeypatch):
    from sqlalchemy import text
    from apps.api.database import engine
    from apps.api.tasks import media_import_tasks as tasks

    monkeypatch.setattr(tasks.media_import, "run_pass", lambda: pytest.fail("the other run holds the lock"))
    holder = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
    try:
        assert holder.execute(
            text("SELECT pg_try_advisory_lock(:k)"), {"k": tasks.IMPORT_ADVISORY_LOCK_KEY}
        ).scalar()

        assert tasks.scan_watched_folders() == {"skipped": "busy"}
    finally:
        holder.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": tasks.IMPORT_ADVISORY_LOCK_KEY})
        holder.close()


def test_the_task_releases_its_lock_when_the_pass_fails(root, monkeypatch):
    from sqlalchemy import text
    from apps.api.database import engine
    from apps.api.tasks import media_import_tasks as tasks

    def boom():
        raise RuntimeError("the pass failed")

    monkeypatch.setattr(tasks.media_import, "run_pass", boom)
    with pytest.raises(RuntimeError):
        tasks.scan_watched_folders()

    probe = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
    try:
        assert probe.execute(
            text("SELECT pg_try_advisory_lock(:k)"), {"k": tasks.IMPORT_ADVISORY_LOCK_KEY}
        ).scalar()
        probe.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": tasks.IMPORT_ADVISORY_LOCK_KEY})
    finally:
        probe.close()


def test_beat_runs_the_task_every_scan_interval_on_the_maintenance_queue():
    from apps.api.tasks.celery_app import celery_app

    celery_app.loader.import_default_modules()
    entry = celery_app.conf.beat_schedule["scan-watched-folders"]

    assert entry["task"] == "scan_watched_folders"
    assert entry["schedule"] == float(settings.media_import_scan_interval_seconds)
    # A run that waited in the queue behind a long pass is dropped once it is stale.
    assert entry["options"]["expires"] >= 60
    assert celery_app.amqp.router.route({}, "scan_watched_folders")["queue"].name == "maintenance"


# ── Folders in link mode ─────────────────────────────────────────────────────

class Tools:
    """ffprobe and ffmpeg, replaced by what they would say about a playable H.264 video."""

    def __init__(self):
        self.probe = {
            "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "duration": "12.5"},
            "streams": [
                {
                    "codec_type": "video", "codec_name": "h264", "pix_fmt": "yuv420p",
                    "width": 1920, "height": 1080, "r_frame_rate": "25/1",
                },
                {"codec_type": "audio", "codec_name": "aac"},
            ],
        }
        self.probe_error = None
        self.thumbnail = b"\xff\xd8thumbnail"
        self.probed = []
        self.on_thumbnail = None

    def run_ffprobe(self, src, timeout=60):
        self.probed.append(src.relative_path)
        if self.probe_error is not None:
            raise self.probe_error
        return self.probe

    def make_thumbnail(self, src, duration_seconds):
        if self.on_thumbnail is not None:
            self.on_thumbnail()
        return self.thumbnail


@pytest.fixture
def tools(monkeypatch):
    fake = Tools()
    monkeypatch.setattr(importer.linked_media, "run_ffprobe", fake.run_ffprobe)
    monkeypatch.setattr(importer.linked_media, "make_thumbnail", fake.make_thumbnail)
    return fake


def link_folder(db, project, owner, path="in", **options):
    return watch(db, project, owner, path, mode=StorageMode.link, **options)


def media_of(db, project):
    db.expire_all()
    return (
        db.query(MediaFile).join(AssetVersion, AssetVersion.id == MediaFile.version_id)
        .join(Asset, Asset.id == AssetVersion.asset_id).filter(Asset.project_id == project.id)
        .order_by(MediaFile.original_filename).all()
    )


def test_a_linked_folder_shows_its_videos_without_copying_them(real_db, world, root, run, store, tools):
    owner, project = world
    body = put(root, "Clients/Acme/Exports/Final cut.mp4", size=700)
    link_folder(real_db, project, owner, "Clients/Acme/Exports")

    stats = run()

    assert (stats.queued, stats.imported, stats.failed) == (1, 1, 0)
    [asset] = assets_of(real_db, project)
    assert (asset.name, asset.created_by) == ("Final cut", owner.id)
    [version] = versions_of(real_db, project)
    assert version.processing_status == ProcessingStatus.ready
    [media] = media_of(real_db, project)
    assert (media.s3_key_raw, media.linked_path) == (None, "Clients/Acme/Exports/Final cut.mp4")
    assert (media.original_filename, media.mime_type, media.file_size_bytes) == ("Final cut.mp4", "video/mp4", 700)
    assert (media.width, media.height, media.fps, media.duration_seconds) == (1920, 1080, 25.0, 12.5)
    assert media.s3_key_thumbnail == f"processed/{project.id}/{asset.id}/{version.id}/thumbnail.jpg"
    assert media.derived_size_bytes == len(tools.thumbnail)
    # The thumbnail is all that went to storage: no original, no multipart upload.
    assert store.objects == {media.s3_key_thumbnail: tools.thumbnail}
    assert (store.uploads, store.sent) == ({}, [])
    row = one_row(real_db, project)
    assert (row.status, row.asset_id, row.version_id) == (WatchedFileStatus.imported, asset.id, version.id)
    assert row.fingerprint and row.imported_at is not None
    assert run.dispatched == []
    assert run.announced == [(project.id, asset.id, version.id)]
    assert (root / "Clients/Acme/Exports/Final cut.mp4").read_bytes() == body


def test_a_second_pass_links_nothing_again(real_db, world, root, run, store, tools):
    owner, project = world
    put(root, "in/a.mp4")
    link_folder(real_db, project, owner)
    run()

    stats = run()

    assert (stats.queued, stats.imported) == (0, 0)
    assert len(assets_of(real_db, project)) == 1
    assert len(store.objects) == 1
    assert (len(tools.probed), len(run.announced)) == (1, 1)


def test_a_video_no_browser_plays_is_refused_and_says_what_to_do(real_db, world, root, run, store, tools):
    owner, project = world
    put(root, "in/clip.mp4")
    link_folder(real_db, project, owner)
    tools.probe["streams"][0]["codec_name"] = "hevc"

    stats = run()

    assert (stats.imported, stats.failed) == (0, 1)
    row = one_row(real_db, project)
    assert row.status == WatchedFileStatus.failed
    assert "hevc" in row.last_error and "copy mode" in row.last_error
    assert assets_of(real_db, project) == [] and store.objects == {}


def test_adding_a_folder_back_in_copy_mode_retries_a_video_that_could_not_be_linked(
    real_db, world, root, run, store, tools
):
    owner, project = world
    put(root, "in/clip.mp4", size=900)
    folder = link_folder(real_db, project, owner)
    tools.probe["streams"][0]["codec_name"] = "hevc"
    run()
    row = one_row(real_db, project)
    assert row.status == WatchedFileStatus.failed
    assert row.next_attempt_at > datetime.now(timezone.utc) + timedelta(seconds=30)

    real_db.delete(folder)
    real_db.flush()
    watch(real_db, project, owner, "in", mode=StorageMode.copy)
    stats = run()

    assert stats.imported == 1
    [media] = media_of(real_db, project)
    assert (media.linked_path, media.s3_key_raw is not None) == (None, True)
    assert len(run.dispatched) == 1


def test_a_file_that_cannot_be_read_as_a_video_is_reported_without_a_path(real_db, world, root, run, store, tools):
    owner, project = world
    put(root, "in/clip.mp4")
    link_folder(real_db, project, owner)
    tools.probe_error = importer.linked_media.LinkedMediaError("This file could not be read as a video.")

    run()

    row = one_row(real_db, project)
    assert row.status == WatchedFileStatus.failed
    assert row.last_error == "This file could not be read as a video."
    assert assets_of(real_db, project) == [] and store.objects == {}


def test_a_file_that_changes_while_it_is_read_is_linked_once_it_is_stable(real_db, world, root, run, store, tools):
    owner, project = world
    path = root / "in" / "clip.mp4"
    put(root, "in/clip.mp4", size=300)
    link_folder(real_db, project, owner)

    def grow():
        tools.on_thumbnail = None
        path.write_bytes(path.read_bytes() + b"more")

    tools.on_thumbnail = grow

    assert run().changed == 1
    assert assets_of(real_db, project) == [] and store.objects == {}

    assert run().imported == 1
    [media] = media_of(real_db, project)
    assert media.file_size_bytes == 304


def test_a_restart_before_the_asset_is_recorded_leaves_nothing_behind(real_db, world, root, run, store, tools, monkeypatch):
    owner, project = world
    put(root, "in/clip.mp4")
    link_folder(real_db, project, owner)
    calls = []
    original = importer.next_version_number

    def crash_once(db, asset_id):
        if not calls:
            calls.append(1)
            raise Crash()
        return original(db, asset_id)

    monkeypatch.setattr(importer, "next_version_number", crash_once)
    with pytest.raises(Crash):
        run()

    assert assets_of(real_db, project) == [] and store.objects == {}
    assert one_row(real_db, project).version_id is None

    assert run().imported == 1
    assert len(assets_of(real_db, project)) == 1 and len(store.objects) == 1


def test_a_restart_right_after_the_asset_was_recorded_does_not_link_it_twice(real_db, world, root, run, store, tools):
    owner, project = world
    put(root, "in/clip.mp4")
    link_folder(real_db, project, owner)

    with pytest.raises(Crash):
        run(announce=crash)
    [asset] = assets_of(real_db, project)
    assert one_row(real_db, project).status == WatchedFileStatus.imported

    stats = run()

    assert stats.imported == 0
    assert [a.id for a in assets_of(real_db, project)] == [asset.id]
    assert len(store.objects) == 1


def test_a_failing_announcement_does_not_undo_the_link(real_db, world, root, run, tools):
    owner, project = world
    put(root, "in/clip.mp4")
    link_folder(real_db, project, owner)

    def broken(*_args):
        raise RuntimeError("redis is down")

    stats = run(announce=broken)

    assert (stats.imported, stats.failed) == (1, 0)
    assert one_row(real_db, project).status == WatchedFileStatus.imported


def test_a_folder_two_projects_link_gives_each_its_own_asset_and_one_stored_original_for_neither(
    real_db, seed, world, root, run, store, tools,
):
    owner, project = world
    other = seed.project(owner, name="other")
    put(root, "in/clip.mp4")
    link_folder(real_db, project, owner)
    link_folder(real_db, other, owner)

    assert run().imported == 2

    for each in (project, other):
        [media] = media_of(real_db, each)
        assert media.linked_path == "in/clip.mp4" and media.s3_key_raw is None
    assert len(store.objects) == 2, "a thumbnail for each project and no original"


def test_a_disabled_linked_folder_links_nothing_new_and_keeps_the_linked_videos(real_db, world, root, run, store, tools):
    owner, project = world
    put(root, "in/first.mp4")
    folder = link_folder(real_db, project, owner)
    run()
    put(root, "in/second.mp4")
    folder.enabled = False
    real_db.flush()

    assert run().imported == 0

    [asset] = assets_of(real_db, project)
    assert asset.name == "first"
    [media] = media_of(real_db, project)
    assert media.linked_path == "in/first.mp4" and media.s3_key_thumbnail in store.objects


def test_removing_a_linked_folder_keeps_the_videos_it_linked(real_db, world, root, run, store, tools):
    owner, project = world
    put(root, "in/clip.mp4")
    folder = link_folder(real_db, project, owner)
    run()
    real_db.delete(folder)
    real_db.flush()

    assert run().imported == 0

    [media] = media_of(real_db, project)
    assert media.linked_path == "in/clip.mp4"
    assert len(store.objects) == 1
    assert (root / "in" / "clip.mp4").exists()


def test_a_copy_left_unfinished_is_dropped_when_the_folder_comes_back_in_link_mode(
    real_db, world, root, run, store, tools, monkeypatch,
):
    owner, project = world
    small_parts(monkeypatch, 1024)
    put(root, "in/clip.mp4", size=4000)
    folder = watch(real_db, project, owner, "in")
    crash_at(store, 2)
    with pytest.raises(Crash):
        run()
    real_db.delete(folder)
    real_db.flush()
    link_folder(real_db, project, owner)

    stats = run()

    assert stats.imported == 1
    assert len(store.aborted) == 1 and store.uploads == {}
    # The abandoned copy was discarded the way the stale-upload reaper does it: soft-deleted.
    [asset] = [a for a in assets_of(real_db, project) if a.deleted_at is None]
    [media] = [m for m in media_of(real_db, project) if m.linked_path]
    assert media.linked_path == "in/clip.mp4" and media.s3_key_raw is None
    assert [
        v.processing_status for v in versions_of(real_db, project) if v.deleted_at is None
    ] == [ProcessingStatus.ready]
    assert set(store.objects) == {media.s3_key_thumbnail}
    assert run.dispatched == []

# ── Switching a folder from copy to link mode ────────────────────────────────

def transcoded(db, store, project):
    """Finish the transcode of every copy of the project the way the transcoder leaves it: an
    HLS ladder, a download file and a thumbnail under the version's processed prefix."""
    for media in media_of(db, project):
        if media.s3_key_raw is None or media.s3_key_processed is not None:
            continue
        version = db.get(AssetVersion, media.version_id)
        prefix = f"processed/{project.id}/{version.asset_id}/{version.id}"
        media.s3_key_processed = prefix
        media.s3_key_thumbnail = f"{prefix}/thumbnail.jpg"
        media.s3_key_download = f"{prefix}/download.mp4"
        for name in ("master.m3u8", "720p/index.m3u8", "720p/seg0.ts", "thumbnail.jpg", "download.mp4"):
            store.objects[f"{prefix}/{name}"] = b"transcoded"
        version.processing_status = ProcessingStatus.ready
    db.flush()


def copied(db, store, root, run, project, owner, rel="in/clip.mp4", size=900):
    """A folder in copy mode whose video was imported and transcoded."""
    body = put(root, rel, size=size)
    folder = watch(db, project, owner, rel.rsplit("/", 1)[0])
    assert run().imported == 1
    transcoded(db, store, project)
    return folder, body


def to_link_mode(db, folder):
    folder.storage_mode = StorageMode.link
    db.flush()


def test_switching_a_folder_to_link_mode_turns_its_copies_into_links_and_frees_storage(
    real_db, world, root, run, store, tools,
):
    owner, project = world
    folder, body = copied(real_db, store, root, run, project, owner)
    [before] = media_of(real_db, project)
    media_id, version_id, thumbnail = before.id, before.version_id, before.s3_key_thumbnail
    assert len(store.objects) == 6

    to_link_mode(real_db, folder)
    stats = run()

    assert (stats.relinked, stats.kept_copies, stats.imported) == (1, 0, 0)
    [media] = media_of(real_db, project)
    assert (media.id, media.version_id) == (media_id, version_id)
    assert (media.linked_path, media.s3_key_raw, media.s3_key_processed, media.s3_key_download) == (
        "in/clip.mp4", None, None, None,
    )
    assert (media.width, media.height, media.fps, media.duration_seconds) == (1920, 1080, 25.0, 12.5)
    # The original, the HLS ladder and the download file are gone; the thumbnail stays.
    assert store.objects == {thumbnail: b"transcoded"}
    assert media.s3_key_thumbnail == thumbnail and media.derived_size_bytes == len(b"transcoded")
    [asset] = assets_of(real_db, project)
    assert asset.deleted_at is None
    [version] = versions_of(real_db, project)
    assert (version.id, version.processing_status, version.deleted_at) == (version_id, ProcessingStatus.ready, None)
    row = one_row(real_db, project)
    assert (row.status, row.version_id, row.last_error) == (WatchedFileStatus.imported, version_id, None)
    assert run.announced == [] and len(run.dispatched) == 1
    assert (root / "in" / "clip.mp4").read_bytes() == body

    assert run().relinked == 0
    assert tools.probed == ["in/clip.mp4"]


def test_a_copy_without_a_thumbnail_gets_one_when_it_is_linked(real_db, world, root, run, store, tools):
    owner, project = world
    folder, _body = copied(real_db, store, root, run, project, owner)
    [media] = media_of(real_db, project)
    store.objects.pop(media.s3_key_thumbnail)
    media.s3_key_thumbnail = None
    real_db.flush()
    to_link_mode(real_db, folder)

    assert run().relinked == 1

    [media] = media_of(real_db, project)
    assert media.s3_key_thumbnail.endswith(f"/{media.version_id}/thumbnail.jpg")
    assert store.objects == {media.s3_key_thumbnail: tools.thumbnail}
    assert media.derived_size_bytes == len(tools.thumbnail)


def test_a_copy_still_transcoding_is_linked_once_the_transcode_is_done(real_db, world, root, run, store, tools):
    owner, project = world
    put(root, "in/clip.mp4")
    folder = watch(real_db, project, owner, "in")
    run()
    to_link_mode(real_db, folder)

    assert run().relinked == 0
    [media] = media_of(real_db, project)
    assert media.s3_key_raw is not None

    transcoded(real_db, store, project)
    assert run().relinked == 1
    [media] = media_of(real_db, project)
    assert media.linked_path == "in/clip.mp4"
    assert set(store.objects) == {media.s3_key_thumbnail}


def test_a_copy_no_browser_can_play_stays_a_copy_and_says_why(real_db, world, root, run, store, tools):
    owner, project = world
    folder, _body = copied(real_db, store, root, run, project, owner)
    to_link_mode(real_db, folder)
    tools.probe["streams"][0]["codec_name"] = "prores"

    stats = run()

    assert (stats.relinked, stats.kept_copies) == (0, 1)
    [media] = media_of(real_db, project)
    assert media.linked_path is None and media.s3_key_raw in store.objects
    assert len(store.objects) == 6
    row = one_row(real_db, project)
    assert row.status == WatchedFileStatus.imported
    assert row.last_error == "Kept as a copy: A browser cannot play prores video as it is."
    assert row.next_attempt_at is None
    # A reason that does not pass by itself: the copy is not looked at again.
    run()
    assert tools.probed == ["in/clip.mp4"]


def test_a_copy_whose_file_was_changed_since_stays_a_copy_and_the_new_file_is_linked(
    real_db, world, root, run, store, tools,
):
    owner, project = world
    folder, _body = copied(real_db, store, root, run, project, owner, size=400)
    [copy] = media_of(real_db, project)
    put(root, "in/clip.mp4", size=450)
    to_link_mode(real_db, folder)

    stats = run()

    assert (stats.relinked, stats.kept_copies, stats.imported) == (0, 1, 1)
    old, new = sorted(rows(real_db, project), key=lambda r: r.imported_at)
    assert old.asset_id == new.asset_id
    assert sorted(v.version_number for v in versions_of(real_db, project)) == [1, 2]
    assert old.version_id == copy.version_id
    assert old.last_error == importer.KEPT_CHANGED_MESSAGE and old.next_attempt_at is None
    by_version = {m.version_id: m for m in media_of(real_db, project)}
    assert by_version[old.version_id].s3_key_raw is not None
    assert by_version[new.version_id].linked_path == "in/clip.mp4"


def test_a_copy_whose_file_is_missing_is_kept_and_linked_once_the_file_is_back(
    real_db, world, root, run, store, tools,
):
    owner, project = world
    folder, body = copied(real_db, store, root, run, project, owner)
    path = root / "in" / "clip.mp4"
    mtime = path.stat().st_mtime_ns
    path.unlink()
    to_link_mode(real_db, folder)

    assert (run().kept_copies, run().kept_copies) == (1, 0)
    row = one_row(real_db, project)
    assert row.last_error == importer.KEPT_GONE_MESSAGE
    assert row.next_attempt_at > datetime.now(timezone.utc) + timedelta(minutes=50)

    path.write_bytes(body)
    os.utime(path, ns=(mtime, mtime))
    row.next_attempt_at = long_ago()
    real_db.flush()
    assert run().relinked == 1
    row = one_row(real_db, project)
    assert (row.last_error, row.next_attempt_at) == (None, None)
    [media] = media_of(real_db, project)
    assert media.linked_path == "in/clip.mp4"


def test_a_folder_in_copy_mode_or_switched_off_keeps_its_copies(real_db, world, root, run, store, tools):
    owner, project = world
    folder, _body = copied(real_db, store, root, run, project, owner)

    assert run().relinked == 0
    folder.enabled = False
    to_link_mode(real_db, folder)
    assert run().relinked == 0

    [media] = media_of(real_db, project)
    assert media.linked_path is None and len(store.objects) == 6
    assert tools.probed == []


def test_a_deleted_copy_is_not_linked_back(real_db, world, root, run, store, tools):
    owner, project = world
    folder, _body = copied(real_db, store, root, run, project, owner)
    [asset] = assets_of(real_db, project)
    asset.deleted_at = datetime.now(timezone.utc)
    to_link_mode(real_db, folder)

    assert run().relinked == 0
    assert tools.probed == []


def test_storage_failing_to_delete_the_copy_does_not_undo_the_link(real_db, world, root, run, store, tools, monkeypatch):
    owner, project = world
    folder, _body = copied(real_db, store, root, run, project, owner)
    to_link_mode(real_db, folder)

    def refuse(keys):
        raise ClientError({"Error": {"Code": "InternalError"}}, "DeleteObjects")

    monkeypatch.setattr(s3_service, "delete_keys", refuse)
    stats = run()

    assert (stats.relinked, stats.kept_copies) == (1, 0)
    [media] = media_of(real_db, project)
    assert media.linked_path == "in/clip.mp4" and media.s3_key_raw is None
    assert one_row(real_db, project).last_error is None


def test_a_restart_right_after_the_link_was_recorded_does_not_redo_it(real_db, world, root, run, store, tools, monkeypatch):
    owner, project = world
    folder, _body = copied(real_db, store, root, run, project, owner)
    to_link_mode(real_db, folder)
    crashed = []

    def crash_once(copy, keep):
        crashed.append(copy.path)
        raise Crash()

    monkeypatch.setattr(importer, "_reclaim_copy", crash_once)

    with pytest.raises(Crash):
        run()

    [media] = media_of(real_db, project)
    assert media.linked_path == "in/clip.mp4" and media.s3_key_raw is None
    tools.probed.clear()
    assert run().relinked == 0
    assert crashed == ["in/clip.mp4"]
    assert tools.probed == [] and len(assets_of(real_db, project)) == 1


def test_switching_the_mode_of_a_folder_with_a_copy_under_way_links_the_file_once(
    real_db, world, root, run, store, tools, monkeypatch,
):
    owner, project = world
    small_parts(monkeypatch, 1024)
    put(root, "in/clip.mp4", size=4000)
    folder = watch(real_db, project, owner, "in")
    crash_at(store, 2)
    with pytest.raises(Crash):
        run()
    to_link_mode(real_db, folder)

    stats = run()

    assert stats.imported == 1
    assert len(store.aborted) == 1 and store.uploads == {}
    live = [a for a in assets_of(real_db, project) if a.deleted_at is None]
    assert len(live) == 1
    [media] = [m for m in media_of(real_db, project) if m.linked_path]
    assert set(store.objects) == {media.s3_key_thumbnail}
    assert run().imported == 0 and run.dispatched == []