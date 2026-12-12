"""Files that are not media: an instance setting lets them be uploaded.

Off by default, `/upload/initiate` accepts only the image, audio and video
types in `ALLOWED_MIME_TYPES`. With `allow_non_media_uploads` on, any file is
accepted. The rules this file pins:

* Only the allowed media types reach the transcoder. Anything else becomes an
  `AssetType.file` asset whose version is `ready` the moment its upload
  completes, with nothing dispatched.
* A file that is not media is uploaded under `application/octet-stream`,
  whatever type the client declared, and is only ever handed out as a download
  signed to be served as `application/octet-stream`. The declared type is the
  uploader's word: served inline, a file declared `text/html` would run as a
  page on the storage origin.
* The declared type is normalized once, before any check: `Video/MP4` and
  `video/mp4; codecs=avc1` are `video/mp4`.
* An asset keeps the kind it was created with. A media file is not a version
  of a file asset, and the other way round.

There are two handlers that start an upload and they are near copies, so the
tests on what is accepted run against both.
"""
import os
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import BackgroundTasks, HTTPException

import apps.api.routers.assets as assets_module
import apps.api.routers.upload as upload_module
from apps.api.models.asset import (
    Asset, AssetType, AssetVersion, FileType, MediaFile, ProcessingStatus,
)
from apps.api.models.instance_settings import InstanceSettings
from apps.api.schemas.upload import (
    ALLOWED_MIME_TYPES, NON_MEDIA_CONTENT_TYPE, InitiateUploadRequest,
    file_type_for, is_media_mime, mime_to_asset_type, non_media_mime, normalize_mime,
    version_type_error,
)
from apps.api.services import storage as storage_service

MB = 1024 * 1024
HANDLERS = ["initiate_upload", "initiate_new_version"]


# ───────────────────────────────────────────── the model and the migration

def test_the_setting_is_off_until_an_admin_turns_it_on():
    col = InstanceSettings.__table__.columns["allow_non_media_uploads"]
    assert col.nullable is False
    # An upgrade must change nothing: the existing row reads false.
    assert col.server_default.arg == "false"


def test_file_is_an_asset_type_and_a_file_type():
    assert AssetType.file.value == "file"
    assert FileType.file.value == "file"
    assert file_type_for(AssetType.file) == FileType.file
    # The media types keep the file type they had.
    assert file_type_for(AssetType.video) == FileType.video
    assert file_type_for(AssetType.audio) == FileType.audio
    assert file_type_for(AssetType.image) == FileType.image
    assert file_type_for(AssetType.image_carousel) == FileType.image


