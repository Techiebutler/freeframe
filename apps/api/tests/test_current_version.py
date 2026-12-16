"""Setting one version of an asset as its current version.

`PUT /assets/{asset_id}/current-version` makes a version other than the newest
the one that stands for the asset. Guarded here, each against a real Postgres
through the real app:
  * an editor or owner may set a ready version, nobody below (403); a version
    that is not the asset's or is deleted is not found (404), one that is not
    ready is refused (409);
  * setting the version that is current by default stores nothing;
  * everything that resolves "the latest" follows it: the asset and the grid
    (version, thumbnail, comment count), the version list's `is_current`, the
    stream and download without a version, the comment export, share links
    that show the latest only (stream, thumbnail, versions, comments, the
    share grid's count) and a guest comment without a version;
  * a share link showing all versions still lists them all;
  * a newer version that becomes ready ends the setting, through the
    transcode and through the stuck-processing sweep; an upload still in
    flight does not, nor does an older version becoming ready;
  * deleting the version set as current ends the setting and the answer says
    so; restoring it does not bring the setting back; a setting that a delete
    has made the default as well stays;
  * the Storage page holds back the version set as current, not the newest,
    and a delete there ends the setting too, so neither restore brings it
    back; deleting the whole file there keeps it;
  * the migration adds the column with `ON DELETE SET NULL` and a partial
    index on it, as the model declares, and goes back down;
  * a newer version becoming ready takes the asset's row before the
    version's, so it neither deadlocks with a delete nor misses a setting
    that is not committed yet, and the sweep takes its assets in id order.
"""
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from sqlalchemy.orm import Session as _SASession
from unittest.mock import MagicMock, patch

import pytest

from apps.api.tests.test_share_links_trashed_content import _auth, client, db  # noqa: F401  (fixtures)
from apps.api.tests.test_delete_a_version import _seed, _delete, _restore, _ids


@pytest.fixture
def w(db):
    """`test_delete_a_version._seed` (asset A with ready v1 and v2), plus a
    second comment on v1 so the two versions' comment counts differ, and a
    folder link to a folder holding A, for the share grid."""
    from apps.api.models.comment import Comment
    from apps.api.models.folder import Folder
    from apps.api.models.share import ShareLink, SharePermission

    w = _seed(db)
    db.add(Comment(asset_id=w.A.id, version_id=w.v1.id, author_id=w.owner.id,
                   body="A second note on v1", timecode_start=2.0))
    w.F = Folder(project_id=w.project.id, name="F", created_by=w.owner.id)
    db.add(w.F); db.flush()
    w.A.folder_id = w.F.id
    w.folder_link = ShareLink(token=f"f-{uuid.uuid4().hex}", created_by=w.owner.id, title="F",
                              permission=SharePermission.comment, allow_download=True,
                              folder_id=w.F.id)
    db.add(w.folder_link)
    db.flush()
    return w


def _set(client, w, version, user=None, asset=None):
    asset = asset or w.A
    return client.put(f"/assets/{asset.id}/current-version", json={"version_id": str(version.id)},
                      headers=_auth(user or w.editor))


def _pin(db, w):
    db.expire_all()
    return db.get(type(w.A), w.A.id).current_version_id


def _add_version(db, w, number, status):
    """A further version of A, as an upload would create it."""
    from apps.api.models.asset import AssetVersion, MediaFile, FileType

    v = AssetVersion(asset_id=w.A.id, version_number=number, processing_status=status,
                     created_by=w.owner.id)
    db.add(v); db.flush()
    db.add(MediaFile(version_id=v.id, file_type=FileType.video,
                     original_filename=f"A-v{number}.mov", mime_type="video/quicktime",
                     file_size_bytes=1000, s3_key_raw=f"raw/{w.A.id}/{v.id}/original.mov",
                     s3_key_processed=f"processed/{w.A.id}/{v.id}/master.m3u8",
                     s3_key_thumbnail=f"thumbs/{w.A.id}/{v.id}.jpg", duration_seconds=12.0))
    w.A.last_version_number = number
    db.flush()
    return v


# ── setting it ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("who", ["editor", "owner"])
def test_an_editor_or_owner_sets_an_older_version_as_current(client, db, w, who):
    r = _set(client, w, w.v1, user=getattr(w, who))

    assert r.status_code == 200, r.text
    latest = r.json()["latest_version"]
    assert latest["id"] == str(w.v1.id)
    assert [f["original_filename"] for f in latest["files"]] == ["A-v1.mov"]
    assert _pin(db, w) == w.v1.id


@pytest.mark.parametrize("role", ["reviewer", "viewer", "outsider"])
def test_nobody_below_editor_may_set_the_current_version(client, db, w, role):
    r = _set(client, w, w.v1, user=getattr(w, role))

    assert r.status_code == 403, r.text
    assert _pin(db, w) is None


def test_a_version_of_another_asset_is_not_found(client, db, w):
    r = _set(client, w, w.b1)

    assert r.status_code == 404, r.text
    assert r.json()["detail"] == "Version not found"
    assert _pin(db, w) is None


def test_an_unknown_version_is_not_found(client, w):
    r = client.put(f"/assets/{w.A.id}/current-version", json={"version_id": str(uuid.uuid4())},
                   headers=_auth(w.editor))
    assert r.status_code == 404, r.text


def test_a_deleted_version_is_not_found(client, db, w):
    assert _delete(client, w, w.v1).status_code == 200

    r = _set(client, w, w.v1)

    assert r.status_code == 404, r.text
    assert _pin(db, w) is None


def test_a_trashed_asset_is_not_found(client, w):
    assert client.delete(f"/assets/{w.A.id}", headers=_auth(w.editor)).status_code == 204
    assert _set(client, w, w.v1).status_code == 404


@pytest.mark.parametrize("status", ["processing", "failed", "uploading"])
def test_only_a_ready_version_can_be_set(client, db, w, status):
    from apps.api.models.asset import ProcessingStatus

    w.v1.processing_status = ProcessingStatus(status)
    db.flush()

    r = _set(client, w, w.v1)

    assert r.status_code == 409, r.text
    assert r.json()["detail"] == "Only a version that is ready can be the current version."
    assert _pin(db, w) is None


def test_setting_the_version_that_is_current_by_default_stores_nothing(client, db, w):
    r = _set(client, w, w.v2)
    assert r.status_code == 200, r.text
    assert r.json()["latest_version"]["id"] == str(w.v2.id)
    assert _pin(db, w) is None

    # And so it is how a setting is taken back.
    assert _set(client, w, w.v1).status_code == 200
    assert _pin(db, w) == w.v1.id
    r = _set(client, w, w.v2)
    assert r.json()["latest_version"]["id"] == str(w.v2.id)
    assert _pin(db, w) is None


def test_setting_it_again_keeps_it(client, db, w):
    assert _set(client, w, w.v1).status_code == 200
    assert _set(client, w, w.v1).status_code == 200
    assert _pin(db, w) == w.v1.id


def test_a_ready_version_below_one_still_processing_is_kept_as_set(client, db, w):
    """The default shows a processing v3; v2, ready below it, is a real choice."""
    from apps.api.models.asset import ProcessingStatus

    _add_version(db, w, 3, ProcessingStatus.processing)
    assert client.get(f"/assets/{w.A.id}", headers=_auth(w.viewer)).json()["latest_version"]["version_number"] == 3

    r = _set(client, w, w.v2)

    assert r.json()["latest_version"]["id"] == str(w.v2.id)
    assert _pin(db, w) == w.v2.id


