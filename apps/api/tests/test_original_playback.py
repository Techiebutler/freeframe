"""Direct playback of the uploaded file when the browser and link allow it.

The server's only decision is who may be offered the master. It hands the
player a presigned URL and the file's average bitrate; the browser decides
whether it can decode it, and the player's own measurements decide whether the
connection can carry it. These tests pin the policy and the payload.
"""
import uuid

import pytest
from unittest.mock import MagicMock, patch

from apps.api.models.asset import AssetType, ProcessingStatus


def _media_file(**overrides):
    fields = dict(
        version_id=uuid.uuid4(),
        s3_key_raw="raw/p/a/v/original.mp4",
        s3_key_processed="processed/p/a/v",
        s3_key_download=None,
        s3_key_thumbnail=None,
        original_filename="Hero Spot.mp4",
        mime_type="video/mp4",
        file_size_bytes=500_000_000,
        duration_seconds=80.0,
        width=2206,
        height=946,
        timeline_offset_seconds=0.0,
        audio_codec="aac",
    )
    fields.update(overrides)
    return MagicMock(**fields)


def _asset(asset_type=AssetType.video, **overrides):
    fields = dict(
        id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        asset_type=asset_type,
        name="Hero Spot",
        deleted_at=None,
    )
    fields.update(overrides)
    asset = MagicMock(**fields)
    # `name=` is a special MagicMock argument (its repr name), not an attribute.
    asset.name = fields["name"]
    return asset


def _source(db, asset, media_file, user=None):
    from apps.api.services.playback import original_stream_source
    return original_stream_source(db, asset, media_file, user)


# ─────────────────────────────────── the policy

@patch("apps.api.services.playback.generate_presigned_get_url")
@patch("apps.api.services.downloads.get_project_member", return_value=MagicMock())
def test_a_project_member_is_offered_the_original(
    _member, mock_presign, mock_db,
):
    mock_presign.return_value = "https://s3.example/original.mp4?sig=x"

    source = _source(mock_db, _asset(), _media_file(), user=MagicMock(id=uuid.uuid4()))

    assert source is not None
    assert source.url == "https://s3.example/original.mp4?sig=x"
    assert source.content_type == "video/mp4"
    assert source.size_bytes == 500_000_000
    assert source.duration_seconds == 80.0
    # 500 MB over 80 s.
    assert source.bitrate_bps == 50_000_000
    assert (source.width, source.height) == (2206, 946)
    mock_presign.assert_called_once()
    assert mock_presign.call_args[0][0] == "raw/p/a/v/original.mp4"
    assert mock_presign.call_args.kwargs["expires_in"] == 24 * 60 * 60


@patch("apps.api.services.playback.generate_presigned_get_url")
@patch("apps.api.services.downloads.get_allow_original_downloads", return_value=False)
@patch("apps.api.services.downloads.get_project_member", return_value=None)
def test_an_outsider_is_refused_where_original_downloads_are_off(
    _member, _allow, mock_presign, mock_db,
):
    assert _source(mock_db, _asset(), _media_file(), user=None) is None
    mock_presign.assert_not_called()


@patch("apps.api.services.playback.generate_presigned_get_url")
@patch("apps.api.services.downloads.get_allow_original_downloads", return_value=True)
@patch("apps.api.services.downloads.get_project_member", return_value=None)
def test_an_outsider_gets_it_where_original_downloads_are_on(
    _member, _allow, mock_presign, mock_db,
):
    mock_presign.return_value = "https://s3.example/original.mp4?sig=x"

    source = _source(mock_db, _asset(), _media_file(), user=None)

    assert source is not None
    assert source.url.startswith("https://s3.example/")
    assert source.timeline_offset_seconds == 0.0
    assert source.audio_codec == "aac"


@patch("apps.api.services.playback.generate_presigned_get_url")
@patch("apps.api.services.downloads.get_project_member", return_value=MagicMock())
def test_the_measured_timeline_offset_is_carried_to_the_player(
    _member, mock_presign, mock_db,
):
    mock_presign.return_value = "https://s3.example/original.mp4?sig=x"

    source = _source(
        mock_db, _asset(), _media_file(timeline_offset_seconds=-2.9768),
        user=MagicMock(),
    )

    assert source is not None
    assert source.timeline_offset_seconds == -2.9768


@pytest.mark.parametrize("codec", ["ac3", "eac3", "dts", "truehd", "pcm_s32be", "pcm_f32be"])
@patch("apps.api.services.playback.generate_presigned_get_url")
@patch("apps.api.services.downloads.get_project_member", return_value=MagicMock())
def test_a_master_whose_audio_the_browser_cannot_decode_is_not_offered(
    _member, mock_presign, mock_db, codec,
):
    source = _source(mock_db, _asset(), _media_file(audio_codec=codec), user=MagicMock())

    assert source is None
    mock_presign.assert_not_called()