def test_the_migration_adds_the_column_and_both_enum_values():
    """The model change ships with its migration. That there is one head is
    `test_branding_key_guard.py`'s check."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    api_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cfg = Config(os.path.join(api_dir, "alembic.ini"))
    cfg.set_main_option("script_location", os.path.join(api_dir, "alembic"))
    scripts = ScriptDirectory.from_config(cfg)

    with open(scripts.get_revision("d4a8e1c6b372").path) as fh:
        source = fh.read()
    assert "ALTER TYPE assettype ADD VALUE IF NOT EXISTS 'file'" in source
    assert "ALTER TYPE filetype ADD VALUE IF NOT EXISTS 'file'" in source
    assert "allow_non_media_uploads" in source
    # PostgreSQL does not let a new enum value be used in the transaction
    # that added it.
    assert "autocommit_block()" in source


def test_the_database_has_the_column_and_the_enum_values(real_db):
    from sqlalchemy import text

    assert "file" in real_db.execute(text("SELECT unnest(enum_range(NULL::assettype))::text")).scalars().all()
    assert "file" in real_db.execute(text("SELECT unnest(enum_range(NULL::filetype))::text")).scalars().all()
    default = real_db.execute(text(
        "SELECT column_default FROM information_schema.columns "
        "WHERE table_name = 'instance_settings' AND column_name = 'allow_non_media_uploads'"
    )).scalar()
    assert default == "false"


# ───────────────────────────────────────────── which types are media

def test_only_the_allowed_types_are_media():
    for mime in ALLOWED_MIME_TYPES:
        assert is_media_mime(mime)
        assert mime_to_asset_type(mime) != AssetType.file
    # A media family is not enough: only the listed types are transcoded.
    for mime in ("application/zip", "application/pdf", "text/plain", "image/svg+xml",
                 "image/vnd.adobe.photoshop", "video/x-unknown", "", "application/octet-stream"):
        assert not is_media_mime(mime)
        assert mime_to_asset_type(mime) == AssetType.file


@pytest.mark.parametrize("declared, stored", [
    ("application/zip", "application/zip"),
    ("Application/PDF", "application/pdf"),
    ("text/html; charset=utf-8", "text/html"),
    ("application/vnd.openxmlformats-officedocument.wordprocessingml.document",
     "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    # What a browser reports for a file it does not know.
    ("", NON_MEDIA_CONTENT_TYPE),
    ("not a mime type", NON_MEDIA_CONTENT_TYPE),
    ("zip", NON_MEDIA_CONTENT_TYPE),
    ("application/", NON_MEDIA_CONTENT_TYPE),
    ("a/b\nX-Injected: 1", NON_MEDIA_CONTENT_TYPE),
    # Longer than media_files.mime_type holds.
    ("application/" + "x" * 100, NON_MEDIA_CONTENT_TYPE),
])
def test_the_recorded_type_of_a_file_that_is_not_media(declared, stored):
    assert non_media_mime(declared) == stored
    assert len(non_media_mime(declared)) <= 100


@pytest.mark.parametrize("declared, normalized", [
    ("video/mp4", "video/mp4"),
    ("Video/MP4", "video/mp4"),
    ("video/mp4; codecs=avc1", "video/mp4"),
    ("  IMAGE/PNG ; q=1 ", "image/png"),
    ("", ""),
    (None, ""),
])
def test_a_declared_type_is_normalized(declared, normalized):
    assert normalize_mime(declared) == normalized


def test_media_outside_the_allowed_types_is_a_file():
    """Where the instance allows files, these upload as files and are not
    transcoded."""
    for mime in ("video/mp2t", "video/3gpp", "application/mxf", "image/avif",
                 "image/bmp", "audio/opus", "audio/webm"):
        assert not is_media_mime(mime)
        assert mime_to_asset_type(mime) == AssetType.file


def test_an_asset_keeps_the_kind_it_was_created_with():
    assert version_type_error(AssetType.video, "video/mp4") is None
    assert version_type_error(AssetType.image, "image/png") is None
    assert version_type_error(AssetType.file, "application/zip") is None
    assert "not media" in version_type_error(AssetType.file, "video/mp4")
    assert "is media" in version_type_error(AssetType.video, "application/zip")
    assert "is media" in version_type_error(AssetType.audio, "")


# ───────────────────────────────────────────── reading the setting

def test_no_settings_row_reads_as_off(mock_db):
    mock_db.first.return_value = None
    assert storage_service.get_allow_non_media_uploads(mock_db) is False


def test_the_setting_reads_the_row(mock_db):
    mock_db.first.return_value = MagicMock(allow_non_media_uploads=True)
    assert storage_service.get_allow_non_media_uploads(mock_db) is True
    mock_db.first.return_value = MagicMock(allow_non_media_uploads=False)
    assert storage_service.get_allow_non_media_uploads(mock_db) is False


def test_anything_but_a_stored_true_reads_as_off(mock_db):
    """The value decides whether an arbitrary file is accepted, so a row that
    does not carry the boolean (a mock, a NULL) must not turn it on."""
    mock_db.first.return_value = MagicMock()
    assert storage_service.get_allow_non_media_uploads(mock_db) is False
    mock_db.first.return_value = MagicMock(allow_non_media_uploads=None)
    assert storage_service.get_allow_non_media_uploads(mock_db) is False
    mock_db.first.return_value = MagicMock(allow_non_media_uploads=1)
    assert storage_service.get_allow_non_media_uploads(mock_db) is False


# ───────────────────────────────────────────── the settings endpoint

def _set_allowed(db, allowed: bool) -> None:
    row = db.query(InstanceSettings).first()
    if row is None:
        row = InstanceSettings()
        db.add(row)
    row.allow_non_media_uploads = allowed
    db.flush()


def test_a_member_can_read_the_setting(as_user, seed, live_db):
    member = seed.user()
    with patch.object(storage_service, "instance_storage_used_bytes", return_value=0):
        r = as_user(member).get("/instance/settings")
        assert r.status_code == 200
        # Off by default, and present: the web client reads it to filter a drop.
        assert r.json()["allow_non_media_uploads"] is False

        _set_allowed(live_db, True)
        r = as_user(member).get("/instance/settings")
        assert r.json()["allow_non_media_uploads"] is True
        # The admin-only fields are still withheld from a member.
        assert "upload_part_size_bytes" not in r.json()


def test_only_an_admin_can_change_the_setting(as_user, seed, live_db):
    member = seed.user()
    r = as_user(member).put("/instance/settings", json={"allow_non_media_uploads": True})
    assert r.status_code == 403
    assert storage_service.get_allow_non_media_uploads(live_db) is False


def test_an_admin_turns_the_setting_on_and_off(as_user, admin, live_db):
    with patch.object(storage_service, "instance_storage_used_bytes", return_value=0):
        r = as_user(admin).put("/instance/settings", json={"allow_non_media_uploads": True})
        assert r.status_code == 200, r.text
        assert r.json()["allow_non_media_uploads"] is True
        assert storage_service.get_allow_non_media_uploads(live_db) is True

        # Saving another setting leaves it alone.
        r = as_user(admin).put("/instance/settings", json={"storage_limit_bytes": 0})
        assert r.json()["allow_non_media_uploads"] is True

        r = as_user(admin).put("/instance/settings", json={"allow_non_media_uploads": False})
        assert r.json()["allow_non_media_uploads"] is False
        assert storage_service.get_allow_non_media_uploads(live_db) is False


def test_the_setting_must_be_a_boolean(as_user, admin):
    r = as_user(admin).put("/instance/settings", json={"allow_non_media_uploads": "sometimes"})
    assert r.status_code == 422


# ───────────────────────────────────────────── starting an upload

@pytest.fixture
def started(monkeypatch):
    """Patch storage out of both initiate handlers and record what each
    multipart upload was created as: `[(s3_key, content_type), ...]`."""
    created: list[tuple[str, str]] = []

    def _create(key, content_type):
        created.append((key, content_type))
        return "an-upload"

    for mod in (upload_module, assets_module):
        monkeypatch.setattr(mod, "create_multipart_upload", _create)
        monkeypatch.setattr(mod, "upload_guard_error", lambda db, n: None)
        monkeypatch.setattr(mod, "choose_part_size", lambda db, n: (10 * MB, None))
    return created


def _body(project, *, filename, mime, asset=None):
    return InitiateUploadRequest(
        project_id=project.id,
        asset_id=asset.id if asset is not None else None,
        asset_name=os.path.splitext(filename)[0],
        original_filename=filename,
        mime_type=mime,
        file_size_bytes=1024,
    )


def _new_asset(db, owner, project, *, filename, mime):
    return upload_module.initiate_upload(
        _body(project, filename=filename, mime=mime), db=db, current_user=owner,
    )


def _new_version(handler, db, owner, project, asset, *, filename, mime):
    if handler == "initiate_upload":
        return upload_module.initiate_upload(
            _body(project, filename=filename, mime=mime, asset=asset), db=db, current_user=owner,
        )
    return assets_module.initiate_new_version(
        asset.id, _body(project, filename=filename, mime=mime), db=db, current_user=owner,
    )


def _file_asset(db, owner, project, *, filename="brief.zip", mime="application/zip",
                status=ProcessingStatus.ready, size=2048):
    """A file asset with one version, as an upload leaves it."""
    asset = Asset(project_id=project.id, name=os.path.splitext(filename)[0],
                  asset_type=AssetType.file, created_by=owner.id)
    db.add(asset)
    db.flush()
    version = AssetVersion(asset_id=asset.id, version_number=1, processing_status=status,
                           created_by=owner.id, upload_id="an-upload")
    db.add(version)
    db.flush()
    ext = os.path.splitext(filename)[1].lower()
    media_file = MediaFile(
        version_id=version.id, file_type=FileType.file, original_filename=filename,
        mime_type=mime, file_size_bytes=size,
        s3_key_raw=f"raw/{project.id}/{asset.id}/{version.id}/original{ext}",
    )
    db.add(media_file)
    db.flush()
    asset.last_version_number = 1
    db.flush()
    return asset, version, media_file


def test_a_file_that_is_not_media_is_refused_while_the_setting_is_off(live_db, seed, started):
    owner = seed.user()
    project = seed.project(owner)

    with pytest.raises(HTTPException) as refused:
        _new_asset(live_db, owner, project, filename="brief.zip", mime="application/zip")

    assert refused.value.status_code == 400
    assert refused.value.detail == "Unsupported file type: application/zip"
    assert started == []
    assert live_db.query(Asset).filter(Asset.project_id == project.id).count() == 0


def test_media_uploads_as_before_whatever_the_setting(live_db, seed, started):
    owner = seed.user()
    project = seed.project(owner)

    for allowed in (False, True):
        _set_allowed(live_db, allowed)
        result = _new_asset(live_db, owner, project, filename="clip.mov", mime="video/quicktime")
        asset = live_db.query(Asset).filter(Asset.id == result.asset_id).one()
        media_file = live_db.query(MediaFile).filter(MediaFile.version_id == result.version_id).one()
        assert asset.asset_type == AssetType.video
        assert media_file.file_type == FileType.video
        assert media_file.mime_type == "video/quicktime"
        # Media is stored under the type it was declared as, as it always was.
        assert started[-1][1] == "video/quicktime"


@pytest.mark.parametrize("declared", ["Video/MP4", "video/mp4; codecs=avc1", " VIDEO/mp4 "])
def test_a_media_type_is_media_however_it_is_written(live_db, seed, started, declared):
    """MIME types are case-insensitive and may carry parameters. The setting
    is on, so a missed match would not be refused: it would become a file."""
    owner = seed.user()
    project = seed.project(owner)
    _set_allowed(live_db, True)

    result = _new_asset(live_db, owner, project, filename="clip.mp4", mime=declared)

    asset = live_db.query(Asset).filter(Asset.id == result.asset_id).one()
    media_file = live_db.query(MediaFile).filter(MediaFile.version_id == result.version_id).one()
    assert asset.asset_type == AssetType.video
    assert media_file.file_type == FileType.video
    assert media_file.mime_type == "video/mp4"
    assert started == [(media_file.s3_key_raw, "video/mp4")]


@pytest.mark.parametrize("handler", HANDLERS)
@pytest.mark.parametrize("declared", ["Video/MP4", "video/mp4; codecs=avc1"])
def test_a_media_version_is_media_however_its_type_is_written(
    live_db, seed, started, handler, declared,
):
    owner = seed.user()
    project = seed.project(owner)
    _set_allowed(live_db, True)
    asset = seed.media(project, owner)

    result = _new_version(handler, live_db, owner, project, asset, filename="clip-2.mp4", mime=declared)

    media_file = live_db.query(MediaFile).filter(MediaFile.version_id == result.version_id).one()
    assert media_file.file_type == FileType.video
    assert media_file.mime_type == "video/mp4"
    assert started == [(media_file.s3_key_raw, "video/mp4")]


@pytest.mark.parametrize("handler", HANDLERS)
def test_a_differently_written_media_type_is_not_a_version_of_a_file_asset(
    live_db, seed, started, handler,
):
    owner = seed.user()
    project = seed.project(owner)
    _set_allowed(live_db, True)
    asset, _v1, _mf = _file_asset(live_db, owner, project)

    with pytest.raises(HTTPException) as refused:
        _new_version(handler, live_db, owner, project, asset, filename="clip.mp4",
                     mime="Video/MP4; codecs=avc1")

    assert refused.value.detail == "This asset is not media. Upload a media file as a new asset."
    assert started == []


def test_a_file_that_is_not_media_uploads_once_the_setting_is_on(live_db, seed, started):
    owner = seed.user()
    project = seed.project(owner)
    _set_allowed(live_db, True)

    result = _new_asset(live_db, owner, project, filename="Brief.ZIP", mime="application/zip")

    asset = live_db.query(Asset).filter(Asset.id == result.asset_id).one()
    version = live_db.query(AssetVersion).filter(AssetVersion.id == result.version_id).one()
    media_file = live_db.query(MediaFile).filter(MediaFile.version_id == version.id).one()
    assert asset.asset_type == AssetType.file
    assert version.processing_status == ProcessingStatus.uploading
    assert media_file.file_type == FileType.file
    assert media_file.original_filename == "Brief.ZIP"
    # The declared type is kept on the row, for the icon.
    assert media_file.mime_type == "application/zip"
    # The key keeps the extension, so a download is named as the file was.
    assert media_file.s3_key_raw.endswith("/original.zip")
    assert started == [(media_file.s3_key_raw, NON_MEDIA_CONTENT_TYPE)]


@pytest.mark.parametrize("declared", ["text/html", "image/svg+xml", "application/javascript", ""])
def test_storage_never_gets_the_declared_type_of_a_file_that_is_not_media(
    live_db, seed, started, declared,
):
    """The object must not be servable as a page or a script: its Content-Type
    in the bucket is fixed, whatever the upload claimed to be."""
    owner = seed.user()
    project = seed.project(owner)
    _set_allowed(live_db, True)

    result = _new_asset(live_db, owner, project, filename="page.html", mime=declared)

    assert [content_type for _key, content_type in started] == [NON_MEDIA_CONTENT_TYPE]
    media_file = live_db.query(MediaFile).filter(MediaFile.version_id == result.version_id).one()
    assert media_file.mime_type == (declared or NON_MEDIA_CONTENT_TYPE)


@pytest.mark.parametrize("handler", HANDLERS)
def test_a_file_asset_takes_another_file_as_a_new_version(live_db, seed, started, handler):
    owner = seed.user()
    project = seed.project(owner)
    _set_allowed(live_db, True)
    asset, _v1, _mf = _file_asset(live_db, owner, project)

    result = _new_version(handler, live_db, owner, project, asset,
                          filename="brief-2.7z", mime="application/x-7z-compressed")

    version = live_db.query(AssetVersion).filter(AssetVersion.id == result.version_id).one()
    media_file = live_db.query(MediaFile).filter(MediaFile.version_id == version.id).one()
    assert version.version_number == 2
    assert media_file.file_type == FileType.file
    assert media_file.mime_type == "application/x-7z-compressed"
    assert started == [(media_file.s3_key_raw, NON_MEDIA_CONTENT_TYPE)]


@pytest.mark.parametrize("handler", HANDLERS)
def test_a_media_file_is_not_a_version_of_a_file_asset(live_db, seed, started, handler):
    """It would sit there untranscoded, in a screen with no player."""
    owner = seed.user()
    project = seed.project(owner)
    _set_allowed(live_db, True)
    asset, _v1, _mf = _file_asset(live_db, owner, project)

    with pytest.raises(HTTPException) as refused:
        _new_version(handler, live_db, owner, project, asset, filename="clip.mp4", mime="video/mp4")

    assert refused.value.status_code == 400
    assert refused.value.detail == "This asset is not media. Upload a media file as a new asset."
    assert started == []
    assert live_db.query(AssetVersion).filter(AssetVersion.asset_id == asset.id).count() == 1


@pytest.mark.parametrize("handler", HANDLERS)
def test_a_file_that_is_not_media_is_not_a_version_of_a_media_asset(live_db, seed, started, handler):
    """It would be handed to the transcoder as the asset's type says."""
    owner = seed.user()
    project = seed.project(owner)
    _set_allowed(live_db, True)
    asset = seed.media(project, owner)

    with pytest.raises(HTTPException) as refused:
        _new_version(handler, live_db, owner, project, asset, filename="notes.pdf", mime="application/pdf")

    assert refused.value.status_code == 400
    assert refused.value.detail == "This asset is media. Upload other files as a new asset."
    assert started == []
    assert live_db.query(AssetVersion).filter(AssetVersion.asset_id == asset.id).count() == 1


