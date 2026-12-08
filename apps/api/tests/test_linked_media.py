"""Videos a watched folder links instead of copying: what plays them and what must leave them be.

A linked video has no original in storage. `MediaFile.linked_path` says where it is under the
media root, and the API reads it out from there (`GET /stream/linked/{id}?token=`), so these
tests check three things: that the stream is the file and nothing else, with the token as the
only key and the same path rules as every other read of the root; that a browser is only handed
what it can play as it is; and that everything that used to assume an original in storage (the
download choices, the storage figures, the purge, the watermark) copes with there being none,
and never touches the file on the server.
"""
import json
import os
import subprocess
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import jwt
import pytest
from fastapi import HTTPException
from sqlalchemy.orm import Session

from apps.api.config import settings
from apps.api.models.asset import Asset, AssetType, AssetVersion, MediaFile
from apps.api.models.media_source import WatchedFileStatus, WatchedFolderFile
from apps.api.routers.linked_stream import parse_range
from apps.api.services import downloads
from apps.api.services import linked_media as linked
from apps.api.services import media_source as source
from apps.api.tasks import cleanup_tasks as ct

BODY = bytes(range(256)) * 40  # 10 240 bytes, every byte value present
PATH = "Clients/Acme/Exports/cut.mp4"
MP4 = "mov,mp4,m4a,3gp,3g2,mj2"


# ── Fixtures and helpers ─────────────────────────────────────────────────────

@pytest.fixture
def root(tmp_path, monkeypatch):
    media = tmp_path / "media"
    (media / "Clients" / "Acme" / "Exports").mkdir(parents=True)
    (media / PATH).write_bytes(BODY)
    monkeypatch.setattr(settings, "media_source_root", str(media))
    return media


@pytest.fixture
def stream(real_db):
    """A client for the streaming route, whose database session joins the test's transaction
    through a savepoint: the route rolls its session back before it reads the file."""
    from fastapi.testclient import TestClient
    from apps.api.database import get_db

    connection = real_db.get_bind()

    def session():
        db = Session(bind=connection, join_transaction_mode="create_savepoint")
        try:
            yield db
        finally:
            db.close()

    with patch("apps.api.services.s3_service.ensure_bucket_exists"), \
         patch("apps.api.services.s3_service.get_s3_client", return_value=MagicMock()):
        from apps.api.main import app

        app.dependency_overrides[get_db] = session
        yield TestClient(app, raise_server_exceptions=False)
        app.dependency_overrides.clear()


def link(seed, project, owner, path=PATH, name="cut", derived=0, size=len(BODY)):
    """An asset whose only version is a linked file, as the importer leaves it."""
    asset = seed.asset(project, owner, name=name)
    version, media = seed.version(asset, owner, filename=os.path.basename(path), derived=derived)
    media.s3_key_raw = None
    media.linked_path = path
    media.file_size_bytes = size
    media.s3_key_thumbnail = f"processed/{project.id}/{asset.id}/{version.id}/thumbnail.jpg"
    seed.db.flush()
    return asset, version, media


def url(media, **kwargs):
    token = linked.create_linked_token(media.id, **kwargs)
    return f"/stream/linked/{media.id}?token={token}"


def fake_link(target, link_path):
    try:
        os.symlink(target, link_path)
    except (OSError, NotImplementedError):
        pytest.skip("this system does not let the test make links")


def probe(**fields):
    data = dict(
        format_name=MP4, video_codec="h264", pixel_format="yuv420p", audio_codec="aac",
        width=1920, height=1080, fps=25.0, duration_seconds=10.0,
    )
    data.update(fields)
    return linked.LinkedProbe(**data)