def test_the_version_set_as_current_is_still_kept_as_the_last_ready_one(client, db, w):
    """Setting it changes nothing about which version may be deleted: the
    asset has to keep a ready one, and v1 set as current is the last."""
    from apps.api.models.asset import ProcessingStatus

    _add_version(db, w, 3, ProcessingStatus.processing)
    assert _set(client, w, w.v1).status_code == 200
    assert _delete(client, w, w.v2).status_code == 200

    r = _delete(client, w, w.v1)

    assert r.status_code == 409, r.text
    assert "Wait for its transcode to finish" in r.json()["detail"]
    assert _pin(db, w) == w.v1.id


# ── everything that resolves "the latest" follows it ─────────────────────────

def test_the_asset_and_the_grid_show_the_version_set_as_current(client, w):
    viewer = _auth(w.viewer)
    before = client.get(f"/assets/{w.A.id}", headers=viewer).json()
    assert (before["latest_version"]["id"], before["comment_count"]) == (str(w.v2.id), 1)

    assert _set(client, w, w.v1).status_code == 200

    asset = client.get(f"/assets/{w.A.id}", headers=viewer).json()
    assert asset["latest_version"]["id"] == str(w.v1.id)
    assert asset["comment_count"] == 2
    assert str(w.v1.id) in asset["thumbnail_url"]
    for path in (f"/projects/{w.project.id}/assets?folder_id={w.F.id}",
                 f"/assets/batch?ids={w.A.id}&ids={w.B.id}"):
        listed = {a["id"]: a for a in client.get(path, headers=viewer).json()}
        a = listed[str(w.A.id)]
        assert a["latest_version"]["id"] == str(w.v1.id), path
        assert a["comment_count"] == 2, path
        assert str(w.v1.id) in a["thumbnail_url"], path
    # Other assets keep the default.
    b = client.get(f"/assets/{w.B.id}", headers=viewer).json()
    assert b["latest_version"]["id"] == str(w.b1.id)


def test_the_version_list_marks_the_current_version(client, w):
    viewer = _auth(w.viewer)
    rows = client.get(f"/assets/{w.A.id}/versions", headers=viewer).json()
    assert {r["version_number"]: r["is_current"] for r in rows} == {1: False, 2: True}

    assert _set(client, w, w.v1).status_code == 200

    rows = client.get(f"/assets/{w.A.id}/versions", headers=viewer).json()
    assert _ids(rows) == [str(w.v2.id), str(w.v1.id)], "still newest first"
    assert {r["version_number"]: r["is_current"] for r in rows} == {1: True, 2: False}


def test_a_version_still_processing_is_never_marked_current(client, db, w):
    """The grid shows a processing v3, but share links and the player open
    with v2, and that is the one marked current."""
    from apps.api.models.asset import ProcessingStatus

    _add_version(db, w, 3, ProcessingStatus.processing)

    rows = client.get(f"/assets/{w.A.id}/versions", headers=_auth(w.viewer)).json()
    assert [r["version_number"] for r in rows if r["is_current"]] == [2]
    grid = client.get(f"/assets/{w.A.id}", headers=_auth(w.viewer)).json()
    assert grid["latest_version"]["version_number"] == 3


def test_the_stream_download_and_export_without_a_version_follow_it(client, w):
    viewer = _auth(w.viewer)
    assert _set(client, w, w.v1).status_code == 200

    download = client.get(f"/assets/{w.A.id}/stream?download=true", headers=viewer)
    assert download.status_code == 200, download.text
    assert str(w.v1.id) in download.json()["url"]
    options = client.get(f"/assets/{w.A.id}/downloads", headers=viewer)
    assert options.status_code == 200, options.text
    assert [o["size_bytes"] for o in options.json()] == [1000], "v1's file, not v2's 2000 bytes"
    export = client.get(f"/assets/{w.A.id}/comments/export?format=csv", headers=viewer)
    assert export.status_code == 200, export.text
    assert "A note on v1" in export.text and "A note on v2" not in export.text
    # Naming a version still gets that version.
    named = client.get(f"/assets/{w.A.id}/stream?download=true&version_id={w.v2.id}", headers=viewer)
    assert str(w.v2.id) in named.json()["url"]


def test_a_latest_only_share_link_shows_the_version_set_as_current(client, w):
    token = w.latest_only.token
    assert client.get(f"/share/{token}/stream/{w.A.id}").json()["version_id"] == str(w.v2.id)

    assert _set(client, w, w.v1).status_code == 200

    assert client.get(f"/share/{token}/stream/{w.A.id}").json()["version_id"] == str(w.v1.id)
    assert client.get(f"/share/{token}/stream/{w.A.id}?download=true").json()["version_id"] == str(w.v1.id)
    assert str(w.v1.id) in client.get(f"/share/{token}/thumbnail/{w.A.id}").json()["url"]
    assert _ids(client.get(f"/share/{token}/assets/{w.A.id}/versions").json()) == [str(w.v1.id)]
    page = client.get(f"/share/{token}").json()
    assert str(w.v1.id) in page["asset"]["thumbnail_url"]
    comments = client.get(f"/share/{token}/comments?latest_only=true").json()
    assert sorted(c["body"] for c in comments) == ["A note on v1", "A second note on v1"]


def test_a_latest_only_share_link_ignores_a_version_named_by_id(client, w):
    """A link that shows the latest only never serves another version, even
    to someone who knows its id: not to watch, not to download."""
    token = w.latest_only.token
    assert _set(client, w, w.v1).status_code == 200

    for path in (f"/share/{token}/stream/{w.A.id}?version_id={w.v2.id}",
                 f"/share/{token}/stream/{w.A.id}?version_id={w.v2.id}&download=true"):
        r = client.get(path)
        assert r.status_code == 200, r.text
        assert r.json()["version_id"] == str(w.v1.id), path
    assert _ids(client.get(f"/share/{token}/assets/{w.A.id}/versions").json()) == [str(w.v1.id)]


@pytest.mark.parametrize("status", ["processing", "uploading", "failed"])
def test_a_latest_only_share_link_never_shows_an_unfinished_newest_version(client, db, w, status):
    """With nothing set as current, a newer version that is not ready does not
    reach the link: it goes on showing the newest ready one."""
    from apps.api.models.asset import ProcessingStatus
    from apps.api.models.comment import Comment

    v3 = _add_version(db, w, 3, ProcessingStatus(status))
    db.add(Comment(asset_id=w.A.id, version_id=v3.id, author_id=w.owner.id,
                   body="A note on v3", timecode_start=1.0))
    db.flush()
    token = w.latest_only.token

    assert client.get(f"/share/{token}/stream/{w.A.id}").json()["version_id"] == str(w.v2.id)
    assert str(w.v2.id) in client.get(f"/share/{token}/thumbnail/{w.A.id}").json()["url"]
    assert _ids(client.get(f"/share/{token}/assets/{w.A.id}/versions").json()) == [str(w.v2.id)]
    comments = client.get(f"/share/{token}/comments?latest_only=true").json()
    assert [c["body"] for c in comments] == ["A note on v2"]


def test_the_share_grid_counts_the_comments_of_the_version_set_as_current(client, w):
    token = w.folder_link.token
    def card():
        rows = client.get(f"/share/{token}/assets").json()["assets"]
        return next(a for a in rows if a["id"] == str(w.A.id))
    assert card()["comment_count"] == 1

    assert _set(client, w, w.v1).status_code == 200

    assert card()["comment_count"] == 2
    assert str(w.v1.id) in card()["thumbnail_url"]