@patch("apps.api.services.playback.generate_presigned_get_url")
@patch("apps.api.services.downloads.get_project_member", return_value=MagicMock())
def test_a_master_without_a_measured_audio_codec_is_not_offered(
    _member, mock_presign, mock_db,
):
    source = _source(
        mock_db, _asset(),
        _media_file(timeline_offset_seconds=0.0, audio_codec=None),
        user=MagicMock(),
    )

    assert source is None
    mock_presign.assert_not_called()


@patch("apps.api.services.playback.generate_presigned_get_url")
@patch("apps.api.services.downloads.get_project_member", return_value=MagicMock())
def test_a_master_without_a_measured_timeline_is_not_offered(
    _member, mock_presign, mock_db,
):
    source = _source(
        mock_db, _asset(), _media_file(timeline_offset_seconds=None), user=MagicMock(),
    )

    assert source is None
    mock_presign.assert_not_called()


@patch("apps.api.services.playback.generate_presigned_get_url")
@patch("apps.api.services.downloads.get_project_member", return_value=MagicMock())
def test_a_master_with_no_audio_track_is_offered(_member, mock_presign, mock_db):
    mock_presign.return_value = "https://s3.example/original.mp4?sig=x"

    source = _source(mock_db, _asset(), _media_file(audio_codec=""), user=MagicMock())

    assert source is not None
    assert source.audio_codec == ""


@patch("apps.api.services.playback.generate_presigned_get_url")
@patch("apps.api.services.downloads.get_project_member", return_value=MagicMock())
def test_only_video_is_a_direct_play_source(_member, mock_presign, mock_db):
    for asset_type in (AssetType.image, AssetType.audio, AssetType.image_carousel):
        assert _source(mock_db, _asset(asset_type), _media_file(), user=MagicMock()) is None
    mock_presign.assert_not_called()


@patch("apps.api.services.playback.generate_presigned_get_url")
@patch("apps.api.services.downloads.get_project_member", return_value=MagicMock())
def test_a_version_with_no_raw_key_is_not_offered(_member, mock_presign, mock_db):
    source = _source(mock_db, _asset(), _media_file(s3_key_raw=None), user=MagicMock())
    assert source is None
    mock_presign.assert_not_called()


@patch("apps.api.services.playback.generate_presigned_get_url")
@patch("apps.api.services.downloads.get_project_member", return_value=MagicMock())
def test_an_unknown_duration_leaves_the_bitrate_unset(_member, mock_presign, mock_db):
    mock_presign.return_value = "https://s3.example/original.mp4?sig=x"

    source = _source(
        mock_db, _asset(), _media_file(duration_seconds=None), user=MagicMock(),
    )

    assert source is not None
    assert source.bitrate_bps is None


# ─────────────────────────────────── the stream endpoints

def _video_asset(mock_db, media_file):
    """The three `first()` answers `_ready_media_file` asks for, in order."""
    mock_db.order_by.return_value = mock_db

    asset = _asset()
    version = MagicMock()
    version.id = media_file.version_id
    version.asset_id = asset.id
    version.processing_status = ProcessingStatus.ready
    version.deleted_at = None

    mock_db.first.side_effect = [asset, version, media_file]
    return asset


@patch("apps.api.services.playback.generate_presigned_get_url")
@patch("apps.api.routers.assets.require_asset_access")
@patch("apps.api.services.downloads.get_project_member", return_value=MagicMock())
def test_the_asset_stream_response_carries_the_original(
    _member, _access, mock_presign, client, mock_db, auth_headers,
):
    media_file = _media_file()
    asset = _video_asset(mock_db, media_file)
    mock_presign.return_value = "https://s3.example/original.mp4?sig=x"

    response = client.get(f"/assets/{asset.id}/stream", headers=auth_headers)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["url"].startswith("/stream/hls/master.m3u8?token=")
    assert body["original"]["url"] == "https://s3.example/original.mp4?sig=x"
    assert body["original"]["bitrate_bps"] == 50_000_000


@patch("apps.api.services.playback.generate_presigned_get_url")
@patch("apps.api.routers.assets.require_asset_access")
@patch("apps.api.services.downloads.get_project_member", return_value=MagicMock())
def test_a_download_request_does_not_carry_a_playback_original(
    _member, _access, mock_presign, client, mock_db, auth_headers,
):
    media_file = _media_file()
    asset = _video_asset(mock_db, media_file)
    mock_presign.return_value = "https://s3.example/download.mp4?sig=x"

    response = client.get(
        f"/assets/{asset.id}/stream?download=true", headers=auth_headers,
    )

    assert response.status_code == 200, response.text
    assert response.json()["original"] is None