# ── Range header ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (None, None),
        ("", None),
        ("bytes=0-9", (0, 9)),
        ("bytes=0-0", (0, 0)),
        ("bytes=10-", (10, 99)),
        ("bytes=90-500", (90, 99)),
        ("bytes=-10", (90, 99)),
        ("bytes=-500", (0, 99)),
        ("bytes=9-0", None),
        ("bytes=-", None),
        ("bytes=0-1,5-6", None),
        ("items=0-1", None),
        ("bytes=abc", None),
    ],
)
def test_a_range_header_is_read_the_way_a_player_means_it(header, expected):
    assert parse_range(header, 100) == expected


@pytest.mark.parametrize(
    ("header", "size"),
    [("bytes=100-", 100), ("bytes=500-600", 100), ("bytes=-0", 100), ("bytes=0-", 0), ("bytes=-5", 0)],
)
def test_a_range_past_the_end_is_refused_and_says_how_long_the_file_is(header, size):
    with pytest.raises(HTTPException) as caught:
        parse_range(header, size)

    assert caught.value.status_code == 416
    assert caught.value.headers["Content-Range"] == f"bytes */{size}"


# ── Tokens ───────────────────────────────────────────────────────────────────

def test_a_token_names_the_one_file_it_was_made_for():
    media_id = uuid.uuid4()

    claims = linked.decode_linked_token(linked.create_linked_token(media_id, "cut v2.mp4"))

    assert (claims["sub"], claims["mf"], claims["dl"]) == ("linked", str(media_id), "cut v2.mp4")
    assert "dl" not in linked.decode_linked_token(linked.create_linked_token(media_id))


@pytest.mark.parametrize(
    ("make", "status"),
    [
        (lambda: linked.create_linked_token(uuid.uuid4(), expires_hours=-1), 401),
        (lambda: jwt.encode({"sub": "linked", "mf": "x"}, "another secret", algorithm="HS256"), 401),
        (lambda: "not a token", 401),
        (lambda: jwt.encode(
            {"sub": "hls", "mf": "x", "exp": datetime.now(timezone.utc) + timedelta(hours=1)},
            settings.jwt_secret, algorithm=settings.jwt_algorithm,
        ), 403),
        (lambda: jwt.encode(
            {"sub": "linked", "exp": datetime.now(timezone.utc) + timedelta(hours=1)},
            settings.jwt_secret, algorithm=settings.jwt_algorithm,
        ), 403),
    ],
    ids=["expired", "other secret", "garbage", "other kind of token", "no file in it"],
)
def test_a_token_that_is_not_valid_opens_nothing(make, status):
    with pytest.raises(linked.LinkedMediaError) as caught:
        linked.decode_linked_token(make())

    assert caught.value.status_code == status


def test_the_url_is_relative_to_the_api_and_carries_the_token():
    media_id = uuid.uuid4()

    result = linked.linked_stream_url(media_id, "cut.mp4")

    path, _, token = result.partition("?token=")
    assert path == f"/stream/linked/{media_id}"
    assert linked.decode_linked_token(token)["mf"] == str(media_id)


# ── What a browser can play as it is ─────────────────────────────────────────

@pytest.mark.parametrize(
    ("filename", "fields"),
    [
        ("a.mp4", {}),
        ("a.MP4", {}),
        ("a.mov", {}),
        ("a.m4v", {}),
        ("a.mp4", {"audio_codec": None}),
        ("a.mp4", {"audio_codec": "mp3"}),
        ("a.mp4", {"video_codec": "av1", "pixel_format": "yuv420p10le", "audio_codec": "opus"}),
        ("a.mp4", {"pixel_format": "yuvj420p"}),
        ("a.webm", {"format_name": "matroska,webm", "video_codec": "vp9", "audio_codec": "opus"}),
    ],
)
def test_what_a_browser_plays_is_accepted(filename, fields):
    assert linked.unplayable_reason(filename, probe(**fields)) is None


