"""A video version's thumbnail chosen by hand (#703).

The chosen picture lives beside the generated one (`s3_key_thumbnail_custom`),
every place that shows a thumbnail reads `MediaFile.thumbnail_key`, editors and
owners set it, and a reset is instant because the generated one was kept.
"""
import io
import subprocess
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from apps.api.models.asset import AssetType, MediaFile, ProcessingStatus
from apps.api.routers import thumbnails as router_mod


# ── The model ────────────────────────────────────────────────────────────────

def test_the_column_is_nullable():
    col = MediaFile.__table__.columns["s3_key_thumbnail_custom"]
    assert col.nullable is True


def test_thumbnail_key_prefers_the_chosen_one():
    mf = MediaFile(s3_key_thumbnail="processed/p/a/v/thumbnail.jpg")
    assert mf.thumbnail_key == "processed/p/a/v/thumbnail.jpg"
    assert mf.has_custom_thumbnail is False
    mf.s3_key_thumbnail_custom = "processed/p/a/v/thumbnail-custom-1.jpg"
    assert mf.thumbnail_key == "processed/p/a/v/thumbnail-custom-1.jpg"
    assert mf.has_custom_thumbnail is True


def test_reprocessing_leaves_the_choice_alone():
    # A transcode rewrites s3_key_thumbnail; the chosen one still wins.
    mf = MediaFile(s3_key_thumbnail="old.jpg", s3_key_thumbnail_custom="mine.jpg")
    mf.s3_key_thumbnail = "regenerated.jpg"
    assert mf.thumbnail_key == "mine.jpg"


# ── The endpoints ────────────────────────────────────────────────────────────

def _setup(mock_db, *, asset_type=AssetType.video, status=ProcessingStatus.ready,
           custom=None, duration=120.0):
    asset = SimpleNamespace(id=uuid.uuid4(), project_id=uuid.uuid4(), asset_type=asset_type)
    version = SimpleNamespace(id=uuid.uuid4(), asset_id=asset.id, processing_status=status)
    mf = MediaFile(
        version_id=version.id,
        s3_key_raw=f"raw/{asset.project_id}/{asset.id}/{version.id}/original.mov",
        s3_key_thumbnail="processed/x/thumbnail.jpg",
        s3_key_thumbnail_custom=custom,
        duration_seconds=duration,
    )
    mock_db.first.side_effect = [asset, version, mf]
    return asset, version, mf


@pytest.fixture
def storage(monkeypatch):
    calls = SimpleNamespace(put=[], deleted=[])
    monkeypatch.setattr(router_mod, "require_project_role", lambda *a, **k: None)
    monkeypatch.setattr(router_mod, "put_object", lambda key, body, **k: calls.put.append((key, body, k)))
    monkeypatch.setattr(router_mod, "delete_object", lambda key: calls.deleted.append(key))
    monkeypatch.setattr(router_mod, "generate_presigned_get_url", lambda key: f"https://s3/{key}")
    monkeypatch.setattr(router_mod, "generate_internal_presigned_get_url", lambda key: f"http://internal/{key}")
    return calls


def _url(asset, version, tail=""):
    return f"/assets/{asset.id}/versions/{version.id}/thumbnail{tail}"


def test_a_frame_becomes_the_thumbnail(client, auth_headers, mock_db, storage, monkeypatch):
    asset, version, mf = _setup(mock_db, custom="processed/x/thumbnail-custom-old.jpg")
    seen = {}

    def fake_render(url, t, out):
        seen["url"], seen["t"] = url, t
        Path(out).write_bytes(b"\xff\xd8jpeg")

    monkeypatch.setattr("packages.transcoder.thumbnail.render_frame", fake_render)
    r = client.put(_url(asset, version), headers=auth_headers, json={"time_seconds": 42.5})
    assert r.status_code == 200, r.text
    # Taken from the original, not from a stream rendition.
    assert seen == {"url": f"http://internal/{mf.s3_key_raw}", "t": 42.5}
    key, body, kwargs = storage.put[0]
    assert key.startswith(f"processed/{asset.project_id}/{asset.id}/{version.id}/thumbnail-custom-")
    assert body == b"\xff\xd8jpeg"
    assert kwargs["content_type"] == "image/jpeg"
    assert mf.s3_key_thumbnail_custom == key
    # The one it replaced goes, after the commit.
    assert storage.deleted == ["processed/x/thumbnail-custom-old.jpg"]
    assert r.json() == {"thumbnail_url": f"https://s3/{key}", "custom": True}