def test_a_share_link_showing_all_versions_still_lists_them_all(client, w):
    token = w.all_versions.token
    assert _set(client, w, w.v1).status_code == 200

    rows = client.get(f"/share/{token}/assets/{w.A.id}/versions").json()
    assert _ids(rows) == [str(w.v2.id), str(w.v1.id)]
    assert [r["is_current"] for r in rows] == [False, True], "the guest's switcher can say which"
    # It opens on the current one, and a version asked for by id still plays.
    assert client.get(f"/share/{token}/stream/{w.A.id}").json()["version_id"] == str(w.v1.id)
    asked = client.get(f"/share/{token}/stream/{w.A.id}?version_id={w.v2.id}").json()
    assert asked["version_id"] == str(w.v2.id)


def test_a_share_link_marks_the_newest_ready_version_current_when_none_is_set(client, db, w):
    from apps.api.models.asset import ProcessingStatus

    _add_version(db, w, 3, ProcessingStatus.processing)
    for link, expected in ((w.all_versions, [True, False]), (w.latest_only, [True])):
        rows = client.get(f"/share/{link.token}/assets/{w.A.id}/versions").json()
        assert [r["version_number"] for r in rows] == [2, 1][:len(expected)]
        assert [r["is_current"] for r in rows] == expected


def test_a_guest_comment_without_a_version_lands_on_the_version_set_as_current(client, db, w):
    from apps.api.models.comment import Comment

    assert _set(client, w, w.v1).status_code == 200

    r = client.post(f"/share/{w.latest_only.token}/comment",
                    json={"body": "from the client", "guest_email": "g@t.local", "guest_name": "G"})

    assert r.status_code == 201, r.text
    db.expire_all()
    assert db.get(Comment, uuid.UUID(r.json()["id"])).version_id == w.v1.id


# ── what ends it ─────────────────────────────────────────────────────────────

def _transcode(db, version):
    """Run the real `process_asset` on `version` against the test session, with
    the transcode itself stubbed out: the version ends up ready."""
    from apps.api.tasks import transcode_tasks

    task = transcode_tasks.process_asset
    task = getattr(task, "_get_current_object", lambda: task)()
    task.push_request(retries=0, called_directly=False)
    try:
        with patch.object(transcode_tasks, "SessionLocal", return_value=db), \
             patch.object(db, "close"), \
             patch.object(transcode_tasks, "get_s3_client", return_value=MagicMock()), \
             patch.object(transcode_tasks, "_process_video"), \
             patch.object(transcode_tasks, "_publish_event"):
            task.run(str(version.asset_id), str(version.id))
    finally:
        task.pop_request()


def test_a_new_upload_ends_it_once_it_is_ready(client, db, w):
    from apps.api.models.asset import ProcessingStatus

    assert _set(client, w, w.v1).status_code == 200
    v3 = _add_version(db, w, 3, ProcessingStatus.uploading)
    # While it uploads and transcodes, the version set stays current.
    assert _pin(db, w) == w.v1.id
    v3.processing_status = ProcessingStatus.processing
    db.flush()
    asset = client.get(f"/assets/{w.A.id}", headers=_auth(w.viewer)).json()
    assert asset["latest_version"]["id"] == str(w.v1.id)
    assert client.get(f"/share/{w.latest_only.token}/stream/{w.A.id}").json()["version_id"] == str(w.v1.id)

    _transcode(db, v3)

    db.expire_all()
    assert db.get(type(v3), v3.id).processing_status == ProcessingStatus.ready
    assert _pin(db, w) is None
    asset = client.get(f"/assets/{w.A.id}", headers=_auth(w.viewer)).json()
    assert asset["latest_version"]["id"] == str(v3.id)
    assert client.get(f"/share/{w.latest_only.token}/stream/{w.A.id}").json()["version_id"] == str(v3.id)


def test_a_newer_version_deleted_while_it_transcodes_does_not_end_it(client, db, w):
    """v1 is set, v3 is uploaded and deleted while it transcodes. The transcode
    still finishes and marks v3 ready; the share link must go on showing v1,
    not fall back to the newest live version, v2."""
    from apps.api.models.asset import ProcessingStatus

    assert _set(client, w, w.v1).status_code == 200
    v3 = _add_version(db, w, 3, ProcessingStatus.processing)
    assert _delete(client, w, v3).status_code == 200

    _transcode(db, v3)

    db.expire_all()
    assert db.get(type(v3), v3.id).processing_status == ProcessingStatus.ready
    assert _pin(db, w) == w.v1.id
    assert client.get(f"/share/{w.latest_only.token}/stream/{w.A.id}").json()["version_id"] == str(w.v1.id)
    # Restoring it afterwards does not end the setting either.
    assert _restore(client, w, v3).status_code == 200
    assert _pin(db, w) == w.v1.id


def test_a_newer_version_deleted_elsewhere_during_the_encode_does_not_end_it(client, db, w):
    """The realistic order: the transcode has loaded v3, and while ffmpeg runs
    the API deletes it in its own transaction. The worker's copy of v3 still
    says live, so the check has to be made by the database."""
    from sqlalchemy import text
    from apps.api.models.asset import ProcessingStatus
    from apps.api.tasks import transcode_tasks

    assert _set(client, w, w.v1).status_code == 200
    v3 = _add_version(db, w, 3, ProcessingStatus.processing)

    def encode(_db, _asset, version, *a, **k):
        assert version.deleted_at is None  # loaded before the delete
        # The API's delete, past this session's identity map.
        db.execute(text("UPDATE asset_versions SET deleted_at = now() WHERE id = :v"), {"v": version.id})

    task = transcode_tasks.process_asset
    task = getattr(task, "_get_current_object", lambda: task)()
    task.push_request(retries=0, called_directly=False)
    try:
        with patch.object(transcode_tasks, "SessionLocal", return_value=db), \
             patch.object(db, "close"), \
             patch.object(transcode_tasks, "get_s3_client", return_value=MagicMock()), \
             patch.object(transcode_tasks, "_process_video", side_effect=encode), \
             patch.object(transcode_tasks, "_publish_event"):
            task.run(str(v3.asset_id), str(v3.id))
    finally:
        task.pop_request()

    db.expire_all()
    assert db.get(type(v3), v3.id).deleted_at is not None
    assert _pin(db, w) == w.v1.id
    assert client.get(f"/share/{w.latest_only.token}/stream/{w.A.id}").json()["version_id"] == str(w.v1.id)


def test_a_new_upload_that_fails_leaves_it(client, db, w):
    from apps.api.models.asset import ProcessingStatus
    from apps.api.tasks import transcode_tasks

    assert _set(client, w, w.v1).status_code == 200
    v3 = _add_version(db, w, 3, ProcessingStatus.processing)

    task = transcode_tasks.process_asset
    task = getattr(task, "_get_current_object", lambda: task)()
    task.push_request(retries=3, called_directly=False)
    try:
        with patch.object(transcode_tasks, "SessionLocal", return_value=db), \
             patch.object(db, "close"), \
             patch.object(transcode_tasks, "get_s3_client", return_value=MagicMock()), \
             patch.object(transcode_tasks, "_process_video", side_effect=RuntimeError("no")), \
             patch.object(transcode_tasks, "_publish_event"):
            with pytest.raises(RuntimeError):
                task.run(str(v3.asset_id), str(v3.id))
    finally:
        task.pop_request()

    db.expire_all()
    assert db.get(type(v3), v3.id).processing_status == ProcessingStatus.failed
    assert _pin(db, w) == w.v1.id


def test_a_newer_version_the_sweep_marks_ready_ends_it(client, db, w):
    from apps.api.models.asset import ProcessingStatus
    from apps.api.tasks import cleanup_tasks

    assert _set(client, w, w.v1).status_code == 200
    v3 = _add_version(db, w, 3, ProcessingStatus.processing)
    v3.last_activity_at = datetime.now(timezone.utc) - timedelta(days=2)
    db.flush()

    with patch.object(cleanup_tasks.settings, "stuck_processing_timeout_hours", 6), \
         patch.object(cleanup_tasks, "SessionLocal", return_value=db), \
         patch.object(db, "close"), \
         patch("apps.api.tasks.celery_app.send_task_safe"):
        cleanup_tasks.requeue_stuck_processing()

    db.expire_all()
    assert db.get(type(v3), v3.id).processing_status == ProcessingStatus.ready
    assert _pin(db, w) is None