@pytest.mark.parametrize(
    ("filename", "fields", "mentions"),
    [
        ("a.mp4", {"video_codec": "hevc"}, "hevc"),
        ("a.mov", {"video_codec": "prores", "pixel_format": "yuv422p10le"}, "prores"),
        ("a.mp4", {"pixel_format": "yuv422p10le"}, "yuv422p10le"),
        ("a.mp4", {"audio_codec": "pcm_s16le"}, "pcm_s16le"),
        ("a.mkv", {"format_name": "matroska,webm"}, ".mkv"),
        ("a.avi", {"format_name": "avi"}, ".avi"),
        ("a.mp4", {"format_name": "matroska,webm"}, ".mp4"),
        ("a.webm", {"format_name": MP4}, ".webm"),
        ("noextension", {}, "this kind of file"),
    ],
)
def test_what_no_browser_plays_is_refused_with_the_way_out(filename, fields, mentions):
    reason = linked.unplayable_reason(filename, probe(**fields))

    assert reason and mentions in reason
    assert "copy mode" in reason


def test_the_probe_reads_the_first_picture_and_the_first_sound():
    data = {
        "format": {"format_name": MP4, "duration": "12.5"},
        "streams": [
            {"codec_type": "video", "codec_name": "mjpeg", "disposition": {"attached_pic": 1}},
            {
                "codec_type": "video", "codec_name": "h264", "pix_fmt": "yuv420p",
                "width": 1920, "height": 1080, "r_frame_rate": "30000/1001",
            },
            {"codec_type": "audio", "codec_name": "aac"},
        ],
    }

    result = linked.parse_probe(data)

    assert (result.video_codec, result.audio_codec, result.width, result.height) == ("h264", "aac", 1920, 1080)
    assert result.duration_seconds == 12.5
    assert result.fps == pytest.approx(29.97, abs=0.001)


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"streams": []},
        {"streams": [{"codec_type": "audio", "codec_name": "aac"}]},
        {"streams": [{"codec_type": "video", "codec_name": "mjpeg", "disposition": {"attached_pic": 1}}]},
    ],
)
def test_a_file_without_a_picture_is_refused(data):
    with pytest.raises(linked.LinkedMediaError, match="no video"):
        linked.parse_probe(data)


def test_a_probe_with_nothing_usable_in_it_gives_zeros_and_no_crash():
    result = linked.parse_probe({
        "format": {"duration": "N/A"},
        "streams": [{"codec_type": "video", "codec_name": "h264", "r_frame_rate": "0/0", "width": "wide"}],
    })

    assert (result.width, result.fps, result.duration_seconds, result.audio_codec) == (0, 0.0, 0.0, None)


def test_the_tools_are_given_the_open_file_and_never_a_path(root, monkeypatch):
    seen = {}

    def fake_run(args, **kwargs):
        seen["args"], seen["kwargs"] = args, kwargs
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps({"streams": []}).encode(), stderr=b"")

    monkeypatch.setattr(linked.subprocess, "run", fake_run)
    with source.open_source_file(PATH) as src:
        linked.run_ffprobe(src)

        # ffmpeg's own `fd:N` refuses a descriptor given in the URL, so the child opens the
        # inherited one through /proc, which ffprobe seeks in like any file.
        assert seen["args"][-1] == f"/proc/self/fd/{src.fileno()}"
        if os.name == "posix":
            assert seen["kwargs"]["pass_fds"] == (src.fileno(),)
    assert not any(str(root) in part or PATH in part for part in seen["args"])
    assert seen["kwargs"]["stdin"] == subprocess.DEVNULL


@pytest.mark.parametrize(
    "outcome",
    [
        subprocess.CompletedProcess([], 1, stdout=b"", stderr=b"broken"),
        subprocess.CompletedProcess([], 0, stdout=b"not json", stderr=b""),
        subprocess.CompletedProcess([], 0, stdout=b"[]", stderr=b""),
        subprocess.TimeoutExpired("ffprobe", 1),
        FileNotFoundError("ffprobe"),
    ],
    ids=["failed", "not json", "not an object", "too slow", "no ffprobe"],
)
def test_a_probe_that_fails_says_so_without_a_path_or_a_trace(root, monkeypatch, outcome):
    def fake_run(*_args, **_kwargs):
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(linked.subprocess, "run", fake_run)
    with source.open_source_file(PATH) as src:
        with pytest.raises(linked.LinkedMediaError) as caught:
            linked.run_ffprobe(src)

    assert str(root) not in caught.value.message and "broken" not in caught.value.message