@pytest.mark.parametrize("handler", HANDLERS)
def test_a_file_asset_takes_no_new_version_once_the_setting_is_off(live_db, seed, started, handler):
    """Turning the setting off stops every new file that is not media, the
    versions of the ones already uploaded included."""
    owner = seed.user()
    project = seed.project(owner)
    _set_allowed(live_db, False)
    asset, _v1, _mf = _file_asset(live_db, owner, project)

    with pytest.raises(HTTPException) as refused:
        _new_version(handler, live_db, owner, project, asset, filename="brief-2.zip", mime="application/zip")

    assert refused.value.status_code == 400
    assert "Unsupported file type" in refused.value.detail
    assert started == []


# ───────────────────────────────────────────── completing an upload

def _complete(db, owner, version, media_file, monkeypatch):
    """Run `/upload/complete` for a one-part upload, with storage patched out.
    Returns the response and what was left to run after it."""
    monkeypatch.setattr(upload_module, "list_upload_parts", lambda key, upload_id: [
        {"PartNumber": 1, "ETag": '"etag-1"', "Size": media_file.file_size_bytes},
    ])
    monkeypatch.setattr(upload_module, "complete_multipart_upload", lambda key, upload_id, parts: None)
    monkeypatch.setattr(upload_module, "head_object_size", lambda key: media_file.file_size_bytes)
    from apps.api.schemas.upload import CompleteUploadRequest

    tasks = BackgroundTasks()
    response = upload_module.complete_upload(
        CompleteUploadRequest(
            s3_key=media_file.s3_key_raw, upload_id="an-upload",
            asset_id=version.asset_id, version_id=version.id, parts=[],
        ),
        tasks, db=db, current_user=owner,
    )
    return response, [(task.func, task.args) for task in tasks.tasks]