def test_an_older_version_becoming_ready_leaves_it(client, db, w):
    """Only a version numbered above the one set takes over."""
    from apps.api.models.asset import ProcessingStatus

    _add_version(db, w, 3, ProcessingStatus.ready)
    assert _set(client, w, w.v2).status_code == 200
    w.v1.processing_status = ProcessingStatus.processing
    db.flush()

    _transcode(db, w.v1)

    db.expire_all()
    assert db.get(type(w.v1), w.v1.id).processing_status == ProcessingStatus.ready
    assert _pin(db, w) == w.v2.id


def test_the_setting_is_per_asset(client, db, w):
    """Another asset's version becoming ready leaves it alone."""
    from apps.api.models.asset import ProcessingStatus

    assert _set(client, w, w.v1).status_code == 200
    w.b1.processing_status = ProcessingStatus.processing
    w.b1.version_number = 9
    db.flush()

    _transcode(db, w.b1)

    assert _pin(db, w) == w.v1.id


def test_deleting_the_version_set_as_current_ends_it_and_restoring_does_not_bring_it_back(client, db, w):
    from apps.api.models.asset import ProcessingStatus

    _add_version(db, w, 3, ProcessingStatus.ready)
    assert _set(client, w, w.v1).status_code == 200

    r = _delete(client, w, w.v1)

    assert r.status_code == 200, r.text
    assert r.json()["latest_version"]["version_number"] == 3
    assert _pin(db, w) is None

    r = _restore(client, w, w.v1)
    assert r.status_code == 200, r.text
    assert r.json()["latest_version"]["version_number"] == 3
    assert _pin(db, w) is None


def test_deleting_another_version_keeps_it(client, db, w):
    from apps.api.models.asset import ProcessingStatus

    _add_version(db, w, 3, ProcessingStatus.ready)
    assert _set(client, w, w.v1).status_code == 200

    r = _delete(client, w, w.v2)

    assert r.json()["latest_version"]["id"] == str(w.v1.id)
    assert _pin(db, w) == w.v1.id


def test_a_setting_outlives_the_newer_version_it_was_set_against(client, db, w):
    """Set, a setting always changes something; after a delete it need not.
    With v1 set as current and v2 deleted, v1 is the default as well, and the
    setting stays: restoring v2 then leaves the asset on v1, as it was set."""
    assert _set(client, w, w.v1).status_code == 200

    r = _delete(client, w, w.v2)
    assert r.status_code == 200, r.text
    assert r.json()["latest_version"]["id"] == str(w.v1.id)
    assert _pin(db, w) == w.v1.id

    r = _restore(client, w, w.v2)
    assert r.status_code == 200, r.text
    assert r.json()["latest_version"]["id"] == str(w.v1.id)
    assert _pin(db, w) == w.v1.id


def test_a_version_set_as_current_deleted_elsewhere_falls_back_and_the_purge_clears_it(client, db, w, monkeypatch):
    """A soft delete that bypasses both doors (a script, a hand-run UPDATE)
    leaves the setting behind: it is ignored while the row is in the trash, and
    `ON DELETE SET NULL` clears it when the purge takes the row."""
    import apps.api.tasks.cleanup_tasks as cleanup

    for name in ("delete_object", "delete_prefix", "abort_multipart_upload"):
        monkeypatch.setattr(cleanup, name, lambda *_: None)
    monkeypatch.setattr(cleanup.settings, "soft_delete_retention_days", 30)
    assert _set(client, w, w.v1).status_code == 200
    w.v1.deleted_at = datetime.now(timezone.utc) - timedelta(days=31)
    db.flush()

    viewer = _auth(w.viewer)
    assert client.get(f"/assets/{w.A.id}", headers=viewer).json()["latest_version"]["id"] == str(w.v2.id)
    grid = client.get(f"/projects/{w.project.id}/assets?folder_id={w.F.id}", headers=viewer).json()
    assert [a["latest_version"]["id"] for a in grid] == [str(w.v2.id)]
    assert client.get(f"/share/{w.latest_only.token}/stream/{w.A.id}").json()["version_id"] == str(w.v2.id)
    rows = client.get(f"/assets/{w.A.id}/versions", headers=viewer).json()
    assert {r["version_number"]: r["is_current"] for r in rows} == {2: True}

    counts = cleanup.PurgeCounts()
    cleanup._purge_soft_deleted(db, counts)
    db.flush()

    assert counts.versions == 1
    assert _pin(db, w) is None


def test_a_version_set_as_current_that_stops_being_viewable_is_ignored_everywhere(client, db, w):
    """Set only while ready, but a status can still move afterwards (a retried
    job writing `failed`). The asset, the grid and the batch then all fall back
    to the same version: the grid's bulk query filters the setting exactly as
    `_display_version` does."""
    from apps.api.models.asset import ProcessingStatus

    assert _set(client, w, w.v1).status_code == 200
    w.v1.processing_status = ProcessingStatus.failed
    db.flush()

    viewer = _auth(w.viewer)
    assert client.get(f"/assets/{w.A.id}", headers=viewer).json()["latest_version"]["id"] == str(w.v2.id)
    for path in (f"/projects/{w.project.id}/assets?folder_id={w.F.id}",
                 f"/assets/batch?ids={w.A.id}"):
        listed = {a["id"]: a for a in client.get(path, headers=viewer).json()}
        assert listed[str(w.A.id)]["latest_version"]["id"] == str(w.v2.id), path


def test_the_purge_takes_an_asset_whose_version_is_set_as_current(client, db, w, monkeypatch):
    """The asset points at its own version: purging both must not trip on the key."""
    import apps.api.tasks.cleanup_tasks as cleanup
    from apps.api.models.asset import Asset

    for name in ("delete_object", "delete_prefix", "abort_multipart_upload"):
        monkeypatch.setattr(cleanup, name, lambda *_: None)
    monkeypatch.setattr(cleanup.settings, "soft_delete_retention_days", 30)
    assert _set(client, w, w.v1).status_code == 200
    asset_id = w.A.id
    w.A.deleted_at = datetime.now(timezone.utc) - timedelta(days=31)
    db.flush()

    counts = cleanup.PurgeCounts()
    cleanup._purge_soft_deleted(db, counts)
    db.flush()
    db.expire_all()

    assert counts.assets == 1
    assert db.query(Asset).filter(Asset.id == asset_id).count() == 0


# ── the Storage page ─────────────────────────────────────────────────────────

def _superadmin(db):
    from apps.api.models.user import User

    u = User(email=f"admin-{uuid.uuid4().hex[:8]}@t.local", name="admin", is_superadmin=True)
    db.add(u); db.flush(); db.refresh(u)
    return _auth(u)


def _panel_delete(client, admin, projects=(), assets=(), versions=()):
    return client.post("/admin/delete", headers=admin, json={
        "project_ids": [str(p.id) for p in projects],
        "asset_ids": [str(a.id) for a in assets],
        "version_ids": [str(v.id) for v in versions],
        "confirm_count": len(projects) + len(assets) + len(versions),
    })


def _panel_rows(client, admin, w):
    body = client.get(f"/admin/storage/projects/{w.project.id}", headers=admin).json()
    [a] = [a for a in body["assets"] if a["asset_id"] == str(w.A.id)]
    return {v["version_number"]: v["is_latest"] for v in a["versions"]}