def test_a_thumbnail_falls_back_to_the_first_frame(root, monkeypatch):
    seconds = []

    def fake_run(args, **_kwargs):
        seconds.append(args[args.index("-ss") + 1])
        if len(seconds) == 1:
            return subprocess.CompletedProcess(args, 1, stdout=b"", stderr=b"past the end")
        return subprocess.CompletedProcess(args, 0, stdout=b"\xff\xd8jpeg", stderr=b"")

    monkeypatch.setattr(linked.subprocess, "run", fake_run)
    with source.open_source_file(PATH) as src:
        assert linked.make_thumbnail(src, 40.0) == b"\xff\xd8jpeg"

    assert seconds == ["4.000", "0.000"]


# ── The stream ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("download", [False, True])
def test_a_replaced_link_never_serves_the_new_bytes_as_the_old_version(
    real_db, seed, stream, root, download,
):
    owner = seed.user()
    project = seed.project(owner)
    asset, version, media = link(seed, project, owner)
    with source.open_source_file(PATH) as src:
        size, mtime_ns = src.current_state()
        fingerprint = source.fingerprint(src, size)
    real_db.add(WatchedFolderFile(
        project_id=project.id, relative_path=PATH,
        asset_id=asset.id, version_id=version.id,
        size_bytes=size, mtime_ns=mtime_ns, fingerprint=fingerprint,
        status=WatchedFileStatus.imported,
    ))
    real_db.flush()
    options = {"download_filename": "cut.mp4"} if download else {}
    request_url = url(media, **options)
    assert stream.get(request_url).content == BODY

    # Merely touching the source must keep the existing version playable.
    os.utime(root / PATH, ns=(mtime_ns + 2_000_000_000, mtime_ns + 2_000_000_000))
    assert stream.get(request_url).content == BODY

    (root / PATH).write_bytes(b"x" * len(BODY))
    os.utime(root / PATH, ns=(mtime_ns + 4_000_000_000, mtime_ns + 4_000_000_000))
    response = stream.get(request_url, headers={"Range": "bytes=0-99"})
    assert response.status_code == 409
    assert "replaced" in response.json()["detail"]
    assert str(root) not in response.text


def test_the_whole_file_is_served_as_it_is_on_the_server(real_db, seed, stream, root):
    owner = seed.user()
    _, _, media = link(seed, seed.project(owner), owner)

    resp = stream.get(url(media))

    assert resp.status_code == 200
    assert resp.content == BODY
    assert resp.headers["content-type"] == "video/mp4"
    assert resp.headers["accept-ranges"] == "bytes"
    assert resp.headers["content-length"] == str(len(BODY))
    assert "content-disposition" not in resp.headers


@pytest.mark.parametrize(
    ("header", "start", "end"),
    [("bytes=0-99", 0, 99), ("bytes=5000-", 5000, len(BODY) - 1), ("bytes=-16", len(BODY) - 16, len(BODY) - 1)],
)
def test_a_player_can_seek(real_db, seed, stream, root, header, start, end):
    owner = seed.user()
    _, _, media = link(seed, seed.project(owner), owner)

    resp = stream.get(url(media), headers={"Range": header})

    assert resp.status_code == 206
    assert resp.content == BODY[start:end + 1]
    assert resp.headers["content-range"] == f"bytes {start}-{end}/{len(BODY)}"
    assert resp.headers["content-length"] == str(end - start + 1)