def test_a_file_that_is_not_media_is_ready_when_its_upload_completes(live_db, seed, monkeypatch):
    """Nothing transcodes it, so nothing is dispatched and nothing is waited for."""
    owner = seed.user()
    project = seed.project(owner)
    asset, version, media_file = _file_asset(live_db, owner, project, status=ProcessingStatus.uploading)

    response, tasks = _complete(live_db, owner, version, media_file, monkeypatch)

    assert response.status == "ready"
    live_db.refresh(version)
    live_db.refresh(media_file)
    assert version.processing_status == ProcessingStatus.ready
    # Nothing was derived from it, and that is a measurement: the storage
    # overview must not list the file as unmeasured.
    assert media_file.derived_size_bytes == 0
    funcs = [func for func, _args in tasks]
    assert upload_module._trigger_processing not in funcs, (
        "a file that is not media was dispatched to the transcoder"
    )
    # The project's open pages are told, with the ids they key on.
    assert tasks == [(upload_module._announce_file_ready, (project.id, asset.id, version.id))]


def test_media_still_goes_to_the_transcoder_when_its_upload_completes(live_db, seed, monkeypatch):
    owner = seed.user()
    project = seed.project(owner)
    _set_allowed(live_db, True)
    asset = seed.asset(project, owner)
    version, media_file = seed.version(asset, owner, status=ProcessingStatus.uploading)
    version.upload_id = "an-upload"
    live_db.flush()

    response, tasks = _complete(live_db, owner, version, media_file, monkeypatch)

    assert response.status == "processing"
    live_db.refresh(version)
    assert version.processing_status == ProcessingStatus.processing
    assert tasks == [(upload_module._trigger_processing, (asset.id, version.id))]


