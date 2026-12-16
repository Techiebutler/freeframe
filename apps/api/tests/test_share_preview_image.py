import uuid
from unittest.mock import Mock

import pytest

from apps.api.models.asset import AssetType
from apps.api.models.branding import ProjectBranding
from apps.api.models.instance_settings import InstanceSettings
from apps.api.models.share import ShareLink


@pytest.fixture
def preview_link(seed, live_db):
    def create(target="project", *, with_logo=True, **kwargs):
        owner = seed.user()
        project = seed.project(owner)
        logo_key = f"branding/{project.id}/logo/example.png"
        if with_logo:
            live_db.add(ProjectBranding(project_id=project.id, logo_s3_key=logo_key))
        if target == "asset":
            target_id = seed.asset(project, owner).id
        elif target == "folder":
            target_id = seed.folder(project, owner).id
        else:
            target_id = project.id
        link = ShareLink(
            token=f"preview-{uuid.uuid4()}",
            created_by=owner.id,
            **{f"{target}_id": target_id},
            **kwargs,
        )
        live_db.add(link)
        live_db.flush()
        return f"/share/{link.token}/preview-image", logo_key

    return create


@pytest.fixture
def presign(monkeypatch):
    s3 = Mock()
    s3.generate_presigned_url.return_value = "https://storage.example/logo.png?signature=fixture"
    monkeypatch.setattr("apps.api.services.s3_service._get_presign_client", lambda: s3)
    return s3.generate_presigned_url


@pytest.mark.parametrize("target", ["project", "asset", "folder"])
def test_preview_redirects_to_fresh_signed_project_logo(as_user, preview_link, presign, target):
    url, logo_key = preview_link(target)
    signed_urls = [f"https://storage.example/{logo_key}?signature={i}" for i in (1, 2)]
    presign.side_effect = signed_urls
    client = as_user(None)

    for signed_url in signed_urls:
        response = client.get(url, follow_redirects=False)
        assert response.status_code == 302
        assert response.headers["location"] == signed_url
        assert response.headers["cache-control"] == "public, max-age=300"
    assert [call.kwargs["Params"]["Key"] for call in presign.call_args_list] == [logo_key, logo_key]


def test_preview_not_found_without_project_logo(as_user, preview_link, presign):
    url, _ = preview_link(with_logo=False)

    response = as_user(None).get(url, follow_redirects=False)

    assert response.status_code == 404
    assert "location" not in response.headers
    presign.assert_not_called()


def test_preview_not_found_for_password_link(as_user, preview_link, presign):
    url, _ = preview_link(password_hash="test-only-password-hash")

    response = as_user(None).get(url, follow_redirects=False)

    assert response.status_code == 404
    assert "location" not in response.headers
    presign.assert_not_called()


def test_preview_not_found_for_secure_link(as_user, preview_link, presign):
    url, _ = preview_link(visibility="secure")

    response = as_user(None).get(url, follow_redirects=False)

    assert response.status_code == 404
    assert "location" not in response.headers
    presign.assert_not_called()


# An asset link previews as the asset itself: its thumbnail, the one the share
# page shows, while the instance allows it (#463, #506).


@pytest.fixture
def thumbnails_allowed(live_db):
    """Sets the instance switch; no row at all reads as on."""
    def set_to(value):
        row = live_db.query(InstanceSettings).first()
        if row is None:
            row = InstanceSettings(id=uuid.uuid4())
            live_db.add(row)
        row.share_preview_thumbnails = value
        live_db.flush()

    return set_to


@pytest.fixture
def asset_link(seed, live_db):
    def create(*, asset_type=AssetType.video, thumbnail=True, custom=False, with_logo=True, **kwargs):
        owner = seed.user()
        project = seed.project(owner)
        logo_key = f"branding/{project.id}/logo/example.png"
        if with_logo:
            live_db.add(ProjectBranding(project_id=project.id, logo_s3_key=logo_key))
        asset = seed.asset(project, owner)
        asset.asset_type = asset_type
        _, media_file = seed.version(asset, owner, s3_keys=thumbnail)
        if asset_type == AssetType.audio and thumbnail:
            media_file.s3_key_thumbnail = f"processed/{media_file.version_id}/waveform.json"
        if custom:
            media_file.s3_key_thumbnail_custom = f"thumbnails/{media_file.version_id}/custom.jpg"
        link = ShareLink(
            token=f"preview-{uuid.uuid4()}", created_by=owner.id, asset_id=asset.id, **kwargs,
        )
        live_db.add(link)
        live_db.flush()
        return link.token, media_file, logo_key

    return create


