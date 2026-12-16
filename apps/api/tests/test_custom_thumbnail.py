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

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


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
    # The asset, the version, the media file, then the media file again: the
    # row lock taken after the render re-reads it.
    mock_db.populate_existing.return_value = mock_db
    mock_db.with_for_update.return_value = mock_db
    mock_db.first.side_effect = [asset, version, mf, mf]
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


def test_ffmpeg_failing_is_a_422_without_its_stderr(client, auth_headers, mock_db, storage, monkeypatch, caplog):
    from packages.transcoder.thumbnail import ThumbnailError

    def boom(url, t, out):
        raise ThumbnailError(
            "The frame could not be taken from the original",
            "/tmp/ff-thumb-abc/frame.jpg: http://silo:9000/... Connection refused",
        )

    monkeypatch.setattr("packages.transcoder.thumbnail.render_frame", boom)
    asset, version, mf = _setup(mock_db)
    with caplog.at_level("WARNING", logger="apps.api.routers.thumbnails"):
        r = client.put(_url(asset, version), headers=auth_headers, json={"time_seconds": 5})
    assert r.status_code == 422
    # A fixed message for the editor; ffmpeg's words, with temp paths and the
    # storage host, go to the log.
    assert r.json()["detail"] == "The frame could not be taken from the original"
    assert "silo" not in r.text and "/tmp/" not in r.text
    assert "Connection refused" in caplog.text
    assert mf.s3_key_thumbnail_custom is None


def test_the_time_the_player_stops_at_the_end_is_accepted(client, auth_headers, mock_db, storage, monkeypatch):
    # After playing to the end currentTime equals the duration; the renderer
    # takes the last frame.
    seen = {}
    monkeypatch.setattr(
        "packages.transcoder.thumbnail.render_frame",
        lambda url, t, out: (seen.setdefault("t", t), Path(out).write_bytes(b"x")),
    )
    asset, version, _ = _setup(mock_db, duration=10.0)
    r = client.put(_url(asset, version), headers=auth_headers, json={"time_seconds": 10.0})
    assert r.status_code == 200, r.text
    assert seen["t"] == 10.0


def test_the_key_replaced_is_the_one_in_the_row_after_the_render(client, auth_headers, mock_db, storage, monkeypatch):
    # A set that ran while this one rendered stored "theirs"; the row lock
    # re-reads it, so "theirs" is deleted, not the "old" both started from.
    asset, version, mf = _setup(mock_db, custom="processed/x/thumbnail-custom-old.jpg")
    newer = MediaFile(
        id=mf.id, version_id=version.id, s3_key_raw=mf.s3_key_raw,
        s3_key_thumbnail="processed/x/thumbnail.jpg",
        s3_key_thumbnail_custom="processed/x/thumbnail-custom-theirs.jpg",
        duration_seconds=120.0,
    )
    mock_db.first.side_effect = [asset, version, mf, newer]
    monkeypatch.setattr(
        "packages.transcoder.thumbnail.render_frame",
        lambda url, t, out: Path(out).write_bytes(b"x"),
    )
    r = client.put(_url(asset, version), headers=auth_headers, json={"time_seconds": 1})
    assert r.status_code == 200, r.text
    assert storage.deleted == ["processed/x/thumbnail-custom-theirs.jpg"]
    assert newer.s3_key_thumbnail_custom == storage.put[0][0]
    mock_db.with_for_update.assert_called()


def test_the_image_endpoint_runs_in_the_threadpool():
    # ffmpeg, S3 and the database all block; an async def would hold the
    # event loop (and every SSE stream on the worker) while they run.
    import inspect
    assert not inspect.iscoroutinefunction(router_mod.set_thumbnail_from_image)
    assert not inspect.iscoroutinefunction(router_mod.set_thumbnail_from_frame)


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
        files={"file": ("cover.png", io.BytesIO(PNG_MAGIC + b"data"), "image/png")},
    )
    assert r.status_code == 200, r.text
    assert seen["src"] == PNG_MAGIC + b"data"
    assert storage.put[0][1] == b"\xff\xd8fitted"
    assert r.json()["custom"] is True