def test_a_repeated_completion_of_a_file_announces_it_once(live_db, seed, monkeypatch):
    owner = seed.user()
    project = seed.project(owner)
    _asset, version, media_file = _file_asset(live_db, owner, project, status=ProcessingStatus.uploading)

    _complete(live_db, owner, version, media_file, monkeypatch)
    response, tasks = _complete(live_db, owner, version, media_file, monkeypatch)

    # The retry is answered as the success it was, and starts nothing.
    assert response.status == "ready"
    assert tasks == []


def test_the_ready_announcement_is_the_event_pages_refresh_on():
    project_id, asset_id, version_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    with patch("apps.api.services.event_service.publish_sync") as publish:
        upload_module._announce_file_ready(project_id, asset_id, version_id)
    publish.assert_called_once_with(str(project_id), "transcode_complete", {
        "asset_id": str(asset_id), "version_id": str(version_id),
    })


def test_a_failed_announcement_does_not_fail_the_upload():
    with patch("apps.api.services.event_service.publish_sync", side_effect=RuntimeError("redis is down")):
        upload_module._announce_file_ready(uuid.uuid4(), uuid.uuid4(), uuid.uuid4())


# ───────────────────────────────────────────── the transcode task

class _Unclosed:
    """The test's session, for a task that closes the session it opens."""

    def __init__(self, db):
        self._db = db

    def __getattr__(self, name):
        return getattr(self._db, name)

    def close(self):
        pass