def _redirect_key(client, token, presign):
    presign.side_effect = lambda *a, **kw: f"https://storage.example/{kw['Params']['Key']}?signature=x"
    response = client.get(f"/share/{token}/preview-image", follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["cache-control"] == "public, max-age=300"
    return response.headers["location"].removeprefix("https://storage.example/").split("?")[0]


def test_asset_link_previews_its_thumbnail_rather_than_the_logo(as_user, asset_link, presign):
    token, media_file, _ = asset_link()
    assert _redirect_key(as_user(None), token, presign) == media_file.s3_key_thumbnail


def test_asset_link_previews_a_chosen_thumbnail(as_user, asset_link, presign):
    token, media_file, _ = asset_link(custom=True)
    assert _redirect_key(as_user(None), token, presign) == media_file.s3_key_thumbnail_custom


def test_image_asset_link_previews_its_thumbnail(as_user, asset_link, presign):
    token, media_file, _ = asset_link(asset_type=AssetType.image)
    assert _redirect_key(as_user(None), token, presign) == media_file.s3_key_thumbnail


def test_audio_link_previews_the_logo_never_the_waveform(as_user, asset_link, presign):
    token, _, logo_key = asset_link(asset_type=AssetType.audio)
    assert _redirect_key(as_user(None), token, presign) == logo_key


def test_asset_without_thumbnail_previews_the_logo(as_user, asset_link, presign):
    token, _, logo_key = asset_link(thumbnail=False)
    assert _redirect_key(as_user(None), token, presign) == logo_key


def test_switched_off_instance_previews_the_logo(as_user, asset_link, presign, thumbnails_allowed):
    thumbnails_allowed(False)
    token, _, logo_key = asset_link()
    assert _redirect_key(as_user(None), token, presign) == logo_key


def test_switched_on_instance_previews_the_thumbnail(as_user, asset_link, presign, thumbnails_allowed):
    thumbnails_allowed(True)
    token, media_file, _ = asset_link()
    assert _redirect_key(as_user(None), token, presign) == media_file.s3_key_thumbnail


def test_folder_link_previews_the_logo_even_with_thumbnails_inside(
    as_user, seed, live_db, presign,
):
    owner = seed.user()
    project = seed.project(owner)
    logo_key = f"branding/{project.id}/logo/example.png"
    live_db.add(ProjectBranding(project_id=project.id, logo_s3_key=logo_key))
    folder = seed.folder(project, owner)
    seed.media(project, owner, folder=folder)
    link = ShareLink(token=f"preview-{uuid.uuid4()}", created_by=owner.id, folder_id=folder.id)
    live_db.add(link)
    live_db.flush()
    assert _redirect_key(as_user(None), link.token, presign) == logo_key


@pytest.mark.parametrize("gate", [{"password_hash": "test-only-password-hash"}, {"visibility": "secure"}])
def test_gated_asset_link_previews_nothing(as_user, asset_link, presign, gate):
    token, _, _ = asset_link(**gate)
    response = as_user(None).get(f"/share/{token}/preview-image", follow_redirects=False)
    assert response.status_code == 404
    presign.assert_not_called()


# The share page's link-preview tags read `preview_image` from GET /share/{token}.


def _preview_image(client, token):
    response = client.get(f"/share/{token}")
    assert response.status_code == 200
    return response.json().get("preview_image")


def test_validate_says_thumbnail_for_an_asset_link(as_user, asset_link, presign):
    token, _, _ = asset_link()
    assert _preview_image(as_user(None), token) == "thumbnail"


def test_validate_says_logo_when_thumbnails_are_off(as_user, asset_link, presign, thumbnails_allowed):
    thumbnails_allowed(False)
    token, _, _ = asset_link()
    assert _preview_image(as_user(None), token) == "logo"


def test_validate_says_logo_for_audio(as_user, asset_link, presign):
    token, _, _ = asset_link(asset_type=AssetType.audio)
    assert _preview_image(as_user(None), token) == "logo"


def test_validate_says_nothing_without_thumbnail_or_logo(as_user, asset_link, presign):
    token, _, _ = asset_link(thumbnail=False, with_logo=False)
    assert _preview_image(as_user(None), token) is None


def test_validate_says_logo_for_a_project_link(as_user, preview_link, presign):
    url, _ = preview_link("project")
    token = url.split("/")[2]
    assert _preview_image(as_user(None), token) == "logo"


def test_validate_says_nothing_for_a_creator_opening_their_password_link(
    as_user, asset_link, presign, seed, live_db,
):
    """The creator skips the password and gets the full response, but a
    crawler never does, so the answer stays the gated one."""
    token, _, _ = asset_link(password_hash="test-only-password-hash")
    link = live_db.query(ShareLink).filter(ShareLink.token == token).one()
    from apps.api.main import app
    from apps.api.middleware.auth import get_optional_user
    from apps.api.models.user import User
    creator = live_db.get(User, link.created_by)
    client = as_user(creator)
    app.dependency_overrides[get_optional_user] = lambda: creator
    response = client.get(f"/share/{token}")
    assert response.status_code == 200
    body = response.json()
    assert body["requires_password"] is False
    assert body.get("preview_image") is None


# The switch itself, in Admin > Instance.


def test_admin_sees_thumbnails_on_by_default(as_user, seed):
    response = as_user(seed.user(superadmin=True)).get("/instance/settings")
    assert response.status_code == 200
    assert response.json()["share_preview_thumbnails"] is True


def test_admin_turns_thumbnails_off(as_user, seed, live_db):
    admin = as_user(seed.user(superadmin=True))
    response = admin.put("/instance/settings", json={"share_preview_thumbnails": False})
    assert response.status_code == 200
    assert response.json()["share_preview_thumbnails"] is False
    assert live_db.query(InstanceSettings).first().share_preview_thumbnails is False


def test_member_neither_sees_nor_changes_the_switch(as_user, seed):
    member = as_user(seed.user())
    assert "share_preview_thumbnails" not in member.get("/instance/settings").json()
    assert member.put("/instance/settings", json={"share_preview_thumbnails": False}).status_code == 403