@patch("apps.api.services.playback.generate_presigned_get_url")
@patch("apps.api.routers.share.validate_asset_in_share")
@patch("apps.api.routers.share._log_share_activity")
@patch("apps.api.routers.share._get_latest_media_file")
@patch("apps.api.routers.share._get_asset")
@patch("apps.api.routers.share.validate_share_link_with_session")
@patch("apps.api.services.downloads.get_allow_original_downloads", return_value=True)
@patch("apps.api.services.downloads.get_project_member", return_value=None)
def test_the_share_stream_response_carries_the_original_where_allowed(
    _member, _allow, mock_validate, mock_get_asset, mock_get_media,
    _log, _in_share, mock_presign, client, mock_db,
):
    asset_id = uuid.uuid4()
    link = MagicMock(id=uuid.uuid4(), asset_id=asset_id, allow_download=True, permission="view")
    mock_validate.return_value = link

    asset = _asset(id=asset_id)
    mock_get_asset.return_value = asset
    mock_get_media.return_value = _media_file()
    mock_presign.return_value = "https://s3.example/original.mp4?sig=x"

    response = client.get(f"/share/some-token/stream/{asset_id}")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["original"]["url"] == "https://s3.example/original.mp4?sig=x"
    assert body["original"]["bitrate_bps"] == 50_000_000


@patch("apps.api.routers.share._log_share_activity")
@patch("apps.api.services.playback.generate_presigned_get_url")
@patch("apps.api.routers.share.validate_asset_in_share")
@patch("apps.api.routers.share._get_latest_media_file")
@patch("apps.api.routers.share._get_asset")
@patch("apps.api.routers.share.validate_share_link_with_session")
@patch("apps.api.services.downloads.get_allow_original_downloads", return_value=True)
@patch("apps.api.services.downloads.get_project_member", return_value=None)
def test_a_share_view_that_receives_the_original_logs_it(
    _member, _allow, mock_validate, mock_get_asset, mock_get_media,
    _in_share, mock_presign, mock_log, client, mock_db,
):
    asset_id = uuid.uuid4()
    link = MagicMock(id=uuid.uuid4(), asset_id=asset_id, allow_download=True, permission="view")
    mock_validate.return_value = link
    mock_get_asset.return_value = _asset(id=asset_id)
    mock_get_media.return_value = _media_file()
    mock_presign.return_value = "https://s3.example/original.mp4?sig=x"

    response = client.get(f"/share/some-token/stream/{asset_id}")

    assert response.status_code == 200, response.text
    assert mock_log.call_args.kwargs["rendition"] == "original"


@patch("apps.api.routers.share._log_share_activity")
@patch("apps.api.services.playback.generate_presigned_get_url")
@patch("apps.api.routers.share.validate_asset_in_share")
@patch("apps.api.routers.share._get_latest_media_file")
@patch("apps.api.routers.share._get_asset")
@patch("apps.api.routers.share.validate_share_link_with_session")
@patch("apps.api.services.downloads.get_allow_original_downloads", return_value=True)
@patch("apps.api.services.downloads.get_project_member", return_value=None)
def test_a_view_only_share_link_is_not_given_the_original(
    _member, _allow, mock_validate, mock_get_asset, mock_get_media,
    _in_share, mock_presign, _log, client, mock_db,
):
    asset_id = uuid.uuid4()
    link = MagicMock(id=uuid.uuid4(), asset_id=asset_id, allow_download=False, permission="view")
    mock_validate.return_value = link

    mock_get_asset.return_value = _asset(id=asset_id)
    mock_get_media.return_value = _media_file()

    response = client.get(f"/share/some-token/stream/{asset_id}")

    assert response.status_code == 200, response.text
    assert response.json()["original"] is None
    mock_presign.assert_not_called()


@patch("apps.api.services.playback.generate_presigned_get_url")
@patch("apps.api.routers.share.validate_asset_in_share")
@patch("apps.api.routers.share._log_share_activity")
@patch("apps.api.routers.share._get_latest_media_file")
@patch("apps.api.routers.share._get_asset")
@patch("apps.api.routers.share.validate_share_link_with_session")
@patch("apps.api.services.downloads.get_allow_original_downloads", return_value=False)
@patch("apps.api.services.downloads.get_project_member", return_value=None)
def test_the_share_stream_response_withholds_it_where_not_allowed(
    _member, _allow, mock_validate, mock_get_asset, mock_get_media,
    _log, _in_share, mock_presign, client, mock_db,
):
    asset_id = uuid.uuid4()
    link = MagicMock(id=uuid.uuid4(), asset_id=asset_id, allow_download=False, permission="view")
    mock_validate.return_value = link

    mock_get_asset.return_value = _asset(id=asset_id)
    mock_get_media.return_value = _media_file()

    response = client.get(f"/share/some-token/stream/{asset_id}")

    assert response.status_code == 200, response.text
    assert response.json()["original"] is None
    mock_presign.assert_not_called()