def test_the_storage_page_holds_back_the_version_set_as_current_rather_than_the_newest(client, db, w):
    """With v1 set as current, taking v1 alone is what would quietly move the
    file to another cut, and taking v2 alone changes nothing anybody sees."""
    admin = _superadmin(db)
    assert _panel_rows(client, admin, w) == {2: True, 1: False}
    assert _set(client, w, w.v1).status_code == 200

    assert _panel_rows(client, admin, w) == {2: False, 1: True}
    r = _panel_delete(client, admin, versions=[w.v1])
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == (
        "On this Storage page, the version of A set as current can only be deleted with the "
        "whole file. Select the file itself, or pick another version."
    )
    assert _pin(db, w) == w.v1.id

    r = _panel_delete(client, admin, versions=[w.v2])
    assert r.status_code == 200, r.text
    assert _pin(db, w) == w.v1.id
    assert client.get(f"/assets/{w.A.id}", headers=_auth(w.viewer)).json()["latest_version"]["id"] == str(w.v1.id)


def test_the_storage_page_without_a_setting_holds_back_the_newest_as_on_main(client, db, w):
    admin = _superadmin(db)
    assert _panel_rows(client, admin, w) == {2: True, 1: False}

    r = _panel_delete(client, admin, versions=[w.v2])
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == (
        "On this Storage page, the newest version of A can only be deleted with the whole "
        "file. Select the file itself, or pick an older version."
    )
    assert _panel_delete(client, admin, versions=[w.v1]).status_code == 200


def test_the_storage_page_names_both_kinds_when_a_selection_holds_both(client, db, w):
    """One asset with a setting and one without, each with its shown version
    picked alone: the refusal names each as what it is."""
    admin = _superadmin(db)
    assert _set(client, w, w.v1).status_code == 200

    r = _panel_delete(client, admin, versions=[w.v1, w.b1])

    assert r.status_code == 409, r.text
    assert r.json()["detail"] == (
        "On this Storage page, the newest version of B and the version of A set as current can "
        "only be deleted with the whole file. Select the file itself, or pick another version."
    )


@pytest.mark.parametrize("ticked", ["asset", "project"])
@pytest.mark.parametrize("door", ["storage page", "version switcher"])
def test_a_storage_page_delete_ends_the_setting_and_no_restore_brings_it_back(client, db, w, ticked, door):
    """Ticked with its file or project, the version set as current gets past
    the gate. The delete ends the setting there and then, as the editor's
    does, so bringing the file back and then the version, through either
    door, leaves the asset on its newest version."""
    admin = _superadmin(db)
    assert _set(client, w, w.v1).status_code == 200

    parent = {"asset": {"assets": [w.A]}, "project": {"projects": [w.project]}}[ticked]
    r = _panel_delete(client, admin, versions=[w.v1], **parent)
    assert r.status_code == 200, r.text
    assert _pin(db, w) is None

    restore_parent = {"asset": {"asset_ids": [str(w.A.id)]},
                      "project": {"project_ids": [str(w.project.id)]}}[ticked]
    r = client.post("/admin/trash/restore", headers=admin, json=restore_parent)
    assert r.status_code == 200, r.text
    if door == "storage page":
        r = client.post("/admin/trash/restore", headers=admin, json={"version_ids": [str(w.v1.id)]})
        assert r.json()["restored_versions"] == 1, r.text
    else:
        r = _restore(client, w, w.v1)
        assert r.status_code == 200, r.text
        assert r.json()["latest_version"]["id"] == str(w.v2.id)

    assert _pin(db, w) is None
    asset = client.get(f"/assets/{w.A.id}", headers=_auth(w.viewer)).json()
    assert asset["latest_version"]["id"] == str(w.v2.id)


def test_a_storage_page_delete_of_the_whole_file_keeps_the_setting(client, db, w):
    """Only a version deleted on its own ends it: the file comes back as it was."""
    admin = _superadmin(db)
    assert _set(client, w, w.v1).status_code == 200

    assert _panel_delete(client, admin, assets=[w.A]).status_code == 200
    assert client.post("/admin/trash/restore", headers=admin,
                       json={"asset_ids": [str(w.A.id)]}).status_code == 200

    assert _pin(db, w) == w.v1.id
    asset = client.get(f"/assets/{w.A.id}", headers=_auth(w.viewer)).json()
    assert asset["latest_version"]["id"] == str(w.v1.id)


# ── migration ────────────────────────────────────────────────────────────────