def test_the_bytes_decide_not_the_content_type(client, auth_headers, mock_db, storage, monkeypatch):
    monkeypatch.setattr(
        "packages.transcoder.thumbnail.render_image",
        lambda src, out: Path(out).write_bytes(b"\xff\xd8fitted"),
    )
    asset, version, _ = _setup(mock_db)
    # An MKV (EBML header) sent as image/png is refused before ffmpeg sees it.
    r = client.post(
        _url(asset, version, "/image"), headers=auth_headers,
        files={"file": ("cover.png", io.BytesIO(b"\x1a\x45\xdf\xa3matroska"), "image/png")},
    )
    assert r.status_code == 400
    assert storage.put == []
    # A real JPEG sent with a generic type is fine.
    asset, version, _ = _setup(mock_db)
    r = client.post(
        _url(asset, version, "/image"), headers=auth_headers,
        files={"file": ("cover", io.BytesIO(b"\xff\xd8\xff\xe0jfif"), "application/octet-stream")},
    )
    assert r.status_code == 200, r.text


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
    render_frame(str(clip), 1.5, out, local=True)
    dims = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=width,height", "-of", "csv=p=0", str(out)],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert dims == "1280,720"


@ffmpeg_missing
def test_render_frame_past_the_end_takes_the_last_frame(tmp_path):
    # The endpoint refuses a time beyond the duration; one at or just past the
    # end (the player stopped there) is the last frame, not an error.
    from packages.transcoder.thumbnail import render_frame

    clip = tmp_path / "clip.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
         "testsrc=size=320x240:rate=25:duration=1", "-pix_fmt", "yuv420p", str(clip)],
        check=True,
    )
    out = tmp_path / "t.jpg"
    render_frame(str(clip), 30, out, local=True)
    assert out.stat().st_size > 0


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


# ── Which frame comes back ───────────────────────────────────────────────────

def _make_stepped_clip(path, *, container_args=(), duration=2, gop=50):
    """25 fps, 64x64 grey, frame N at luma (N mod 40)*5+20, inside TV range (well apart, so compression
    noise cannot turn one frame into its neighbour)."""
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
         f"color=black:s=64x64:r=25:d={duration},format=gray,geq=lum='mod(N\\,40)*5+20'",
         "-c:v", "libx264", "-g", str(gop), "-keyint_min", str(gop), "-sc_threshold", "0",
         "-pix_fmt", "yuv420p", *container_args, str(path)],
        check=True,
    )


def _luma(path, vf="scale=1:1,format=gray"):
    return subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-vf", vf, "-f", "rawvideo", "-"],
        capture_output=True, check=True,
    ).stdout


def _frame_number(jpeg, clip):
    """Which of the clip's first 40 frames the thumbnail is.

    The references go through the thumbnail's own filter chain (box fit, full
    range JPEG levels), so a frame and its thumbnail have the same luma.
    """
    from packages.transcoder.ffmpeg_transcoder import _thumbnail_filter

    refs = _luma(clip, _thumbnail_filter(False, False, pick=False) + ",scale=1:1,format=gray")[:40]
    got = _luma(jpeg)[0]
    return min(range(len(refs)), key=lambda n: abs(refs[n] - got))


@pytest.mark.parametrize("time_seconds, frame", [
    (0.0, 0),
    (0.48, 12),    # on a frame boundary
    (0.5, 12),     # mid-frame: a paused player shows frame 12, not 13
    (0.519, 12),
    (0.52, 13),
    (0.5599, 13),
    (1.0399, 25),
])
def test_frame_start_snaps_down_to_the_frame_shown(time_seconds, frame):
    from packages.transcoder.thumbnail import frame_start
    assert frame_start(time_seconds, 25.0, 2.0) == pytest.approx(frame / 25)