def test_a_range_past_the_end_is_a_416(real_db, seed, stream, root):
    owner = seed.user()
    _, _, media = link(seed, seed.project(owner), owner)

    resp = stream.get(url(media), headers={"Range": f"bytes={len(BODY)}-"})

    assert resp.status_code == 416
    assert resp.headers["content-range"] == f"bytes */{len(BODY)}"


def test_a_big_range_is_sent_in_several_chunks(real_db, seed, stream, root, monkeypatch):
    from apps.api.routers import linked_stream

    monkeypatch.setattr(linked_stream, "CHUNK_BYTES", 1000)
    owner = seed.user()
    _, _, media = link(seed, seed.project(owner), owner)

    assert stream.get(url(media)).content == BODY


def test_a_download_is_saved_under_the_name_in_the_token(real_db, seed, stream, root):
    owner = seed.user()
    _, _, media = link(seed, seed.project(owner), owner)

    resp = stream.get(url(media, download_filename="Acme final.mp4"))

    assert resp.status_code == 200 and resp.content == BODY
    assert resp.headers["content-disposition"].startswith("attachment")
    assert "Acme" in resp.headers["content-disposition"]


def test_a_mov_is_served_as_mp4_because_that_is_what_browsers_recognise(real_db, seed, stream, root):
    (root / "Clients" / "Acme" / "Exports" / "take.mov").write_bytes(BODY)
    owner = seed.user()
    _, _, media = link(seed, seed.project(owner), owner, path="Clients/Acme/Exports/take.mov")

    assert stream.get(url(media)).headers["content-type"] == "video/mp4"


def test_a_token_is_needed_and_it_is_for_one_file(real_db, seed, stream, root):
    owner = seed.user()
    project = seed.project(owner)
    _, _, media = link(seed, project, owner)
    _, _, other = link(seed, project, owner, name="other")

    assert stream.get(f"/stream/linked/{media.id}").status_code == 422
    assert stream.get(f"/stream/linked/{media.id}?token=nope").status_code == 401
    assert stream.get(url(other).replace(str(other.id), str(media.id), 1)).status_code == 403
    expired = linked.create_linked_token(media.id, expires_hours=-1)
    assert stream.get(f"/stream/linked/{media.id}?token={expired}").status_code == 401


@pytest.mark.parametrize("what", ["asset", "version", "project"])
def test_a_deleted_video_stops_playing(real_db, seed, stream, root, what):
    owner = seed.user()
    project = seed.project(owner)
    asset, version, media = link(seed, project, owner)
    seed.trash({"asset": asset, "version": version, "project": project}[what])

    assert stream.get(url(media)).status_code == 404


def test_a_file_that_is_not_linked_is_not_served_from_the_root(real_db, seed, stream, root):
    owner = seed.user()
    _, _, media = link(seed, seed.project(owner), owner)
    media.linked_path = None
    media.s3_key_raw = "raw/x"
    real_db.flush()

    assert stream.get(url(media)).status_code == 404


def test_a_file_that_left_the_server_says_so_without_saying_where_it_was(real_db, seed, stream, root):
    owner = seed.user()
    _, _, media = link(seed, seed.project(owner), owner)
    (root / PATH).unlink()

    resp = stream.get(url(media))

    assert resp.status_code == 404
    assert "no longer on the server" in resp.json()["detail"]
    assert "Acme" not in resp.text and str(root) not in resp.text


def test_no_media_root_is_a_readable_error_and_not_a_crash(real_db, seed, stream, root, monkeypatch):
    owner = seed.user()
    _, _, media = link(seed, seed.project(owner), owner)
    monkeypatch.setattr(settings, "media_source_root", "")

    resp = stream.get(url(media))

    assert resp.status_code in (404, 503)
    assert str(root) not in resp.text