def test_the_transcode_task_does_not_transcode_a_file_that_is_not_media(live_db, seed, monkeypatch):
    """`/upload/complete` never dispatches one. A task that arrives for one
    anyway (a stray redispatch, a non-discard abort) finishes it without
    reading it, and leaves it as `/upload/complete` would: no derived bytes,
    the requeue counter cleared, the event pages refresh on, no webhook."""
    from apps.api.tasks import cleanup_tasks, transcode_tasks

    owner = seed.user()
    project = seed.project(owner)
    asset, version, media_file = _file_asset(live_db, owner, project, status=ProcessingStatus.processing)

    monkeypatch.setattr(transcode_tasks, "SessionLocal", lambda: _Unclosed(live_db))
    untouched = MagicMock()
    for name in ("_process_video", "_process_audio", "_process_image",
                 "_record_derived_size", "get_s3_client", "_notify_webhook"):
        monkeypatch.setattr(transcode_tasks, name, getattr(untouched, name))
    published = MagicMock()
    cleared = MagicMock()
    monkeypatch.setattr(transcode_tasks, "_publish_event", published)
    monkeypatch.setattr(cleanup_tasks, "_clear_stuck_requeue_attempts", cleared)
    assert media_file.derived_size_bytes is None

    transcode_tasks.process_asset.run(str(asset.id), str(version.id))

    assert untouched.mock_calls == []
    live_db.refresh(version)
    live_db.refresh(media_file)
    assert version.processing_status == ProcessingStatus.ready
    assert media_file.s3_key_processed is None
    assert media_file.s3_key_thumbnail is None
    assert media_file.derived_size_bytes == 0
    cleared.assert_called_once_with(version.id)
    published.assert_called_once_with(str(project.id), "transcode_complete", {
        "asset_id": str(asset.id), "version_id": str(version.id),
    })


# ───────────────────────────────────────────── streams and downloads

def test_a_file_that_is_not_media_has_no_stream(as_user, seed, live_db):
    """The raw object is never handed out to be opened in a page."""
    owner = seed.user()
    project = seed.project(owner)
    asset, _version, _mf = _file_asset(live_db, owner, project, filename="page.html", mime="text/html")

    with patch.object(assets_module, "generate_presigned_get_url") as presign:
        r = as_user(owner).get(f"/assets/{asset.id}/stream")

    assert r.status_code == 409
    assert r.json()["detail"] == "This file has no preview. Download it instead."
    presign.assert_not_called()


def test_a_file_that_is_not_media_downloads_as_an_attachment(as_user, seed, live_db):
    owner = seed.user()
    project = seed.project(owner)
    asset, _version, media_file = _file_asset(live_db, owner, project, filename="brief.zip")

    with patch.object(assets_module, "generate_presigned_get_url",
                      return_value="https://s3.example/signed") as presign:
        r = as_user(owner).get(f"/assets/{asset.id}/stream?download=true")

    assert r.status_code == 200, r.text
    assert r.json()["url"] == "https://s3.example/signed"
    assert r.json()["asset_type"] == "file"
    # The original, named as a download: that is what makes storage answer
    # with an attachment disposition.
    presign.assert_called_once()
    assert presign.call_args.args == (media_file.s3_key_raw,)
    assert presign.call_args.kwargs["download_filename"] == "brief.zip"
    # Signed as the type storage answers with: a store that guesses a type
    # from the key's extension (SeaweedFS) cannot serve it as anything else.
    assert presign.call_args.kwargs["response_content_type"] == NON_MEDIA_CONTENT_TYPE


def test_a_media_download_keeps_the_type_it_is_stored_under(as_user, seed, live_db):
    owner = seed.user()
    project = seed.project(owner)
    asset = seed.media(project, owner)

    with patch.object(assets_module, "generate_presigned_get_url",
                      return_value="https://s3.example/signed") as presign:
        r = as_user(owner).get(f"/assets/{asset.id}/stream?download=true")

    assert r.status_code == 200, r.text
    assert presign.call_args.kwargs["response_content_type"] is None


def test_the_presigned_download_signs_the_type_and_the_disposition():
    """What the two download routes pass reaches the signed URL."""
    from urllib.parse import parse_qs, urlparse
    from apps.api.services.s3_service import generate_presigned_get_url

    url = generate_presigned_get_url(
        "raw/p/a/v/original.html", download_filename="page.html",
        response_content_type=NON_MEDIA_CONTENT_TYPE,
    )
    query = parse_qs(urlparse(url).query)
    assert query["response-content-type"] == [NON_MEDIA_CONTENT_TYPE]
    assert query["response-content-disposition"][0].startswith("attachment")

    plain = parse_qs(urlparse(generate_presigned_get_url("raw/p/a/v/original.mp4")).query)
    assert "response-content-type" not in plain