def _load_migration():
    import importlib.util
    import pathlib

    path = (pathlib.Path(__file__).resolve().parents[1] / "alembic" / "versions"
            / "9d2e5b7c41a8_add_current_version_id_to_assets.py")
    spec = importlib.util.spec_from_file_location("add_current_version_id_to_assets", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_migration_adds_the_column_with_set_null_and_goes_back_down(db):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import text

    mod = _load_migration()
    assert mod.down_revision == "74cc6317c7f9"

    def column():
        return db.execute(text(
            "SELECT is_nullable FROM information_schema.columns "
            "WHERE table_name = 'assets' AND column_name = 'current_version_id'"
        )).scalar()

    def on_delete():
        return db.execute(text(
            "SELECT confdeltype FROM pg_constraint WHERE conname = 'fk_assets_current_version_id'"
        )).scalar()

    def index():
        return db.execute(text(
            "SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_assets_current_version_id'"
        )).scalar()

    # Partial: every hard delete of a version looks the column up (SET NULL).
    partial = ("CREATE INDEX ix_assets_current_version_id ON public.assets USING btree "
               "(current_version_id) WHERE (current_version_id IS NOT NULL)")
    assert (column(), on_delete(), index()) == ("YES", "n", partial)  # n: SET NULL
    def run(step):
        with Operations.context(MigrationContext.configure(db.connection())):
            step()

    run(mod.downgrade)
    assert (column(), on_delete(), index()) == (None, None, None)
    run(mod.upgrade)
    assert (column(), on_delete(), index()) == ("YES", "n", partial)


def test_the_model_declares_the_index_the_migration_creates():
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.schema import CreateIndex
    from apps.api.models.asset import Asset

    [index] = [i for i in Asset.__table__.indexes if i.name == "ix_assets_current_version_id"]
    assert " ".join(str(CreateIndex(index).compile(dialect=postgresql.dialect())).split()) == (
        "CREATE INDEX ix_assets_current_version_id ON assets (current_version_id) "
        "WHERE current_version_id IS NOT NULL")


# ── at the same time as a delete, against a real Postgres ────────────────────
#
# The PUT takes the asset's row lock (`_lock_live_asset`) before it reads the
# version, as both delete doors do (#656). Without it, a PUT racing a delete
# of the same version read it as live and stored a setting on a version in
# the trash, which a later restore would have brought back with it.

from apps.api.tests.test_delete_a_version import committed_pair  # noqa: E402,F401  (fixture)


def _open_session(conn):
    from sqlalchemy import text
    from sqlalchemy.orm import Session as _SASession

    s = _SASession(bind=conn)
    s.execute(text("SET lock_timeout = '8s'"))
    return s


def _put_on(session, pair, version_id):
    """`PUT /assets/{id}/current-version` on this session, as the editor."""
    from fastapi import HTTPException
    from apps.api.models.user import User
    from apps.api.schemas.asset import CurrentVersionUpdate
    import apps.api.routers.assets as assets_module

    try:
        assets_module.set_current_version(
            pair["asset"], CurrentVersionUpdate(version_id=version_id), db=session,
            current_user=session.get(User, pair["user"]))
        return 200
    except HTTPException as exc:
        session.rollback()
        return exc.status_code, exc.detail


def _committed_state(pair):
    """The live version numbers and the setting, as another connection sees them."""
    from apps.api.database import engine
    from apps.api.models.asset import Asset, AssetVersion
    from sqlalchemy.orm import Session as _SASession

    with engine.connect() as conn:
        s = _SASession(bind=conn)
        live = [v.version_number for v in s.query(AssetVersion).filter(
            AssetVersion.asset_id == pair["asset"], AssetVersion.deleted_at.is_(None),
        ).order_by(AssetVersion.version_number)]
        return live, s.get(Asset, pair["asset"]).current_version_id


def _second_waits_for_first(second, release):
    """Run `second` in a thread, show that it waits, release the first, and
    return what `second` answered."""
    import threading

    outcome = []
    racer = threading.Thread(target=lambda: outcome.append(second()))
    racer.start()
    racer.join(timeout=1.0)
    assert racer.is_alive(), f"it did not wait: {outcome}"
    release()
    racer.join(timeout=10.0)
    [result] = outcome
    return result


@pytest.mark.parametrize("door", ["version switcher", "storage page"])
def test_setting_a_version_waits_for_its_delete_and_then_finds_it_gone(committed_pair, door):
    from apps.api.database import engine
    from apps.api.models.user import User
    from apps.api.services import admin_panel
    import apps.api.routers.assets as assets_module

    v1, v2 = committed_pair["versions"]
    with engine.connect() as conn_d, engine.connect() as conn_p:
        deleter, setter = _open_session(conn_d), _open_session(conn_p)
        try:
            actor = deleter.get(User, committed_pair["user"])
            if door == "version switcher":
                release = deleter.commit
                deleter.commit = lambda: deleter.flush()  # hold the delete open
                assets_module.delete_asset_version(committed_pair["asset"], v1, db=deleter,
                                                   current_user=actor)
            else:
                targets = admin_panel.resolve_targets(deleter, [], [], [v1])
                admin_panel.check_gate(deleter, targets, 1, None)
                admin_panel.bulk_soft_delete(deleter, targets, actor)
                release = deleter.commit

            answer = _second_waits_for_first(lambda: _put_on(setter, committed_pair, v1), release)
            assert answer == (404, "Version not found")
        finally:
            deleter.rollback(); setter.rollback()
            deleter.close(); setter.close()
    assert _committed_state(committed_pair) == ([2], None)


def test_the_storage_page_waits_for_a_version_being_set_as_current_and_then_holds_it_back(committed_pair):
    """The other order: the PUT holds the asset's lock, the Storage page's gate
    waits for it (it takes the same lock first, #656), and then sees v1 as the
    version the asset shows. No new lock and no new order: the PUT is one more
    door that takes the asset's row before anything else."""
    from apps.api.database import engine
    from apps.api.services import admin_panel

    v1, _ = committed_pair["versions"]
    with engine.connect() as conn_p, engine.connect() as conn_a:
        setter, admin = _open_session(conn_p), _open_session(conn_a)
        try:
            release = setter.commit
            setter.commit = lambda: setter.flush()  # hold the setting open
            assert _put_on(setter, committed_pair, v1) == 200
            targets = admin_panel.resolve_targets(admin, [], [], [v1])

            def gate():
                try:
                    admin_panel.check_gate(admin, targets, 1, None)
                    return "passed"
                except admin_panel.DeleteGate as exc:
                    return exc.status_code, exc.detail

            status, detail = _second_waits_for_first(gate, release)
            assert status == 409
            assert "the version of clip set as current" in detail
        finally:
            setter.rollback(); admin.rollback()
            setter.close(); admin.close()
    assert _committed_state(committed_pair) == ([1, 2], v1)


# ── at the same time as a newer version becoming ready, against a real Postgres
#
# The transcode and the stuck-processing sweep end a setting when a newer
# version becomes ready (`newer_version_ready`). They take the asset's row
# before the version's, as every door that deletes, restores or sets a
# version does. Each case runs both of them, in their own session on their
# own connection, against a delete or a `PUT` on another.

def _race_engine():
    """Connections of their own, closed after use, that give up on a lock
    after 8 s rather than hang the suite."""
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool
    from apps.api.database import engine

    return create_engine(engine.url, poolclass=NullPool, connect_args={
        "options": "-c lock_timeout=8s -c statement_timeout=20s -c deadlock_timeout=200ms"})


@pytest.fixture
def ready_race():
    """An editor's project and a way to add assets to it, each with v1 and v2
    ready and v3 still processing, stuck long enough for the sweep and with
    its output written. Committed so other connections see them; removed
    afterwards."""
    from sqlalchemy import update
    from apps.api.models.activity import ActivityLog
    from apps.api.models.asset import (
        Asset, AssetType, AssetVersion, FileType, MediaFile, ProcessingStatus,
    )
    from apps.api.models.project import Project, ProjectMember, ProjectRole, ProjectType
    from apps.api.models.user import User

    eng = _race_engine()
    made = {"assets": []}
    with _SASession(bind=eng) as s:
        user = User(id=uuid.uuid4(), email=f"race-{uuid.uuid4().hex[:8]}@example.test", name="Race")
        s.add(user); s.flush()
        project = Project(id=uuid.uuid4(), name="race", project_type=ProjectType.team, created_by=user.id)
        s.add(project); s.flush()
        s.add(ProjectMember(project_id=project.id, user_id=user.id, role=ProjectRole.editor))
        s.commit()
        made.update(user=user.id, project=project.id)

    def add_asset(pin=False):
        with _SASession(bind=eng) as s:
            asset = Asset(id=uuid.uuid4(), project_id=made["project"], name="clip",
                          asset_type=AssetType.video, created_by=made["user"], last_version_number=3)
            s.add(asset); s.flush()
            versions = [AssetVersion(id=uuid.uuid4(), asset_id=asset.id, version_number=n,
                                     processing_status=status, created_by=made["user"])
                        for n, status in ((1, ProcessingStatus.ready), (2, ProcessingStatus.ready),
                                          (3, ProcessingStatus.processing))]
            versions[2].last_activity_at = datetime.now(timezone.utc) - timedelta(days=2)
            s.add_all(versions); s.flush()
            s.add(MediaFile(version_id=versions[2].id, file_type=FileType.video,
                            original_filename="v3.mov", mime_type="video/quicktime",
                            file_size_bytes=1000, s3_key_raw=f"raw/{versions[2].id}",
                            s3_key_processed=f"processed/{versions[2].id}/master.m3u8"))
            if pin:
                asset.current_version_id = versions[0].id
            s.commit()
            made["assets"].append(asset.id)
            return SimpleNamespace(asset=asset.id, user=made["user"], v1=versions[0].id,
                                   v2=versions[1].id, v3=versions[2].id)

    def drop_assets(asset_ids):
        with _SASession(bind=eng) as s:
            s.execute(update(Asset).where(Asset.id.in_(asset_ids)).values(current_version_id=None))
            version_ids = [v for (v,) in s.query(AssetVersion.id).filter(
                AssetVersion.asset_id.in_(asset_ids))]
            s.query(MediaFile).filter(MediaFile.version_id.in_(version_ids)).delete()
            s.query(ActivityLog).filter(ActivityLog.asset_id.in_(asset_ids)).delete()
            s.query(AssetVersion).filter(AssetVersion.id.in_(version_ids)).delete()
            s.query(Asset).filter(Asset.id.in_(asset_ids)).delete()
            s.commit()

    yield SimpleNamespace(engine=eng, add_asset=add_asset, drop_assets=drop_assets)

    drop_assets(made["assets"])
    with _SASession(bind=eng) as s:
        s.query(ActivityLog).filter(ActivityLog.user_id == made["user"]).delete()
        s.query(ProjectMember).filter(ProjectMember.project_id == made["project"]).delete()
        s.query(Project).filter(Project.id == made["project"]).delete()
        s.query(User).filter(User.id == made["user"]).delete()
        s.commit()
    eng.dispose()


def _ready_step(step, session, asset, meanwhile=lambda: None):
    """v3 becomes ready on `session`: the real `process_asset` with the encode
    stubbed out, or the real sweep finding v3's output already written.
    `meanwhile` runs where another request can come in: during the encode,
    or before the sweep. Returns what it did, a database error included."""
    from celery.exceptions import Retry
    from apps.api.tasks import cleanup_tasks, transcode_tasks

    with patch.object(session, "close"), \
         patch.object(cleanup_tasks, "_clear_stuck_requeue_attempts"), \
         patch.object(transcode_tasks, "_publish_event"), \
         patch.object(transcode_tasks, "_notify_webhook"):
        if step == "transcode":
            task = transcode_tasks.process_asset
            task = getattr(task, "_get_current_object", lambda: task)()
            retried = []
            task.push_request(retries=0, called_directly=False)
            try:
                with patch.object(transcode_tasks, "SessionLocal", return_value=session), \
                     patch.object(transcode_tasks, "get_s3_client", return_value=MagicMock()), \
                     patch.object(transcode_tasks, "_process_video",
                                  side_effect=lambda *a, **k: meanwhile()), \
                     patch.object(transcode_tasks, "_record_derived_size"), \
                     patch.object(task, "retry",
                                  side_effect=lambda exc=None, **k: retried.append(exc) or Retry()):
                    try:
                        task.run(str(asset.asset), str(asset.v3))
                    except Retry:
                        return f"retry after {type(getattr(retried[0], 'orig', retried[0])).__name__}"
            finally:
                task.pop_request()
        else:
            with patch.object(cleanup_tasks.settings, "stuck_processing_timeout_hours", 6), \
                 patch.object(cleanup_tasks, "SessionLocal", return_value=session), \
                 patch("apps.api.tasks.celery_app.send_task_safe"):
                meanwhile()
                try:
                    cleanup_tasks.requeue_stuck_processing()
                except Exception as exc:  # what a deadlock does to the sweep
                    session.rollback()
                    return type(getattr(exc, "orig", exc)).__name__
    return "ready"


def _race_state(race, asset):
    """v3's status and whether it is deleted, the live version numbers and
    the setting, as another connection sees them."""
    from apps.api.models.asset import Asset, AssetVersion

    with _SASession(bind=race.engine) as s:
        v3 = s.get(AssetVersion, asset.v3)
        live = [n for (n,) in s.query(AssetVersion.version_number).filter(
            AssetVersion.asset_id == asset.asset, AssetVersion.deleted_at.is_(None),
        ).order_by(AssetVersion.version_number)]
        pin = s.get(Asset, asset.asset).current_version_id
        return v3.processing_status.value, v3.deleted_at is not None, live, pin


def _delete_door(door, session, asset, version_id, hold=False):
    """Delete a version through one of the two doors. With `hold`, the
    delete is left uncommitted and the function that commits it returned."""
    from fastapi import HTTPException
    from apps.api.models.user import User
    from apps.api.services import admin_panel
    import apps.api.routers.assets as assets_module

    actor = session.get(User, asset.user)
    release = session.commit
    if door == "version switcher":
        if hold:
            session.commit = lambda: session.flush()
        try:
            assets_module.delete_asset_version(asset.asset, version_id, db=session,
                                               current_user=actor)
        except HTTPException as exc:
            session.rollback()
            return exc.status_code
    else:
        targets = admin_panel.resolve_targets(session, [], [], [version_id])
        try:
            admin_panel.check_gate(session, targets, 1, None)
        except admin_panel.DeleteGate as exc:
            session.rollback()
            return exc.status_code
        admin_panel.bulk_soft_delete(session, targets, actor)
        if not hold:
            session.commit()
    return release if hold else 200


def _waits_on_a_lock(engine, pid, timeout=5.0):
    """Whether the backend `pid` comes to wait on a lock within `timeout`."""
    import time
    from sqlalchemy import text

    with engine.connect() as conn:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if conn.execute(text("SELECT wait_event_type FROM pg_stat_activity WHERE pid = :p"),
                            {"p": pid}).scalar() == "Lock":
                return True
            time.sleep(0.02)
    return False


@pytest.mark.parametrize("door", ["version switcher", "storage page"])
@pytest.mark.parametrize("step", ["transcode", "sweep"])
def test_a_newer_version_deleted_while_it_becomes_ready_waits_and_ends_nothing(ready_race, step, door):
    """v1 is set, and v3 is deleted during its encode, the delete still open
    when v3 becomes ready. The ready step waits for the asset's row, and then
    reads v3 as deleted: the setting stays. Without the wait it read v3 as
    live from before the delete and ended the setting, so the asset fell
    back to v2."""
    import threading
    from sqlalchemy.orm import Session

    asset = ready_race.add_asset(pin=True)
    deleter = Session(bind=ready_race.engine, autoflush=False)
    readier = Session(bind=ready_race.engine, autoflush=False)  # as SessionLocal
    opened, release, outcome = threading.Event(), [], []

    def delete():
        release.append(_delete_door(door, deleter, asset, asset.v3, hold=True))
        opened.set()

    racer = threading.Thread(target=lambda: outcome.append(_ready_step(step, readier, asset, delete)))
    try:
        racer.start()
        assert opened.wait(10), "the delete was never opened"
        racer.join(timeout=1.0)
        assert racer.is_alive(), f"it did not wait: {outcome}"
        release[0]()
        racer.join(timeout=10.0)
        assert outcome == ["ready"]
    finally:
        deleter.rollback(); readier.rollback()
        deleter.close(); readier.close()
    assert _race_state(ready_race, asset) == ("ready", True, [1, 2], asset.v1)


@pytest.mark.parametrize("door", ["version switcher", "storage page"])
@pytest.mark.parametrize("step", ["transcode", "sweep"])
def test_a_version_becoming_ready_and_its_delete_do_not_deadlock(ready_race, step, door):
    """The order of the review of #616: v1 is set, v3 becomes ready, and its
    delete starts while the ready step writes v3's row. The ready step holds
    the asset's row by then, so the delete waits for it and both go through.
    Taking v3's row first deadlocked, with the transcode retrying a full
    encode of a version in the trash. On a session that flushes before every
    query, as the reviewer's did: the workers' sessions do not, and the order
    must not depend on that."""
    import threading
    from sqlalchemy import event, text
    from sqlalchemy.orm import Session
    from apps.api.models.asset import AssetVersion, ProcessingStatus

    asset = ready_race.add_asset(pin=True)
    deleter = Session(bind=ready_race.engine, autoflush=False)
    readier = Session(bind=ready_race.engine, autoflush=True)
    wrote_v3, deleter_pid, outcome = threading.Event(), [], {}

    @event.listens_for(readier, "after_flush")
    def hold_until_the_delete_waits(session, _ctx):
        if any(isinstance(o, AssetVersion) and o.id == asset.v3
               and o.processing_status == ProcessingStatus.ready for o in session.dirty):
            wrote_v3.set()
            for _ in range(200):
                if deleter_pid:
                    break
                threading.Event().wait(0.02)
            outcome["delete waited"] = _waits_on_a_lock(ready_race.engine, deleter_pid[0])

    def delete():
        deleter_pid.append(deleter.execute(text("SELECT pg_backend_pid()")).scalar())
        try:
            outcome["delete"] = _delete_door(door, deleter, asset, asset.v3)
        except Exception as exc:
            deleter.rollback()
            outcome["delete"] = type(getattr(exc, "orig", exc)).__name__

    ready = threading.Thread(target=lambda: outcome.setdefault(
        "ready", _ready_step(step, readier, asset)))
    try:
        ready.start()
        assert wrote_v3.wait(10), "the ready step never wrote v3"
        racer = threading.Thread(target=delete)
        racer.start()
        ready.join(30); racer.join(30)
        assert not ready.is_alive() and not racer.is_alive()
    finally:
        deleter.rollback(); readier.rollback()
        deleter.close(); readier.close()
    if door == "version switcher":
        assert outcome == {"delete waited": True, "ready": "ready", "delete": 200}
        # v3 was ready while live, so it ended the setting; deleting it does
        # not bring the setting back.
        assert _race_state(ready_race, asset) == ("ready", True, [1, 2], None)
    else:
        # The Storage page then sees v3 as the version the asset shows, which
        # it deletes only with the whole file.
        assert outcome == {"delete waited": True, "ready": "ready", "delete": 409}
        assert _race_state(ready_race, asset) == ("ready", False, [1, 2, 3], None)


@pytest.mark.parametrize("step", ["transcode", "sweep"])
def test_a_newer_version_ready_while_a_setting_is_still_open_ends_it(ready_race, step):
    """A `PUT` setting v1 is not committed yet when v3 becomes ready. The
    ready step waits for it and then ends it. Without the wait it read the
    asset as it was before the `PUT`, found nothing to end, and v1 stayed set
    with a newer version ready."""
    from sqlalchemy.orm import Session

    asset = ready_race.add_asset()
    setter = Session(bind=ready_race.engine, autoflush=False)
    readier = Session(bind=ready_race.engine, autoflush=False)
    try:
        release = setter.commit
        setter.commit = lambda: setter.flush()  # hold the setting open
        assert _put_on(setter, {"asset": asset.asset, "user": asset.user}, asset.v1) == 200
        assert _second_waits_for_first(lambda: _ready_step(step, readier, asset), release) == "ready"
    finally:
        setter.rollback(); readier.rollback()
        setter.close(); readier.close()
    assert _race_state(ready_race, asset) == ("ready", False, [1, 2, 3], None)


@pytest.mark.parametrize("lower_set", [True, False], ids=["both set", "lower not set"])
def test_the_sweep_takes_its_assets_in_the_order_the_storage_page_does(ready_race, lower_set):
    """The sweep marks v3 of two assets ready in one transaction, meeting the
    one with the higher id first. An editor's `PUT` holds the lower one; the
    Storage page, deleting v2 of both, waits for it, and the sweep comes
    next. The sweep takes both assets in id order before anything else, so
    it waits behind the Storage page holding nothing, and all three go
    through. Taking the higher one first, as the versions came, held what
    the Storage page wanted next. Also when the lower one has no version set
    before the `PUT`: the sweep takes every asset it will touch, not only
    those with a setting."""
    import threading
    from sqlalchemy import update
    from apps.api.models.asset import Asset
    from sqlalchemy import text
    from sqlalchemy.orm import Session
    from apps.api.models.user import User
    from apps.api.services import admin_panel
    from apps.api.tasks import cleanup_tasks

    def order_met():
        """The assets in the order the sweep meets them, from a sweep rolled back."""
        met = []
        with _SASession(bind=ready_race.engine, autoflush=False) as s, \
             patch.object(cleanup_tasks, "newer_version_ready",
                          side_effect=lambda _db, v: met.append(v.asset_id)), \
             patch.object(cleanup_tasks, "_clear_stuck_requeue_attempts"), \
             patch("apps.api.tasks.celery_app.send_task_safe"):
            cleanup_tasks._requeue_stuck_processing(s, 6)
            s.rollback()
        return met

    def heap_order(lower, higher):
        """The two assets in the order a seq scan of `assets` meets them."""
        with _SASession(bind=ready_race.engine) as s:
            return [i for (i,) in s.execute(
                text("SELECT id FROM assets WHERE id IN (:l, :h) ORDER BY ctid"),
                {"l": lower.asset, "h": higher.asset})]

    # Lay the assets out until the sweep meets the higher id first, the order
    # that collides with the Storage page; its rows come back in no set order.
    # The higher asset's tuple must also sit ahead of the lower one's in the
    # heap. The sweep's lock is a seq scan on a table this small, which meets
    # rows in heap order, so a lock without its ORDER BY then meets the higher
    # id first and deadlocks. With the heap in id order by chance, as the
    # setup used to leave it, the test passed without the ORDER BY. Rewriting
    # a row moves its tuple, usually after the other one on the same page, so
    # a few rewrites in turn arrange it. They cannot move it to another page,
    # and where earlier tests freed space the two rows can land on different
    # pages, so a pair that does not come round is replaced.
    for _ in range(20):
        a, b = ready_race.add_asset(), ready_race.add_asset()
        lower, higher = sorted((a, b), key=lambda x: x.asset)
        with _SASession(bind=ready_race.engine) as s:
            for asset in (higher, lower) if lower_set else (higher,):
                s.execute(update(Asset).where(Asset.id == asset.asset)
                          .values(current_version_id=asset.v1))
            s.commit()
        for i in range(4):
            if heap_order(lower, higher) == [higher.asset, lower.asset]:
                break
            with _SASession(bind=ready_race.engine) as s:
                s.execute(update(Asset).where(Asset.id == (lower if i % 2 == 0 else higher).asset)
                          .values(name=Asset.name))
                s.commit()
        met, heap = order_met(), heap_order(lower, higher)
        if met == heap == [higher.asset, lower.asset]:
            break
        ready_race.drop_assets([a.asset, b.asset])
    else:
        pytest.fail(f"no layout met the higher id first: sweep {met}, heap {heap}")

    setter = Session(bind=ready_race.engine, autoflush=False)
    sweeper = Session(bind=ready_race.engine, autoflush=False)
    admin = Session(bind=ready_race.engine, autoflush=False)
    admin_pid, outcome = [], {}

    def storage_page():
        admin_pid.append(admin.execute(text("SELECT pg_backend_pid()")).scalar())
        try:
            targets = admin_panel.resolve_targets(admin, [], [], [lower.v2, higher.v2])
            admin_panel.check_gate(admin, targets, 2, None)
            admin_panel.bulk_soft_delete(admin, targets, admin.get(User, lower.user))
            admin.commit()
            outcome["storage page"] = 200
        except Exception as exc:
            admin.rollback()
            outcome["storage page"] = type(getattr(exc, "orig", exc)).__name__

    try:
        release = setter.commit
        setter.commit = lambda: setter.flush()  # hold the editor's PUT open
        assert _put_on(setter, {"asset": lower.asset, "user": lower.user}, lower.v1) == 200
        page = threading.Thread(target=storage_page)
        page.start()
        for _ in range(500):
            if admin_pid:
                break
            threading.Event().wait(0.01)
        assert _waits_on_a_lock(ready_race.engine, admin_pid[0]), "the Storage page did not wait"
        sweep = threading.Thread(target=lambda: outcome.setdefault(
            "sweep", _ready_step("sweep", sweeper, lower)))
        sweep.start()
        sweep.join(timeout=1.0)
        assert sweep.is_alive(), f"the sweep did not wait: {outcome}"
        release()
        page.join(30); sweep.join(30)
        assert not page.is_alive() and not sweep.is_alive()
    finally:
        setter.rollback(); sweeper.rollback(); admin.rollback()
        setter.close(); sweeper.close(); admin.close()
    assert outcome == {"storage page": 200, "sweep": "ready"}
    for asset in (lower, higher):
        assert _race_state(ready_race, asset) == ("ready", False, [1, 3], None)