@pytest.mark.parametrize(
    "bad",
    [
        "../secret.mp4",
        "Clients/../../secret.mp4",
        "/etc/passwd",
        "..\\secret.mp4",
        "Clients/Acme/Exports/../../../secret.mp4",
        "",
    ],
)
def test_a_path_that_was_edited_in_the_database_cannot_leave_the_root(real_db, seed, stream, root, bad, tmp_path):
    (tmp_path / "secret.mp4").write_bytes(b"top secret")
    owner = seed.user()
    _, _, media = link(seed, seed.project(owner), owner)
    media.linked_path = bad
    real_db.flush()

    resp = stream.get(url(media))

    assert resp.status_code in (400, 404)
    assert b"top secret" not in resp.content


def test_a_link_in_the_file_name_is_not_followed(real_db, seed, stream, root, tmp_path):
    (tmp_path / "secret.mp4").write_bytes(b"top secret")
    fake_link(tmp_path / "secret.mp4", root / "Clients" / "Acme" / "Exports" / "shortcut.mp4")
    owner = seed.user()
    _, _, media = link(seed, seed.project(owner), owner, path="Clients/Acme/Exports/shortcut.mp4")

    resp = stream.get(url(media))

    assert resp.status_code == 400
    assert b"top secret" not in resp.content


def test_a_link_in_a_folder_of_the_path_is_not_followed(real_db, seed, stream, root, tmp_path):
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "cut.mp4").write_bytes(b"top secret")
    fake_link(tmp_path / "elsewhere", root / "Clients" / "Acme" / "Via")
    owner = seed.user()
    _, _, media = link(seed, seed.project(owner), owner, path="Clients/Acme/Via/cut.mp4")

    resp = stream.get(url(media))

    assert resp.status_code == 400
    assert b"top secret" not in resp.content


# ── The asset routes hand the stream out ─────────────────────────────────────

def test_the_player_is_given_the_linked_stream_where_it_used_to_get_the_ladder(real_db, seed, as_user, root):
    owner = seed.user()
    asset, _, media = link(seed, seed.project(owner), owner)

    resp = as_user(owner).get(f"/assets/{asset.id}/stream")

    assert resp.status_code == 200
    assert resp.json()["url"].startswith(f"/stream/linked/{media.id}?token=")


def test_a_download_of_a_linked_video_is_the_file_on_the_server(real_db, seed, as_user, root):
    owner = seed.user()
    asset, _, media = link(seed, seed.project(owner), owner)
    client = as_user(owner)

    options = client.get(f"/assets/{asset.id}/downloads")
    resp = client.get(f"/assets/{asset.id}/stream", params={"download": "true"})

    assert options.status_code == 200
    [only] = options.json()
    assert only["id"] == "original" and only["size_bytes"] == len(BODY)
    path, _, token = resp.json()["url"].partition("?token=")
    assert path == f"/stream/linked/{media.id}"
    assert linked.decode_linked_token(token)["dl"].endswith(".mp4")


def test_the_original_of_a_linked_video_is_not_looked_up_in_storage(real_db, seed, root, monkeypatch):
    owner = seed.user()
    _, _, media = link(seed, seed.project(owner), owner)
    asked = []
    monkeypatch.setattr(downloads, "head_object_size", lambda key: asked.append(key))

    choices = downloads.download_choices(AssetType.video, media, allow_original=True)
    downloads.describe_choices(AssetType.video, media, choices)

    assert [(c.id, c.s3_key, c.size_bytes) for c in choices] == [("original", None, len(BODY))]
    assert asked == []


# ── Storage figures ──────────────────────────────────────────────────────────

def test_a_linked_original_is_not_counted_as_stored(real_db, seed, as_user):
    owner = seed.user()
    admin = seed.user(superadmin=True)
    project = seed.project(owner, name="mixed")
    seed.media(project, owner, name="copied", original=3_000, derived=1_000)
    link(seed, project, owner, size=50_000_000, derived=200)
    client = as_user(admin)

    body = client.get("/admin/storage").json()

    row = next(r for r in body["projects"] if r["project_id"] == str(project.id))
    assert row["total_bytes"] == 3_000 + 1_000 + 200