def test_the_download_menu_of_a_file_offers_only_the_original(as_user, seed, live_db):
    owner = seed.user()
    project = seed.project(owner)
    asset, _version, _mf = _file_asset(live_db, owner, project, filename="brief.zip", size=4096)

    r = as_user(owner).get(f"/assets/{asset.id}/downloads")

    assert r.status_code == 200, r.text
    assert [(c["id"], c["format"], c["size_bytes"]) for c in r.json()] == [("original", "ZIP", 4096)]


def test_a_file_asset_lists_with_its_file_and_no_thumbnail(as_user, seed, live_db):
    """What the web client reads to draw the icon: the type and the file's name."""
    owner = seed.user()
    project = seed.project(owner)
    asset, _version, _mf = _file_asset(live_db, owner, project, filename="brief.zip")

    r = as_user(owner).get(f"/assets/{asset.id}")

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["asset_type"] == "file"
    assert body["thumbnail_url"] is None
    file = body["latest_version"]["files"][0]
    assert (file["file_type"], file["original_filename"], file["mime_type"]) == (
        "file", "brief.zip", "application/zip",
    )


def test_a_download_outside_the_project_is_the_file_itself():
    """Someone who may only have transcodes still gets a file that has none:
    the original is the only thing a download of it can be."""
    from apps.api.services import downloads

    media_file = SimpleNamespace(
        s3_key_raw="raw/p/a/v/original.zip", s3_key_processed=None, s3_key_download=None,
        original_filename="brief.zip", file_size_bytes=10,
    )
    for allow_original in (True, False):
        choices = downloads.download_choices(AssetType.file, media_file, allow_original=allow_original)
        assert [(c.id, c.s3_key) for c in choices] == [("original", "raw/p/a/v/original.zip")]
        assert downloads.pick_download(
            AssetType.file, media_file, None, allow_original=allow_original,
        ).id == "original"


# ───────────────────────────────────────────── share links

def _share_link(asset_id, **overrides):
    link = MagicMock()
    link.id = uuid.uuid4()
    link.asset_id = asset_id
    link.folder_id = None
    link.project_id = None
    link.visibility = "public"
    link.password_hash = None
    link.title = "test"
    link.description = None
    link.permission = "view"
    link.allow_download = False
    link.show_versions = False
    link.show_watermark = False
    link.appearance = None
    link.created_by = uuid.uuid4()
    for key, value in overrides.items():
        setattr(link, key, value)
    return link


def _shared_file(asset_id):
    asset = MagicMock()
    asset.id = asset_id
    asset.name = "brief"
    asset.asset_type = AssetType.file
    asset.description = None
    asset.project_id = uuid.uuid4()

    media_file = MagicMock()
    media_file.version_id = uuid.uuid4()
    media_file.s3_key_processed = None
    media_file.s3_key_raw = "raw/proj/asset/version/original.zip"
    media_file.s3_key_thumbnail = None
    media_file.s3_key_thumbnail_custom = None
    media_file.thumbnail_key = None
    media_file.original_filename = "Brief.ZIP"
    media_file.file_size_bytes = 4096
    media_file.duration_seconds = None
    return asset, media_file


@patch("apps.api.routers.share.generate_presigned_get_url")
@patch("apps.api.routers.share._get_latest_media_file")
@patch("apps.api.routers.share._get_asset")
@patch("apps.api.routers.share.validate_share_link")
def test_a_shared_file_has_no_stream_url(
    mock_validate, mock_get_asset, mock_latest, mock_presign, client, mock_db,
):
    """A share link is open to people outside the instance. The raw object
    must not be presigned for them to open in a page."""
    asset_id = uuid.uuid4()
    mock_validate.return_value = _share_link(asset_id)
    asset, media_file = _shared_file(asset_id)
    mock_get_asset.return_value = asset
    mock_latest.return_value = media_file
    mock_db.first.return_value = None

    response = client.get("/share/some-token")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["asset"]["asset_type"] == "file"
    assert body["asset"]["stream_url"] is None
    mock_presign.assert_not_called()


@patch("apps.api.routers.share._log_share_activity")
@patch("apps.api.routers.share.generate_presigned_get_url")
@patch("apps.api.routers.share._share_media_file")
@patch("apps.api.routers.share.validate_asset_in_share")
@patch("apps.api.routers.share._get_asset")
@patch("apps.api.routers.share.validate_share_link_with_session")
def test_viewing_a_shared_file_presigns_nothing(
    mock_validate, mock_get_asset, _mock_in_share, mock_media_file, mock_presign, _mock_log,
    client, mock_db,
):
    asset_id = uuid.uuid4()
    mock_validate.return_value = _share_link(asset_id)
    asset, media_file = _shared_file(asset_id)
    mock_get_asset.return_value = asset
    mock_media_file.return_value = media_file

    response = client.get(f"/share/some-token/stream/{asset_id}")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["url"] is None
    assert body["asset_type"] == "file"
    # What the review screen draws the icon and the size line from.
    assert body["file_extension"] == "zip"
    assert body["file_size"] == 4096
    mock_presign.assert_not_called()