def test_frame_start_at_or_past_the_end_is_the_last_frame():
    from packages.transcoder.thumbnail import frame_start
    assert frame_start(2.0, 25.0, 2.0) == pytest.approx(49 / 25)
    assert frame_start(9.0, 25.0, 2.0) == pytest.approx(49 / 25)
    # NTSC: 29.97 fps, 10 s is 299.7 frames, so the last is 299.
    assert frame_start(10.0, 30000 / 1001, 10.0) == pytest.approx(299 * 1001 / 30000)


def test_frame_start_without_a_frame_rate_keeps_the_time():
    from packages.transcoder.thumbnail import frame_start
    assert frame_start(1.234, 0.0, 0.0) == 1.234


@ffmpeg_missing
@pytest.mark.parametrize("time_seconds, frame", [
    (0.5, 12), (0.519, 12), (0.52, 13), (1.0399, 25), (1.9, 47),
])
def test_render_frame_returns_the_frame_a_paused_player_shows(tmp_path, time_seconds, frame):
    from packages.transcoder.thumbnail import render_frame

    clip = tmp_path / "stepped.mp4"
    _make_stepped_clip(clip)
    out = tmp_path / "t.jpg"
    render_frame(str(clip), time_seconds, out, local=True)
    assert _frame_number(out, clip) == frame % 40


@ffmpeg_missing
def test_render_frame_at_the_end_returns_the_last_frame(tmp_path):
    from packages.transcoder.thumbnail import render_frame

    clip = tmp_path / "stepped.mp4"
    _make_stepped_clip(clip)
    out = tmp_path / "t.jpg"
    render_frame(str(clip), 2.0, out, local=True)
    assert _frame_number(out, clip) == 49 % 40  # luma wraps every 40 frames


@ffmpeg_missing
@pytest.mark.parametrize("time_seconds", [3.0, 9.6, 21.0, 29.0])
def test_render_frame_in_mpeg_ts_returns_the_right_frame(tmp_path, time_seconds):
    # No index and a 10 s GOP: an input seek returns a frame from elsewhere in
    # the file, or none at all past about 20 s.
    import math
    from packages.transcoder.thumbnail import render_frame

    clip = tmp_path / "camera.mts"
    _make_stepped_clip(clip, container_args=("-f", "mpegts"), duration=30, gop=250)
    out = tmp_path / "t.jpg"
    render_frame(str(clip), time_seconds, out, local=True)
    assert _frame_number(out, clip) == math.floor(time_seconds * 25) % 40


@ffmpeg_missing
def test_render_image_refuses_a_huge_declared_picture(tmp_path):
    from packages.transcoder.thumbnail import ThumbnailError, render_image

    # A small file whose header declares 16000x16000: refused before decoding.
    src = tmp_path / "bomb.png"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=16000x16000",
         "-frames:v", "1", "-pix_fmt", "gray", str(src)],
        check=True,
    )
    assert src.stat().st_size < 20 * 1024 * 1024
    with pytest.raises(ThumbnailError, match="could not be read") as exc:
        render_image(src, tmp_path / "t.jpg")
    assert "/tmp" not in str(exc.value)


@ffmpeg_missing
def test_render_image_refuses_a_video_renamed_to_png(tmp_path):
    from packages.transcoder.thumbnail import ThumbnailError, render_image

    src = tmp_path / "cover.png"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=320x240:d=1",
         "-f", "matroska", str(src)],
        check=True,
    )
    with pytest.raises(ThumbnailError):
        render_image(src, tmp_path / "t.jpg")