def test_a_new_choice_gets_a_new_key(client, auth_headers, mock_db, storage, monkeypatch):
    monkeypatch.setattr(
        "packages.transcoder.thumbnail.render_frame",
        lambda url, t, out: Path(out).write_bytes(b"x"),
    )
    keys = []
    for _ in range(2):
        asset, version, mf = _setup(mock_db)
        client.put(_url(asset, version), headers=auth_headers, json={"time_seconds": 1})
        keys.append(mf.s3_key_thumbnail_custom)
    assert keys[0] != keys[1]


def test_a_time_past_the_end_is_refused(client, auth_headers, mock_db, storage):
    asset, version, _ = _setup(mock_db, duration=10.0)
    r = client.put(_url(asset, version), headers=auth_headers, json={"time_seconds": 11})
    assert r.status_code == 422
    assert storage.put == []


def test_a_negative_time_is_refused(client, auth_headers, mock_db, storage):
    asset, version, _ = _setup(mock_db)
    r = client.put(_url(asset, version), headers=auth_headers, json={"time_seconds": -1})
    assert r.status_code == 422


def test_ffmpeg_failing_is_a_422_with_its_reason(client, auth_headers, mock_db, storage, monkeypatch):
    from packages.transcoder.thumbnail import ThumbnailError

    def boom(url, t, out):
        raise ThumbnailError("There is no frame at that time")

    monkeypatch.setattr("packages.transcoder.thumbnail.render_frame", boom)
    asset, version, mf = _setup(mock_db)
    r = client.put(_url(asset, version), headers=auth_headers, json={"time_seconds": 5})
    assert r.status_code == 422
    assert r.json()["detail"] == "There is no frame at that time"
    assert mf.s3_key_thumbnail_custom is None


@pytest.mark.parametrize("asset_type", [AssetType.image, AssetType.audio])
def test_only_a_video_takes_a_chosen_thumbnail(client, auth_headers, mock_db, storage, asset_type):
    asset, version, _ = _setup(mock_db, asset_type=asset_type)
    r = client.put(_url(asset, version), headers=auth_headers, json={"time_seconds": 1})
    assert r.status_code == 409


def test_a_version_still_processing_is_refused(client, auth_headers, mock_db, storage):
    asset, version, _ = _setup(mock_db, status=ProcessingStatus.processing)
    r = client.put(_url(asset, version), headers=auth_headers, json={"time_seconds": 1})
    assert r.status_code == 409


def test_an_unknown_asset_is_404(client, auth_headers, mock_db, storage):
    mock_db.first.side_effect = [None]
    r = client.put(f"/assets/{uuid.uuid4()}/versions/{uuid.uuid4()}/thumbnail",
                   headers=auth_headers, json={"time_seconds": 1})
    assert r.status_code == 404


def test_it_takes_an_editor(client, auth_headers, mock_db, monkeypatch):
    # Same role as renaming the asset.
    roles = []

    def require(db, project_id, user, role):
        roles.append(role)
        from fastapi import HTTPException
        raise HTTPException(status_code=403, detail="Forbidden")

    monkeypatch.setattr(router_mod, "require_project_role", require)
    asset, version, _ = _setup(mock_db)
    r = client.put(_url(asset, version), headers=auth_headers, json={"time_seconds": 1})
    assert r.status_code == 403
    from apps.api.models.project import ProjectRole
    assert roles == [ProjectRole.editor]


def test_an_uploaded_image_becomes_the_thumbnail(client, auth_headers, mock_db, storage, monkeypatch):
    seen = {}

    def fake_image(src, out):
        seen["src"] = Path(src).read_bytes()
        Path(out).write_bytes(b"\xff\xd8fitted")

    monkeypatch.setattr("packages.transcoder.thumbnail.render_image", fake_image)
    asset, version, mf = _setup(mock_db)
    r = client.post(
        _url(asset, version, "/image"), headers=auth_headers,
        files={"file": ("cover.png", io.BytesIO(b"\x89PNGdata"), "image/png")},
    )
    assert r.status_code == 200, r.text
    assert seen["src"] == b"\x89PNGdata"
    assert storage.put[0][1] == b"\xff\xd8fitted"
    assert r.json()["custom"] is True


def test_an_image_of_another_type_is_refused(client, auth_headers, mock_db, storage):
    asset, version, _ = _setup(mock_db)
    r = client.post(
        _url(asset, version, "/image"), headers=auth_headers,
        files={"file": ("cover.gif", io.BytesIO(b"GIF89a"), "image/gif")},
    )
    assert r.status_code == 400
    assert storage.put == []


