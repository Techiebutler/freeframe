import uuid
from unittest.mock import Mock

import pytest

from apps.api.models.branding import ProjectBranding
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