@ffmpeg_missing
def test_render_image_refuses_a_video_behind_a_png_header(tmp_path):
    # The magic bytes pick the demuxer, and png_pipe takes nothing but a PNG.
    from packages.transcoder.thumbnail import ThumbnailError, render_image

    mkv = tmp_path / "v.mkv"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=320x240:d=1", str(mkv)],
        check=True,
    )
    src = tmp_path / "cover.png"
    src.write_bytes(PNG_MAGIC + mkv.read_bytes())
    with pytest.raises(ThumbnailError):
        render_image(src, tmp_path / "t.jpg")


@ffmpeg_missing
def test_render_image_reads_a_jpeg(tmp_path):
    from packages.transcoder.thumbnail import render_image

    src = tmp_path / "cover.jpg"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=blue:s=640x360",
         "-frames:v", "1", str(src)],
        check=True,
    )
    out = tmp_path / "t.jpg"
    render_image(src, out)
    assert out.stat().st_size > 0


# ── The places that show a thumbnail show the chosen one ─────────────────────

@pytest.fixture
def chosen(real_db, monkeypatch):
    """A folder link over a folder with one ready video whose thumbnail was chosen."""
    from apps.api.models.asset import Asset, AssetVersion
    from apps.api.models.folder import Folder
    from apps.api.models.project import Project, ProjectType
    from apps.api.models.share import ShareLink
    from apps.api.models.user import User

    sign = lambda key, *a, **k: f"signed:{key}"
    monkeypatch.setattr("apps.api.routers.assets.generate_presigned_get_url", sign)
    monkeypatch.setattr("apps.api.routers.share.generate_presigned_get_url", sign)

    owner = User(email=f"owner-{uuid.uuid4()}@t.local", name="owner")
    real_db.add(owner); real_db.flush()
    project = Project(name="p", project_type=ProjectType.personal, created_by=owner.id)
    real_db.add(project); real_db.flush()
    folder = Folder(project_id=project.id, name="shared", created_by=owner.id)
    real_db.add(folder); real_db.flush()
    asset = Asset(project_id=project.id, name="cut", asset_type=AssetType.video,
                  created_by=owner.id, folder_id=folder.id)
    real_db.add(asset); real_db.flush()
    version = AssetVersion(asset_id=asset.id, version_number=1, created_by=owner.id,
                           processing_status=ProcessingStatus.ready)
    real_db.add(version); real_db.flush()
    asset.current_version_id = version.id
    real_db.add(MediaFile(
        version_id=version.id, file_type="video", original_filename="cut.mov",
        mime_type="video/quicktime", file_size_bytes=1, s3_key_raw="raw/cut.mov",
        s3_key_thumbnail="processed/cut/thumbnail.jpg",
        s3_key_thumbnail_custom="processed/cut/thumbnail-custom-1.jpg",
    ))
    link = ShareLink(token=f"folder-{uuid.uuid4()}", created_by=owner.id, folder_id=folder.id)
    real_db.add(link); real_db.flush()
    return SimpleNamespace(asset=asset, folder=folder, link=link)


def test_the_project_grid_shows_the_chosen_thumbnail(real_db, chosen):
    from apps.api.routers.assets import _build_asset_response, _build_asset_responses_bulk

    assert _build_asset_response(chosen.asset, real_db).thumbnail_url == \
        "signed:processed/cut/thumbnail-custom-1.jpg"
    [bulk] = _build_asset_responses_bulk([chosen.asset], real_db)
    assert bulk.thumbnail_url == "signed:processed/cut/thumbnail-custom-1.jpg"


def test_a_folder_share_listing_shows_the_chosen_thumbnail(real_db, chosen):
    from apps.api.routers.share import get_folder_share_assets

    listing = get_folder_share_assets(
        chosen.link.token, folder_id=None, page=1, per_page=50,
        share_session=None, db=real_db, current_user=None,
    )
    data = listing if isinstance(listing, dict) else listing.model_dump()
    urls = [a["thumbnail_url"] for a in data["assets"]]
    assert urls == ["signed:processed/cut/thumbnail-custom-1.jpg"]