def test_an_oversized_image_is_refused(client, auth_headers, mock_db, storage, monkeypatch):
    monkeypatch.setattr(router_mod, "MAX_THUMBNAIL_IMAGE_BYTES", 10)
    asset, version, _ = _setup(mock_db)
    r = client.post(
        _url(asset, version, "/image"), headers=auth_headers,
        files={"file": ("cover.jpg", io.BytesIO(b"x" * 11), "image/jpeg")},
    )
    assert r.status_code == 400
    assert storage.put == []


def test_reset_goes_back_to_the_generated_thumbnail(client, auth_headers, mock_db, storage):
    asset, version, mf = _setup(mock_db, custom="processed/x/thumbnail-custom-1.jpg")
    r = client.delete(_url(asset, version), headers=auth_headers)
    assert r.status_code == 200
    assert mf.s3_key_thumbnail_custom is None
    assert storage.deleted == ["processed/x/thumbnail-custom-1.jpg"]
    assert r.json() == {"thumbnail_url": "https://s3/processed/x/thumbnail.jpg", "custom": False}


def test_reset_without_a_choice_changes_nothing(client, auth_headers, mock_db, storage):
    asset, version, mf = _setup(mock_db)
    r = client.delete(_url(asset, version), headers=auth_headers)
    assert r.status_code == 200
    assert storage.deleted == []
    mock_db.commit.assert_not_called()


# ── Cleanup covers the chosen picture ────────────────────────────────────────

def test_purging_a_version_reclaims_the_chosen_thumbnail(monkeypatch):
    from apps.api.tasks import cleanup_tasks as ct

    reclaimed = []
    monkeypatch.setattr(ct, "_reclaim", lambda counts, kind, key: reclaimed.append((kind, key)))
    mf = SimpleNamespace(
        s3_key_raw="raw/k", s3_key_processed="processed/k", s3_key_download=None,
        s3_key_thumbnail="processed/k/thumbnail.jpg",
        s3_key_thumbnail_custom="processed/k/thumbnail-custom-1.jpg",
    )
    ct._reclaim_media_s3(mf, MagicMock())
    assert ("object", "processed/k/thumbnail-custom-1.jpg") in reclaimed


# ── The ffmpeg side, against real ffmpeg when the machine has it ─────────────

ffmpeg_missing = pytest.mark.skipif(
    subprocess.run(["which", "ffmpeg"], capture_output=True).returncode != 0,
    reason="ffmpeg not installed",
)


@ffmpeg_missing
def test_render_frame_takes_the_frame_and_fits_the_box(tmp_path):
    from packages.transcoder.thumbnail import render_frame

    clip = tmp_path / "clip.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
         "testsrc=size=1920x1080:rate=25:duration=3", "-pix_fmt", "yuv420p", str(clip)],
        check=True,
    )
    out = tmp_path / "t.jpg"
    render_frame(str(clip), 1.5, out)
    dims = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=width,height", "-of", "csv=p=0", str(out)],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert dims == "1280,720"


@ffmpeg_missing
def test_render_frame_past_the_end_says_so(tmp_path):
    from packages.transcoder.thumbnail import ThumbnailError, render_frame

    clip = tmp_path / "clip.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
         "testsrc=size=320x240:rate=25:duration=1", "-pix_fmt", "yuv420p", str(clip)],
        check=True,
    )
    with pytest.raises(ThumbnailError, match="no frame"):
        render_frame(str(clip), 30, tmp_path / "t.jpg")


@ffmpeg_missing
def test_render_image_fits_the_box(tmp_path):
    from packages.transcoder.thumbnail import render_image

    src = tmp_path / "big.png"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=red:s=3000x2000",
         "-frames:v", "1", str(src)],
        check=True,
    )
    out = tmp_path / "t.jpg"
    render_image(src, out)
    dims = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=width,height", "-of", "csv=p=0", str(out)],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert dims == "1280,854"


def test_the_picked_and_chosen_filters_differ_only_in_the_pick():
    from packages.transcoder.ffmpeg_transcoder import _thumbnail_filter

    for hdr, dv in [(False, False), (True, False), (False, True)]:
        auto = _thumbnail_filter(hdr, dv)
        chosen = _thumbnail_filter(hdr, dv, pick=False)
        assert auto.startswith("thumbnail")
        assert chosen.startswith("null")
        assert auto[len("thumbnail"):] == chosen[len("null"):]
