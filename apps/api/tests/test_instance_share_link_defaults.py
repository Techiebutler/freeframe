"""Share link defaults (#704): what the create dialog starts a new link on.

Stored on the instance_settings singleton, readable by every member (anyone
who can create a link opens the dialog on them), set by admins only, and reset
to the built-in values with an explicit null.
"""
from unittest.mock import MagicMock

from apps.api.models.instance_settings import InstanceSettings
from apps.api.routers.instance_settings import share_link_defaults
from apps.api.schemas.share import ShareLinkCreate, ShareLinkDefaults
from apps.api.services import storage as storage_service


def _row(defaults):
    row = MagicMock(spec=InstanceSettings)
    row.storage_limit_bytes = 0
    row.upload_part_size_bytes = 0
    row.allow_original_downloads = False
    row.allow_non_media_uploads = False
    row.compression_level = None
    row.share_link_defaults = defaults
    return row


CUSTOM = {
    "permission": "approve",
    "allow_download": True,
    "expires_in_days": 30,
    "appearance": {
        "layout": "list", "theme": "light", "open_in_viewer": False,
        "sort_by": "name", "card_size": "l", "aspect_ratio": "square",
        "thumbnail_scale": "fit", "show_card_info": False,
    },
}


def test_column_is_nullable_jsonb():
    col = InstanceSettings.__table__.columns["share_link_defaults"]
    assert col.nullable is True
    assert col.type.__class__.__name__ == "JSONB"


def test_built_in_defaults_match_what_a_link_starts_on_without_them():
    # The defaults an instance gets before an admin saves any must be exactly
    # what ShareLinkCreate already starts a link on, or an upgrade would
    # change new links silently.
    built_in = ShareLinkDefaults()
    create = ShareLinkCreate()
    assert built_in.permission == create.permission
    assert built_in.allow_download == create.allow_download
    assert built_in.expires_in_days is None and create.expires_at is None
    link_look = create.appearance.model_dump()
    link_look.pop("accent_color")
    assert built_in.appearance.model_dump() == link_look


def test_defaults_carry_no_accent_and_no_password():
    fields = set(ShareLinkDefaults.model_fields) | set(
        ShareLinkDefaults().appearance.__class__.model_fields
    )
    assert "accent_color" not in fields
    assert "password" not in fields
    # Off until the switch does something (#705).
    assert "show_watermark" not in fields


def test_no_row_and_null_read_as_built_in():
    assert share_link_defaults(None) == ShareLinkDefaults()
    assert share_link_defaults(_row(None)) == ShareLinkDefaults()


def test_stored_defaults_are_read_back():
    assert share_link_defaults(_row(CUSTOM)).model_dump(mode="json") == CUSTOM


def test_stored_value_the_schema_rejects_falls_back_to_built_in():
    broken = dict(CUSTOM, permission="nonsense")
    assert share_link_defaults(_row(broken)) == ShareLinkDefaults()


def test_older_stored_value_missing_a_field_takes_its_default():
    older = {"permission": "view"}
    got = share_link_defaults(_row(older))
    assert got.permission.value == "view"
    assert got.appearance.theme == "dark"


def test_member_reads_the_defaults(client, auth_headers, mock_db, test_user, monkeypatch):
    test_user.is_superadmin = False
    mock_db.first.return_value = _row(CUSTOM)
    monkeypatch.setattr(storage_service, "instance_storage_used_bytes", lambda db: 0)
    r = client.get("/instance/settings", headers=auth_headers)
    assert r.status_code == 200
    assert r.json()["share_link_defaults"] == CUSTOM


def test_member_cannot_set_defaults(client, auth_headers, mock_db, test_user):
    test_user.is_superadmin = False
    r = client.put("/instance/settings", headers=auth_headers, json={"share_link_defaults": CUSTOM})
    assert r.status_code == 403


def test_admin_saves_defaults(client, auth_headers, mock_db, test_user, monkeypatch):
    test_user.is_superadmin = True
    row = _row(None)
    mock_db.first.return_value = row
    monkeypatch.setattr(storage_service, "instance_storage_used_bytes", lambda db: 0)
    r = client.put("/instance/settings", headers=auth_headers, json={"share_link_defaults": CUSTOM})
    assert r.status_code == 200
    assert row.share_link_defaults == CUSTOM
    assert r.json()["share_link_defaults"] == CUSTOM


def test_admin_saves_partial_defaults_filled_from_built_in(client, auth_headers, mock_db, test_user, monkeypatch):
    test_user.is_superadmin = True
    row = _row(None)
    mock_db.first.return_value = row
    monkeypatch.setattr(storage_service, "instance_storage_used_bytes", lambda db: 0)
    r = client.put(
        "/instance/settings", headers=auth_headers,
        json={"share_link_defaults": {"allow_download": True, "appearance": {"theme": "light"}}},
    )
    assert r.status_code == 200
    # Stored complete, so a later release adding a field still reads it.
    assert row.share_link_defaults["allow_download"] is True
    assert row.share_link_defaults["permission"] == "comment"
    assert row.share_link_defaults["appearance"]["theme"] == "light"
    assert row.share_link_defaults["appearance"]["layout"] == "grid"


def test_explicit_null_resets_to_built_in(client, auth_headers, mock_db, test_user, monkeypatch):
    test_user.is_superadmin = True
    row = _row(CUSTOM)
    mock_db.first.return_value = row
    monkeypatch.setattr(storage_service, "instance_storage_used_bytes", lambda db: 0)
    r = client.put("/instance/settings", headers=auth_headers, json={"share_link_defaults": None})
    assert r.status_code == 200
    assert row.share_link_defaults is None
    # No expiry is a null, which the endpoint leaves out.
    assert r.json()["share_link_defaults"] == ShareLinkDefaults().model_dump(mode="json", exclude_none=True)


def test_omitting_the_key_leaves_defaults_alone(client, auth_headers, mock_db, test_user, monkeypatch):
    test_user.is_superadmin = True
    row = _row(CUSTOM)
    mock_db.first.return_value = row
    monkeypatch.setattr(storage_service, "instance_storage_used_bytes", lambda db: 0)
    r = client.put("/instance/settings", headers=auth_headers, json={"allow_non_media_uploads": True})
    assert r.status_code == 200
    assert row.share_link_defaults == CUSTOM


def test_an_accent_sent_along_is_not_stored(client, auth_headers, mock_db, test_user, monkeypatch):
    test_user.is_superadmin = True
    row = _row(None)
    mock_db.first.return_value = row
    monkeypatch.setattr(storage_service, "instance_storage_used_bytes", lambda db: 0)
    body = {"share_link_defaults": {"appearance": {"theme": "light", "accent_color": "#ff0000"}}}
    r = client.put("/instance/settings", headers=auth_headers, json=body)
    assert r.status_code == 200
    assert "accent_color" not in row.share_link_defaults["appearance"]


def test_expiry_bounds(client, auth_headers, mock_db, test_user):
    test_user.is_superadmin = True
    for days in (0, -1, 3651):
        r = client.put(
            "/instance/settings", headers=auth_headers,
            json={"share_link_defaults": {"expires_in_days": days}},
        )
        assert r.status_code == 422, days


def test_unknown_permission_is_rejected(client, auth_headers, mock_db, test_user):
    test_user.is_superadmin = True
    r = client.put(
        "/instance/settings", headers=auth_headers,
        json={"share_link_defaults": {"permission": "admin"}},
    )
    assert r.status_code == 422