@patch("apps.api.routers.share._log_share_activity")
@patch("apps.api.routers.share.generate_presigned_get_url")
@patch("apps.api.routers.share._share_media_file")
@patch("apps.api.routers.share.validate_asset_in_share")
@patch("apps.api.routers.share._get_asset")
@patch("apps.api.routers.share.validate_share_link_with_session")
def test_a_shared_file_downloads_as_octet_stream(
    mock_validate, mock_get_asset, _mock_in_share, mock_media_file, mock_presign, _mock_log,
    client, mock_db,
):
    asset_id = uuid.uuid4()
    mock_validate.return_value = _share_link(asset_id, allow_download=True)
    asset, media_file = _shared_file(asset_id)
    mock_get_asset.return_value = asset
    mock_media_file.return_value = media_file
    mock_presign.return_value = "https://s3.example/signed"

    with patch("apps.api.routers.share.shown_versions", return_value=[]):
        response = client.get(f"/share/some-token/stream/{asset_id}?download=true")

    assert response.status_code == 200, response.text
    assert response.json()["url"] == "https://s3.example/signed"
    mock_presign.assert_called_once()
    assert mock_presign.call_args.args == (media_file.s3_key_raw,)
    assert mock_presign.call_args.kwargs["download_filename"]
    assert mock_presign.call_args.kwargs["response_content_type"] == NON_MEDIA_CONTENT_TYPE


def test_a_guest_gets_the_extension_of_a_file_and_no_more_of_its_name():
    from apps.api.routers.share import _file_extension

    file_asset = SimpleNamespace(asset_type=AssetType.file)
    assert _file_extension(file_asset, SimpleNamespace(original_filename="Q3 Budget (final).XLSX")) == "xlsx"
    assert _file_extension(file_asset, SimpleNamespace(original_filename="archive.tar.gz")) == "gz"
    assert _file_extension(file_asset, SimpleNamespace(original_filename="README")) is None
    assert _file_extension(file_asset, None) is None
    # Media has a thumbnail and its own icon; nothing of its file name is sent.
    video = SimpleNamespace(asset_type=AssetType.video)
    assert _file_extension(video, SimpleNamespace(original_filename="clip.mov")) is None


def _list_shared(db, link, folder_id=None):
    from apps.api.routers.share import get_folder_share_assets
    with patch("apps.api.routers.share.generate_presigned_get_url", return_value="https://s3.example/t"):
        res = get_folder_share_assets(
            link.token, folder_id=folder_id, page=1, per_page=50,
            share_session=None, db=db, current_user=None,
        )
    return {a.name: a.file_extension for a in res.assets}


def test_a_folder_link_lists_the_extension_of_a_file_and_none_for_media(live_db, seed):
    """The default listing (a folder link, or a project link without items)."""
    from apps.api.models.share import ShareLink

    owner = seed.user()
    project = seed.project(owner)
    folder = seed.folder(project, owner)
    archive, _v, _mf = _file_asset(live_db, owner, project, filename="Archive.ZIP")
    archive.folder_id = folder.id
    seed.media(project, owner, name="clip", folder=folder)
    link = ShareLink(token=f"folder-{uuid.uuid4()}", created_by=owner.id, folder_id=folder.id)
    live_db.add(link)
    live_db.flush()

    assert _list_shared(live_db, link) == {"Archive": "zip", "clip": None}


def test_a_multi_item_link_lists_the_extension_of_a_file_and_none_for_media(live_db, seed):
    """A project link whose items are assets, listed at its root."""
    from apps.api.models.share import ShareLink, ShareLinkItem

    owner = seed.user()
    project = seed.project(owner)
    archive, _v, _mf = _file_asset(live_db, owner, project, filename="Archive.ZIP")
    clip = seed.media(project, owner, name="clip")
    link = ShareLink(token=f"multi-{uuid.uuid4()}", created_by=owner.id, project_id=project.id)
    live_db.add(link)
    live_db.flush()
    live_db.add_all([
        ShareLinkItem(share_link_id=link.id, asset_id=archive.id),
        ShareLinkItem(share_link_id=link.id, asset_id=clip.id),
    ])
    live_db.flush()

    assert _list_shared(live_db, link) == {"Archive": "zip", "clip": None}


# ───────────────────────────────────────────── other routes

def test_a_file_asset_cannot_be_watermarked(as_user, seed, live_db):
    """The task would run ffmpeg on the raw bytes, fail, and retry."""
    owner = seed.user()
    project = seed.project(owner)
    asset, _version, _mf = _file_asset(live_db, owner, project)

    with patch("apps.api.tasks.celery_app.send_task_safe") as dispatch:
        r = as_user(owner).post(f"/assets/{asset.id}/apply-watermark")

    assert r.status_code == 409, r.text
    assert r.json()["detail"] == "This file is not media and cannot be watermarked."
    dispatch.assert_not_called()