# ── Purging ──────────────────────────────────────────────────────────────────

def test_purging_a_linked_version_removes_its_thumbnail_and_leaves_the_file_alone(real_db, seed, root, s3):
    owner = seed.user()
    _, version, media = link(seed, seed.project(owner), owner)
    thumbnail = media.s3_key_thumbnail
    counts = ct.PurgeCounts()

    ct._purge_version(real_db, version.id, counts)

    assert real_db.query(MediaFile).filter_by(version_id=version.id).count() == 0
    assert s3["delete_object"] == [thumbnail]
    assert s3["abort"] == []
    assert (root / PATH).read_bytes() == BODY


def test_discarding_a_linked_version_does_not_touch_the_server_file(real_db, seed, root, s3):
    owner = seed.user()
    _, version, _ = link(seed, seed.project(owner), owner)

    ct._dispose_version_files(real_db, version)

    assert version.deleted_at is not None
    assert (root / PATH).read_bytes() == BODY


def test_a_failed_linked_version_never_counts_as_holding_a_master(real_db, seed, root, monkeypatch):
    owner = seed.user()
    _, version, _ = link(seed, seed.project(owner), owner)
    monkeypatch.setattr(ct, "head_object_size", lambda key: pytest.fail("asked storage about a linked file"))

    assert ct._holds_a_master(real_db, version) is False


# ── What cannot be done to a linked video ────────────────────────────────────

def test_a_watermark_cannot_be_burned_into_a_linked_video(real_db, seed, as_user, root):
    owner = seed.user()
    asset, _, _ = link(seed, seed.project(owner), owner)

    resp = as_user(owner).post(f"/assets/{asset.id}/apply-watermark")

    assert resp.status_code == 409
    assert "copy mode" in resp.json()["detail"]


def test_the_transcoder_leaves_a_linked_video_alone(real_db, seed, root, monkeypatch):
    from apps.api.tasks import transcode_tasks

    owner = seed.user()
    asset, version, _ = link(seed, seed.project(owner), owner)
    monkeypatch.setattr(transcode_tasks, "SessionLocal", lambda: real_db)
    monkeypatch.setattr(real_db, "close", lambda: None)
    monkeypatch.setattr(
        transcode_tasks, "download_file", lambda *a, **k: pytest.fail("downloaded a linked file"),
        raising=False,
    )

    transcode_tasks.process_asset.run(str(asset.id), str(version.id))

    real_db.expire_all()
    assert real_db.get(AssetVersion, version.id).processing_status.value == "ready"
    assert real_db.get(Asset, asset.id) is not None


# ── The timecode of the EDL export ───────────────────────────────────────────

def test_the_start_timecode_of_a_linked_video_is_read_from_the_server_file(root, monkeypatch):
    from types import SimpleNamespace

    from apps.api.routers import comments
    from apps.api.services import s3_service

    media = SimpleNamespace(id=uuid.uuid4(), s3_key_raw=None, linked_path=PATH)
    probed = []

    def fake_probe(src, timeout):
        probed.append(src.relative_path)
        return {"streams": [{"codec_type": "video", "tags": {"timecode": "01:00:00:00"}}]}

    monkeypatch.setattr(linked, "run_ffprobe", fake_probe)
    monkeypatch.setattr(
        s3_service, "generate_internal_presigned_get_url",
        lambda *a, **k: pytest.fail("looked for the original in storage"),
    )

    assert comments._probe_source_timecode(media, SimpleNamespace(timebase=25)) == "01:00:00:00"
    assert probed == [PATH]


def test_a_linked_video_that_cannot_be_read_falls_back_to_the_default_timecode(root, monkeypatch):
    from types import SimpleNamespace

    from apps.api.routers import comments

    (root / PATH).unlink()
    media = SimpleNamespace(id=uuid.uuid4(), s3_key_raw=None, linked_path=PATH)

    assert comments._probe_source_timecode(media, SimpleNamespace(timebase=25)) is None
