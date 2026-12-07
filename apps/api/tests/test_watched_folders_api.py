"""The watched-folder API against a real Postgres and a real media folder.

Who may browse and configure, what the picker lists, which folders a project may save and which
it may not (because they overlap, or leave the media root), what the settings page is told, and
how an administrator limits a project to part of the root. The last tests run the importer's
discovery over folders chosen through the API, the way a deployment does. What the importer does
with a file after that is in test_media_import.py, and the path rules themselves are in
test_media_source.py.

`as_user` signs in one user at a time: call it again to change who is asking.
"""
import os
import shutil
import time
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session

from apps.api.config import settings
from apps.api.database import get_db
from apps.api.models.activity import ActivityLog
from apps.api.models.asset import Asset
from apps.api.models.media_source import ProjectMediaScope, WatchedFolder, WatchedFolderFile
from apps.api.models.project import ProjectRole
from apps.api.services import media_import as importer
from apps.api.services import media_source as source
from apps.api.services import watched_folders as folders_service

# Distinctive, so that a response that leaks where the media folder is on the server is caught.
ROOT_NAME = "media-root-9f3a"
EXPORTS = "Clients/Acme/Exports"
VALIDATIONS = "Clients/Acme/Validations"
OUTSIDE_SCOPE = folders_service.OUTSIDE_SCOPE_MESSAGE
NOT_MOUNTED = "No media folder is available on the server. Ask an administrator to mount one."
LINK = "This path goes through a link, and links are not followed."
GONE = "This folder does not exist on the server."
NO_COUNTS = {"pending": 0, "importing": 0, "imported": 0, "failed": 0, "copied": 0}


# ── Fixtures ─────────────────────────────────────────────────────────────────

@pytest.fixture
def root(tmp_path, monkeypatch):
    media = tmp_path / ROOT_NAME
    for folder in (
        "Clients/Acme/Exports/2026", "Clients/Acme/Validations", "Clients/Acme2", "Clients/Beta",
        "Archive", ".hidden", "@eaDir", "#recycle",
    ):
        (media / folder).mkdir(parents=True)
    (media / "Clients" / "notes.txt").write_bytes(b"not a folder")
    monkeypatch.setattr(settings, "media_source_root", str(media))
    return media


@pytest.fixture
def outside(tmp_path):
    """A folder next to the media root, which no path of the API may reach."""
    folder = tmp_path / "outside"
    (folder / "inner").mkdir(parents=True)
    return folder


@pytest.fixture
def world(seed):
    """A project with one person of each role, and somebody who owns a project of their own
    but is not in this one."""
    owner = seed.user(name="Olive Owner")
    project = seed.project(owner)
    people = {"owner": owner, "stranger": seed.user(name="Sam Stranger")}
    seed.project(people["stranger"], name="Sam's own project")
    for role in (ProjectRole.editor, ProjectRole.reviewer, ProjectRole.viewer):
        people[role.value] = seed.user(name=role.value.title())
        seed.member(project, people[role.value], role)
    return SimpleNamespace(project=project, **people)


@pytest.fixture
def fs_calls(monkeypatch):
    """What the routes asked the file system for, through `source.bounded`."""
    calls = []
    real = source.bounded

    def spy(call, *args, **kwargs):
        calls.append(getattr(call, "__name__", repr(call)))
        return real(call, *args, **kwargs)

    monkeypatch.setattr(source, "bounded", spy)
    return calls


@pytest.fixture
def discover(live_db, monkeypatch):
    """One discovery pass of the importer over whatever the API saved. It finds the videos and
    records them as waiting, and copies none of them."""
    monkeypatch.setattr(settings, "media_import_enabled", True)
    monkeypatch.setattr(settings, "media_import_stable_seconds", 0)
    monkeypatch.setattr(settings, "media_import_scan_interval_seconds", 0)
    monkeypatch.setattr(importer, "_import_files", lambda ctx: None)
    connection = live_db.get_bind()

    def one_pass():
        return importer.run_pass(
            lambda: Session(bind=connection, join_transaction_mode="create_savepoint")
        )

    return one_pass


# ── Helpers ──────────────────────────────────────────────────────────────────

def url(project, tail=""):
    return f"/projects/{project.id}/watched-folders{tail}"


def make_link(link, target):
    try:
        os.symlink(target, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("this system does not let the test make links")


def touch(root, rel):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * 300)
    return path


def browse(client, project, **params):
    return client.get(url(project, "/browse"), params=params)


def send(client, project, method, tail="", body=None, folder=None):
    """Call one route; `tail` may hold `{folder}`, which is the folder's id."""
    tail = tail.format(folder=getattr(folder, "id", folder))
    return client.request(method, url(project, tail), json=body)


def watch(db, project, path, *, recursive=False, enabled=True, by=None, **fields):
    folder = WatchedFolder(
        project_id=project.id, relative_path=path, include_subfolders=recursive,
        enabled=enabled, created_by=by.id if by else None, **fields,
    )
    db.add(folder)
    db.flush()
    return folder


def ledger(db, project, folder, path, status="pending", **fields):
    row = WatchedFolderFile(
        project_id=project.id, watched_folder_id=folder.id if folder else None,
        relative_path=path, size_bytes=1000, mtime_ns=1, status=status, **fields,
    )
    db.add(row)
    db.flush()
    return row


def limit_to(db, project, path):
    db.add(ProjectMediaScope(project_id=project.id, relative_path=path))
    db.flush()


def folders_of(db, project):
    db.expire_all()
    return (
        db.query(WatchedFolder).filter(WatchedFolder.project_id == project.id)
        .order_by(WatchedFolder.relative_path).all()
    )


def waiting(db, project):
    """The paths the importer has seen in the project's folders and not imported yet."""
    db.expire_all()
    rows = (
        db.query(WatchedFolderFile.relative_path)
        .filter(WatchedFolderFile.project_id == project.id, WatchedFolderFile.status == "pending")
        .all()
    )
    return sorted(path for (path,) in rows)


def activity(db, project, action):
    """The payloads of what the project's log says about `action`, in no particular order."""
    db.expire_all()
    rows = (
        db.query(ActivityLog)
        .filter(ActivityLog.project_id == project.id, ActivityLog.action == action).all()
    )
    return sorted((row.payload for row in rows), key=repr)


def scope_of(db, project):
    db.expire_all()
    row = db.get(ProjectMediaScope, project.id)
    return row.relative_path if row else None


# ── The journey ──────────────────────────────────────────────────────────────

def test_an_owner_browses_down_the_tree_and_picks_two_folders(as_user, world, root):
    client = as_user(world.owner)

    top = browse(client, world.project).json()
    assert (top["path"], top["root_path"], top["parent_path"]) == ("", "", None)
    assert [e["name"] for e in top["entries"]] == ["Archive", "Clients"]

    clients = browse(client, world.project, path="Clients").json()
    assert clients["parent_path"] == ""
    assert [e["path"] for e in clients["entries"]] == ["Clients/Acme", "Clients/Acme2", "Clients/Beta"]

    acme = browse(client, world.project, path="Clients/Acme").json()
    assert acme["parent_path"] == "Clients"
    assert [(e["name"], e["path"]) for e in acme["entries"]] == [
        ("Exports", EXPORTS), ("Validations", VALIDATIONS),
    ]

    for path in (EXPORTS, VALIDATIONS):
        assert client.post(url(world.project), json={"path": path}).status_code == 201

    listed = client.get(url(world.project)).json()
    assert listed["root_available"] is True and listed["scope_path"] is None
    assert [f["path"] for f in listed["folders"]] == [EXPORTS, VALIDATIONS]
    assert all(
        f["enabled"] and not f["include_subfolders"] and f["error"] is None for f in listed["folders"]
    )


def test_the_parent_paths_lead_back_up_to_the_top(as_user, world, root):
    client = as_user(world.owner)
    path, trail = "Clients/Acme/Exports/2026", []

    while path is not None:
        body = browse(client, world.project, path=path).json()
        trail.append(body["path"])
        path = body["parent_path"]

    assert trail == ["Clients/Acme/Exports/2026", EXPORTS, "Clients/Acme", "Clients", ""]


# ── Who may use it ───────────────────────────────────────────────────────────

ROUTES = [
    ("get", "", None),
    ("get", "/browse", None),
    ("post", "", {"path": EXPORTS}),
    ("patch", "/{folder}", {"enabled": False}),
    ("patch", "/{folder}", {"storage_mode": "copy"}),
    ("delete", "/{folder}", None),
]
DENIED = {
    "editor": "Requires owner role or higher",
    "reviewer": "Requires owner role or higher",
    "viewer": "Requires owner role or higher",
    "stranger": "Not a project member",
}


@pytest.mark.parametrize("who", list(DENIED))
@pytest.mark.parametrize("method,tail,body", ROUTES)
def test_only_the_owners_of_a_project_reach_its_watched_folders(
    as_user, live_db, world, root, who, method, tail, body
):
    folder = watch(live_db, world.project, "Clients/Beta", by=world.owner)

    resp = send(as_user(getattr(world, who)), world.project, method, tail, body, folder)

    assert resp.status_code == 403
    assert resp.json()["detail"] == DENIED[who]
    assert [
        (f.relative_path, f.enabled, f.storage_mode) for f in folders_of(live_db, world.project)
    ] == [("Clients/Beta", True, "link")]
    assert activity(live_db, world.project, "watched_folder_added") == []


@pytest.mark.parametrize("who", ["owner", "admin"])
def test_owners_and_instance_administrators_can_use_every_route(
    as_user, world, admin, root, who
):
    client = as_user(world.owner if who == "owner" else admin)

    assert client.get(url(world.project)).status_code == 200
    assert browse(client, world.project).status_code == 200
    created = client.post(url(world.project), json={"path": "Clients/Beta"})
    assert created.status_code == 201
    folder_id = created.json()["id"]
    assert client.patch(url(world.project, f"/{folder_id}"), json={"enabled": False}).status_code == 200
    assert client.delete(url(world.project, f"/{folder_id}")).status_code == 204


@pytest.mark.parametrize("method,tail,body", ROUTES + [("put", "/scope", {"path": None})])
@pytest.mark.parametrize("which", ["trashed", "unknown"])
def test_a_project_that_is_gone_is_not_found(as_user, seed, world, root, which, method, tail, body):
    if which == "trashed":
        project = seed.project(world.owner, name="Trashed", deleted=True)
    else:
        project = SimpleNamespace(id=uuid.uuid4())

    resp = send(as_user(world.owner), project, method, tail, body, folder=uuid.uuid4())

    assert resp.status_code == 404
    assert resp.json()["detail"] == "Project not found"


@pytest.mark.parametrize("who", ["editor", "viewer", "stranger"])
def test_the_role_is_checked_before_a_path_or_the_file_system_is_looked_at(
    as_user, world, root, fs_calls, who
):
    client = as_user(getattr(world, who))

    for path in ("../../etc", "/etc/passwd", EXPORTS, "Clients/Missing"):
        assert browse(client, world.project, path=path).status_code == 403
        assert client.post(url(world.project), json={"path": path}).status_code == 403
        assert client.put(url(world.project, "/scope"), json={"path": path}).status_code == 403
    assert browse(client, world.project, whole_root="true").status_code == 403
    assert client.get(url(world.project)).status_code == 403

    assert fs_calls == []


# ── Browsing ─────────────────────────────────────────────────────────────────

def test_the_picker_lists_folders_and_nothing_else(as_user, world, root):
    client = as_user(world.owner)

    top = browse(client, world.project).json()
    inside = browse(client, world.project, path="Clients").json()

    # Hidden and housekeeping folders are left out, and so is the file in Clients.
    assert [e["name"] for e in top["entries"]] == ["Archive", "Clients"]
    assert [e["name"] for e in inside["entries"]] == ["Acme", "Acme2", "Beta"]
    assert not top["truncated"]


def test_the_picker_neither_lists_nor_follows_links(as_user, world, root, outside):
    make_link(root / "Clients" / "Shortcut", outside)
    client = as_user(world.owner)

    inside = browse(client, world.project, path="Clients").json()
    direct = browse(client, world.project, path="Clients/Shortcut")
    through = browse(client, world.project, path="Clients/Shortcut/inner")

    assert "Shortcut" not in [e["name"] for e in inside["entries"]]
    for resp in (direct, through):
        assert (resp.status_code, resp.json()["detail"]) == (400, LINK)
        assert ROOT_NAME not in resp.text


FORGED = [
    "/etc/passwd", "//server/share", "..", ".", "../..", "Clients/..", "Clients/../..",
    "Clients/Acme/../../..", "Clients/./Acme", "./Clients", "Clients//Acme", "C:/Windows",
    "c:Windows", "Clients\\Acme", "\\\\server\\share", "Clients/Acme\x00", "Clients/Acme\n",
    "a" * 1025,
]


@pytest.mark.parametrize("path", FORGED, ids=lambda p: repr(p)[:40])
def test_a_path_made_up_in_a_request_is_refused_before_the_file_system_is_asked(
    as_user, world, root, outside, fs_calls, path
):
    client = as_user(world.owner)

    resp = browse(client, world.project, path=path)

    assert resp.status_code == 400
    assert resp.json()["detail"].startswith("Invalid folder path: ")
    assert ROOT_NAME not in resp.text
    assert fs_calls == []


@pytest.mark.parametrize("query", [
    "path=%2e%2e",
    "path=%2e%2e%2f%2e%2e%2fetc",
    "path=Clients%2f..%2f..",
    "path=%2fetc%2fpasswd",
    "path=Clients%5cAcme",
])
def test_encoded_dots_and_separators_are_decoded_before_they_are_checked(as_user, world, root, query):
    resp = as_user(world.owner).get(url(world.project, "/browse") + "?" + query)

    assert resp.status_code == 400
    assert resp.json()["detail"].startswith("Invalid folder path: ")


def test_a_path_that_is_far_too_long_is_refused_by_the_body_limit(as_user, world, root):
    client = as_user(world.owner)

    assert browse(client, world.project, path="a" * 4097).status_code == 422
    assert client.post(url(world.project), json={"path": "a" * 4097}).status_code == 422
    assert client.put(url(world.project, "/scope"), json={"path": "a" * 4097}).status_code == 422


@pytest.mark.parametrize("path,detail", [
    ("Clients/Missing", GONE),
    ("Missing/Deeper", GONE),
    ("Clients/notes.txt", "This path is not a folder."),
])
def test_a_folder_that_is_not_there_is_refused_in_words(as_user, world, root, path, detail):
    resp = browse(as_user(world.owner), world.project, path=path)

    assert (resp.status_code, resp.json()["detail"]) == (404, detail)
    assert ROOT_NAME not in resp.text


@pytest.mark.parametrize("configured", ["", "nowhere-mounted"])
def test_a_server_with_nothing_mounted_says_so(as_user, world, root, tmp_path, monkeypatch, configured):
    monkeypatch.setattr(
        settings, "media_source_root", str(tmp_path / configured) if configured else ""
    )
    client = as_user(world.owner)

    for params in ({}, {"path": "Clients"}):
        resp = browse(client, world.project, **params)
        assert (resp.status_code, resp.json()["detail"]) == (503, NOT_MOUNTED)


def test_a_long_listing_is_cut_and_says_so(as_user, world, root, monkeypatch):
    client = as_user(world.owner)

    monkeypatch.setattr(folders_service, "BROWSE_LIMIT", 2)
    cut = browse(client, world.project, path="Clients").json()
    monkeypatch.setattr(folders_service, "BROWSE_LIMIT", 3)
    whole = browse(client, world.project, path="Clients").json()

    assert ([e["name"] for e in cut["entries"]], cut["truncated"]) == (["Acme", "Acme2"], True)
    assert (len(whole["entries"]), whole["truncated"]) == (3, False)


def test_a_mount_that_does_not_answer_gives_an_error_and_not_a_hang(as_user, world, root, monkeypatch):
    monkeypatch.setattr(source, "IO_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(source, "list_subdirectories", lambda *args, **kwargs: time.sleep(0.4))

    resp = browse(as_user(world.owner), world.project, path="Clients")

    assert resp.status_code == 503
    assert "not answering" in resp.json()["detail"]


# ── Limiting what a project may reach ────────────────────────────────────────

def test_a_project_limited_to_a_folder_browses_only_inside_it(as_user, live_db, world, root):
    limit_to(live_db, world.project, "Clients/Acme")
    client = as_user(world.owner)

    start = browse(client, world.project).json()
    deeper = browse(client, world.project, path=EXPORTS).json()

    assert (start["path"], start["root_path"], start["parent_path"]) == ("Clients/Acme",) * 2 + (None,)
    assert [e["path"] for e in start["entries"]] == [EXPORTS, VALIDATIONS]
    assert (deeper["root_path"], deeper["parent_path"]) == ("Clients/Acme", "Clients/Acme")
    assert [e["name"] for e in deeper["entries"]] == ["2026"]


@pytest.mark.parametrize("path", ["Clients", "Clients/Acme2", "Clients/Beta", "Archive"])
def test_a_limited_project_cannot_browse_outside_its_limit(as_user, live_db, world, root, fs_calls, path):
    limit_to(live_db, world.project, "Clients/Acme")

    resp = browse(as_user(world.owner), world.project, path=path)

    assert (resp.status_code, resp.json()["detail"]) == (403, OUTSIDE_SCOPE)
    assert fs_calls == []


def test_the_whole_root_is_for_instance_administrators_alone(as_user, live_db, world, admin, root):
    limit_to(live_db, world.project, "Clients/Acme")

    refused = browse(as_user(world.owner), world.project, whole_root="true")
    everything = browse(as_user(admin), world.project, whole_root="true").json()
    inside = browse(as_user(admin), world.project).json()

    assert (refused.status_code, refused.json()["detail"]) == (
        403, "Only an instance administrator can browse the whole media folder.",
    )
    assert (everything["path"], everything["root_path"], everything["parent_path"]) == ("", "", None)
    assert [e["name"] for e in everything["entries"]] == ["Archive", "Clients"]
    assert inside["path"] == "Clients/Acme"


# ── Adding a folder ──────────────────────────────────────────────────────────

def add(client, project, path, **options):
    return client.post(url(project), json={"path": path, **options})


def test_a_new_folder_is_saved_with_its_defaults(as_user, live_db, world, root):
    resp = add(as_user(world.owner), world.project, EXPORTS)

    assert resp.status_code == 201
    body = resp.json()
    assert (body["path"], body["enabled"], body["include_subfolders"]) == (EXPORTS, True, False)
    assert body["storage_mode"] == "link"
    assert (body["error"], body["last_scan_at"], body["last_import_error"]) == (None, None, None)
    assert body["counts"] == NO_COUNTS
    assert body["project_id"] == str(world.project.id)
    (stored,) = folders_of(live_db, world.project)
    assert (str(stored.id), stored.created_by) == (body["id"], world.owner.id)
    assert stored.storage_mode == "link"
    assert activity(live_db, world.project, "watched_folder_added") == [
        {"path": EXPORTS, "include_subfolders": False, "enabled": True, "storage_mode": "link"}
    ]


def test_a_folder_can_be_added_to_be_copied_into_storage(as_user, live_db, world, root):
    resp = add(as_user(world.owner), world.project, EXPORTS, storage_mode="copy")

    assert resp.status_code == 201
    assert resp.json()["storage_mode"] == "copy"
    (stored,) = folders_of(live_db, world.project)
    assert stored.storage_mode == "copy"


@pytest.mark.parametrize("mode", ["stream", "", None, 1])
def test_a_storage_mode_that_does_not_exist_is_refused(as_user, live_db, world, root, mode):
    resp = add(as_user(world.owner), world.project, EXPORTS, storage_mode=mode)

    assert resp.status_code == 422
    assert folders_of(live_db, world.project) == []


@pytest.mark.parametrize("before,after", [("copy", "link"), ("link", "copy")])
def test_the_mode_of_a_folder_can_be_switched(as_user, live_db, seed, world, root, before, after):
    stamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
    folder = watch(
        live_db, world.project, EXPORTS, by=world.owner, storage_mode=before, last_scan_at=stamp,
    )
    later = datetime(2099, 1, 1, tzinfo=timezone.utc)
    failed = ledger(
        live_db, world.project, folder, f"{EXPORTS}/hevc.mp4", "failed", fingerprint="f1",
        attempts=5, next_attempt_at=later, last_error="A browser cannot play hevc video as it is.",
    )
    asset = seed.media(world.project, world.owner, name="Kept")
    kept = ledger(
        live_db, world.project, folder, f"{EXPORTS}/prores.mov", "imported", fingerprint="f2",
        asset_id=asset.id, version_id=seed.versions_of(asset)[0].id,
        last_error="Kept as a copy: A browser cannot play prores video as it is.",
    )

    resp = patch(as_user(world.owner), world.project, folder, {"storage_mode": after})

    assert resp.status_code == 200
    body = resp.json()
    assert (body["storage_mode"], body["last_scan_at"], body["kept_copy_reason"]) == (after, None, None)
    assert body["counts"] == {**NO_COUNTS, "failed": 1, "imported": 1, "copied": 1}
    (stored,) = folders_of(live_db, world.project)
    assert (stored.storage_mode, stored.last_scan_at) == (after, None)
    # The other mode may be what they needed: tried again at once.
    failed, kept = live_db.get(WatchedFolderFile, failed.id), live_db.get(WatchedFolderFile, kept.id)
    assert (failed.status, failed.attempts, failed.next_attempt_at) == ("failed", 0, None)
    assert (kept.status, kept.last_error, kept.next_attempt_at) == ("imported", None, None)
    assert live_db.get(Asset, asset.id).deleted_at is None
    assert activity(live_db, world.project, "watched_folder_updated") == [
        {"path": EXPORTS, "storage_mode": after}
    ]


@pytest.mark.parametrize("mode", ["stream", "", 1])
def test_switching_to_a_mode_that_does_not_exist_is_refused(as_user, live_db, world, root, mode):
    folder = watch(live_db, world.project, EXPORTS, by=world.owner, storage_mode="copy")

    resp = patch(as_user(world.owner), world.project, folder, {"storage_mode": mode})

    assert resp.status_code == 422
    assert folders_of(live_db, world.project)[0].storage_mode == "copy"
    assert activity(live_db, world.project, "watched_folder_updated") == []


def test_a_copy_that_stays_a_copy_in_a_linked_folder_says_why(as_user, live_db, seed, world, root):
    folder = watch(live_db, world.project, EXPORTS, by=world.owner, storage_mode="link")
    for name in ("old", "new"):
        asset = seed.media(world.project, world.owner, name=name)
        ledger(
            live_db, world.project, folder, f"{EXPORTS}/{name}.mov", "imported", fingerprint=name,
            asset_id=asset.id, version_id=seed.versions_of(asset)[0].id,
            last_error=f"Kept as a copy: {name} reason",
            updated_at=datetime(2026, 1, 1 if name == "old" else 2, tzinfo=timezone.utc),
        )

    (shown,) = listing(as_user(world.owner), world.project)["folders"]

    assert shown["kept_copy_reason"] == f"{EXPORTS}/new.mov: Kept as a copy: new reason"
    assert shown["counts"] == {**NO_COUNTS, "imported": 2, "copied": 2}
    assert shown["last_import_error"] is None


def test_the_options_are_kept_and_a_trailing_slash_is_dropped(as_user, live_db, world, root):
    resp = add(
        as_user(world.owner), world.project, EXPORTS + "/", include_subfolders=True, enabled=False
    )

    assert resp.status_code == 201
    assert (resp.json()["path"], resp.json()["include_subfolders"], resp.json()["enabled"]) == (
        EXPORTS, True, False,
    )
    (stored,) = folders_of(live_db, world.project)
    assert (stored.relative_path, stored.include_subfolders, stored.enabled) == (EXPORTS, True, False)


def test_a_project_watches_several_folders_and_a_folder_feeds_several_projects(
    as_user, live_db, seed, world, root
):
    other = seed.project(world.owner, name="Second project")
    client = as_user(world.owner)

    for project, path in ((world.project, EXPORTS), (world.project, VALIDATIONS), (other, EXPORTS)):
        assert add(client, project, path).status_code == 201

    assert [f.relative_path for f in folders_of(live_db, world.project)] == [EXPORTS, VALIDATIONS]
    assert [f.relative_path for f in folders_of(live_db, other)] == [EXPORTS]


def exists_already(path):
    return f"This project already watches {path}."


def includes(held, new):
    return f"{held} already includes its subfolders, so it covers {new}."


def would_cover(held):
    return f"Including the subfolders would also cover {held}, which this project already watches."


OVERLAPS = [
    # the folder already there, whether it includes its subfolders, the new one, ditto, the refusal
    ("Clients/Acme", False, "Clients/Acme", False, exists_already("'Clients/Acme'")),
    ("Clients/Acme", False, "Clients/Acme", True, exists_already("'Clients/Acme'")),
    ("Clients/Acme", True, "Clients/Acme", False, exists_already("'Clients/Acme'")),
    ("", False, "", False, exists_already("the media folder itself")),
    ("Clients", True, EXPORTS, False, includes("'Clients'", f"'{EXPORTS}'")),
    ("Clients", True, EXPORTS, True, includes("'Clients'", f"'{EXPORTS}'")),
    ("", True, "Clients/Beta", False, includes("The media folder itself", "'Clients/Beta'")),
    (EXPORTS, False, "Clients", True, would_cover(f"'{EXPORTS}'")),
    (EXPORTS, True, "Clients", True, would_cover(f"'{EXPORTS}'")),
    (EXPORTS, False, "", True, would_cover(f"'{EXPORTS}'")),
]


@pytest.mark.parametrize("enabled", [True, False], ids=["enabled", "disabled"])
@pytest.mark.parametrize("held,held_deep,new,new_deep,message", OVERLAPS)
def test_a_folder_that_would_cover_the_same_files_is_refused(
    as_user, live_db, world, root, held, held_deep, new, new_deep, message, enabled
):
    watch(live_db, world.project, held, recursive=held_deep, enabled=enabled, by=world.owner)

    resp = add(as_user(world.owner), world.project, new, include_subfolders=new_deep)

    assert (resp.status_code, resp.json()["detail"]) == (409, message)
    assert [f.relative_path for f in folders_of(live_db, world.project)] == [held]
    assert activity(live_db, world.project, "watched_folder_added") == []


NO_OVERLAP = [
    ("Clients/Acme", False, EXPORTS, False),
    (EXPORTS, False, "Clients/Acme", False),
    ("Clients/Acme", False, "Clients/Acme2", True),
    ("Clients/Acme2", True, "Clients/Acme", True),
    (EXPORTS, True, VALIDATIONS, True),
    (EXPORTS, True, "Clients/Acme", False),
    ("Clients/Beta", True, "Archive", True),
]


@pytest.mark.parametrize("held,held_deep,new,new_deep", NO_OVERLAP)
def test_folders_that_cover_different_files_are_both_kept(
    as_user, live_db, world, root, held, held_deep, new, new_deep
):
    watch(live_db, world.project, held, recursive=held_deep, by=world.owner)

    resp = add(as_user(world.owner), world.project, new, include_subfolders=new_deep)

    assert resp.status_code == 201
    assert [f.relative_path for f in folders_of(live_db, world.project)] == sorted([held, new])


@pytest.mark.parametrize("path,status", [
    ("../etc", 400), ("/etc/passwd", 400), ("Clients/../../etc", 400), ("C:/Windows", 400),
    ("Clients/Missing", 404), ("Clients/notes.txt", 404),
    # spelled differently from what is on disk, as a case-insensitive mount would let through
    ("Clients/acme", 404), ("clients/Acme", 404),
])
def test_a_folder_that_is_not_there_as_spelled_is_not_saved(
    as_user, live_db, world, root, path, status
):
    resp = add(as_user(world.owner), world.project, path)

    assert resp.status_code == status
    assert ROOT_NAME not in resp.text
    assert folders_of(live_db, world.project) == []
    assert activity(live_db, world.project, "watched_folder_added") == []


def test_a_folder_behind_a_link_is_not_saved(as_user, live_db, world, root, outside):
    make_link(root / "Clients" / "Shortcut", outside)
    client = as_user(world.owner)

    for path in ("Clients/Shortcut", "Clients/Shortcut/inner"):
        resp = add(client, world.project, path)
        assert (resp.status_code, resp.json()["detail"]) == (400, LINK)

    assert folders_of(live_db, world.project) == []


def test_the_media_folder_itself_can_be_watched_unless_the_project_is_limited(
    as_user, live_db, seed, world, root
):
    limited = seed.project(world.owner, name="Limited project")
    limit_to(live_db, limited, "Clients/Acme")
    client = as_user(world.owner)

    whole = add(client, world.project, "")
    refused = add(client, limited, "")

    assert (whole.status_code, whole.json()["path"]) == (201, "")
    assert (refused.status_code, refused.json()["detail"]) == (403, OUTSIDE_SCOPE)


@pytest.mark.parametrize("path,status", [
    (EXPORTS, 201), ("Clients/Acme", 201),
    ("Clients/Acme2", 403), ("Clients/Beta", 403), ("Archive", 403), ("", 403),
])
def test_a_limited_project_saves_only_folders_inside_its_limit(
    as_user, live_db, world, root, path, status
):
    limit_to(live_db, world.project, "Clients/Acme")

    resp = add(as_user(world.owner), world.project, path)

    assert resp.status_code == status
    if status == 403:
        assert resp.json()["detail"] == OUTSIDE_SCOPE
    assert len(folders_of(live_db, world.project)) == (1 if status == 201 else 0)


def test_a_project_cannot_watch_more_folders_than_the_cap(as_user, live_db, world, root, monkeypatch):
    monkeypatch.setattr(folders_service, "MAX_FOLDERS_PER_PROJECT", 2)
    client = as_user(world.owner)
    assert add(client, world.project, EXPORTS).status_code == 201
    assert add(client, world.project, VALIDATIONS).status_code == 201

    resp = add(client, world.project, "Clients/Beta")

    assert (resp.status_code, resp.json()["detail"]) == (409, "A project can watch at most 2 folders.")
    assert len(folders_of(live_db, world.project)) == 2


@pytest.mark.parametrize("body", [
    {}, {"path": None}, {"path": 5}, {"path": EXPORTS, "include_subfolders": "maybe"},
    {"path": EXPORTS, "enabled": "sometimes"},
])
def test_a_body_that_does_not_describe_a_folder_is_refused(as_user, live_db, world, root, body):
    resp = as_user(world.owner).post(url(world.project), json=body)

    assert resp.status_code == 422
    assert folders_of(live_db, world.project) == []


def test_two_requests_adding_the_same_folder_get_a_conflict_and_not_a_server_error(
    as_user, live_db, world, root, monkeypatch
):
    """The overlap check reads what is saved, so two requests can both pass it; the unique
    index is what stops the second, and the route turns its error into the same 409."""
    watch(live_db, world.project, EXPORTS, by=world.owner)
    client = as_user(world.owner)
    connection = live_db.get_bind()
    app = client.app

    def own_savepoint():
        # A real rollback of the request's session has to stay inside the test's transaction.
        session = Session(bind=connection, join_transaction_mode="create_savepoint")
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = own_savepoint
    monkeypatch.setattr(folders_service, "find_conflict", lambda *args, **kwargs: None)

    resp = add(client, world.project, EXPORTS)

    assert (resp.status_code, resp.json()["detail"]) == (409, exists_already(f"'{EXPORTS}'"))
    assert [f.relative_path for f in folders_of(live_db, world.project)] == [EXPORTS]


# ── Changing a folder ────────────────────────────────────────────────────────

def patch(client, project, folder, body):
    return client.patch(url(project, f"/{folder.id}"), json=body)


def test_disabling_a_folder_stops_it_and_keeps_what_it_imported(as_user, live_db, seed, world, root):
    stamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
    folder = watch(
        live_db, world.project, EXPORTS, by=world.owner, last_scan_at=stamp, last_error="Old trouble"
    )
    asset = seed.media(world.project, world.owner, name="Final cut")
    imported = ledger(
        live_db, world.project, folder, f"{EXPORTS}/final.mp4", "imported", fingerprint="f1",
        asset_id=asset.id, version_id=seed.versions_of(asset)[0].id,
    )

    resp = patch(as_user(world.owner), world.project, folder, {"enabled": False})

    assert resp.status_code == 200
    body = resp.json()
    assert (body["enabled"], body["error"], body["last_scan_at"]) == (False, None, None)
    assert body["counts"] == {**NO_COUNTS, "imported": 1, "copied": 1}
    (stored,) = folders_of(live_db, world.project)
    # Looked at again by the importer's next pass, with nothing remembered from before.
    assert (stored.enabled, stored.last_scan_at, stored.last_error) == (False, None, None)
    assert live_db.get(Asset, asset.id).deleted_at is None
    assert live_db.get(WatchedFolderFile, imported.id).status == "imported"
    assert activity(live_db, world.project, "watched_folder_updated") == [
        {"path": EXPORTS, "enabled": False}
    ]


def test_a_disabled_folder_can_be_turned_back_on(as_user, live_db, world, root):
    folder = watch(live_db, world.project, EXPORTS, enabled=False, by=world.owner)

    resp = patch(as_user(world.owner), world.project, folder, {"enabled": True})

    assert (resp.status_code, resp.json()["enabled"]) == (200, True)
    assert folders_of(live_db, world.project)[0].enabled is True
    assert activity(live_db, world.project, "watched_folder_updated") == [
        {"path": EXPORTS, "enabled": True}
    ]


@pytest.mark.parametrize("child_enabled", [True, False], ids=["enabled", "disabled"])
def test_subfolders_cannot_be_turned_on_over_a_folder_the_project_already_watches(
    as_user, live_db, world, root, child_enabled
):
    parent = watch(live_db, world.project, "Clients/Acme", by=world.owner)
    watch(live_db, world.project, EXPORTS, enabled=child_enabled, by=world.owner)

    resp = patch(as_user(world.owner), world.project, parent, {"include_subfolders": True})

    assert (resp.status_code, resp.json()["detail"]) == (409, would_cover(f"'{EXPORTS}'"))
    assert folders_of(live_db, world.project)[0].include_subfolders is False
    assert activity(live_db, world.project, "watched_folder_updated") == []


def test_subfolders_are_turned_on_when_nothing_overlaps_and_off_at_any_time(
    as_user, live_db, world, root
):
    folder = watch(live_db, world.project, "Clients/Acme", by=world.owner)
    watch(live_db, world.project, "Clients/Acme2", by=world.owner)
    client = as_user(world.owner)

    on = patch(client, world.project, folder, {"include_subfolders": True})
    off = patch(client, world.project, folder, {"include_subfolders": False})

    assert (on.status_code, on.json()["include_subfolders"]) == (200, True)
    assert (off.status_code, off.json()["include_subfolders"]) == (200, False)
    assert activity(live_db, world.project, "watched_folder_updated") == sorted(
        [
            {"path": "Clients/Acme", "include_subfolders": True},
            {"path": "Clients/Acme", "include_subfolders": False},
        ],
        key=repr,
    )


@pytest.mark.parametrize("body", [
    {}, {"enabled": True}, {"include_subfolders": False},
    {"enabled": True, "include_subfolders": False},
])
def test_a_change_that_changes_nothing_writes_nothing(as_user, live_db, world, root, body):
    stamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
    note = "Some files or subfolders could not be read and were skipped."
    folder = watch(
        live_db, world.project, EXPORTS, by=world.owner, last_scan_at=stamp, last_error=note
    )

    resp = patch(as_user(world.owner), world.project, folder, body)

    assert (resp.status_code, resp.json()["error"]) == (200, note)
    (stored,) = folders_of(live_db, world.project)
    assert (stored.last_scan_at, stored.last_error) == (stamp, note)
    assert activity(live_db, world.project, "watched_folder_updated") == []


@pytest.mark.parametrize("method,body", [("patch", {"enabled": False}), ("delete", None)])
def test_a_folder_of_another_project_is_not_reachable_through_this_one(
    as_user, live_db, seed, world, root, method, body
):
    other = seed.project(world.owner, name="Other project")
    theirs = watch(live_db, other, EXPORTS, by=world.owner)
    client = as_user(world.owner)

    for folder_id in (theirs.id, uuid.uuid4()):
        resp = client.request(method, url(world.project, f"/{folder_id}"), json=body)
        assert (resp.status_code, resp.json()["detail"]) == (404, "Watched folder not found")

    assert [(f.relative_path, f.enabled) for f in folders_of(live_db, other)] == [(EXPORTS, True)]


# ── Removing a folder ────────────────────────────────────────────────────────

def ledger_of(db, project):
    db.expire_all()
    rows = db.query(WatchedFolderFile).filter(WatchedFolderFile.project_id == project.id).all()
    return {row.relative_path: row for row in rows}


def test_removing_a_folder_keeps_what_it_imported_and_forgets_what_never_started(
    as_user, live_db, seed, world, root
):
    gone = watch(live_db, world.project, EXPORTS, by=world.owner)
    kept = watch(live_db, world.project, VALIDATIONS, by=world.owner)
    done = seed.media(world.project, world.owner, name="Done")
    sending = seed.media(world.project, world.owner, name="Sending")
    ledger(live_db, world.project, gone, f"{EXPORTS}/waiting.mp4")
    ledger(live_db, world.project, gone, f"{EXPORTS}/broken.mp4", "failed", last_error="disk full")
    ledger(
        live_db, world.project, gone, f"{EXPORTS}/done.mp4", "imported", fingerprint="f1",
        asset_id=done.id, version_id=seed.versions_of(done)[0].id,
    )
    ledger(
        live_db, world.project, gone, f"{EXPORTS}/sending.mp4", "importing",
        asset_id=sending.id, version_id=seed.versions_of(sending)[0].id,
    )
    ledger(live_db, world.project, kept, f"{VALIDATIONS}/waiting.mp4")

    resp = as_user(world.owner).delete(url(world.project, f"/{gone.id}"))

    assert (resp.status_code, resp.content) == (204, b"")
    assert [f.relative_path for f in folders_of(live_db, world.project)] == [VALIDATIONS]
    rows = ledger_of(live_db, world.project)
    assert sorted(rows) == [
        f"{EXPORTS}/done.mp4", f"{EXPORTS}/sending.mp4", f"{VALIDATIONS}/waiting.mp4",
    ]
    assert rows[f"{EXPORTS}/done.mp4"].status == "imported"
    assert rows[f"{EXPORTS}/done.mp4"].watched_folder_id is None
    assert rows[f"{EXPORTS}/sending.mp4"].watched_folder_id is None
    assert rows[f"{VALIDATIONS}/waiting.mp4"].watched_folder_id == kept.id
    assert live_db.get(Asset, done.id).deleted_at is None
    assert activity(live_db, world.project, "watched_folder_removed") == [{"path": EXPORTS}]


def test_removing_a_folder_leaves_other_projects_alone(as_user, live_db, seed, world, root):
    other = seed.project(world.owner, name="Other project")
    mine = watch(live_db, world.project, EXPORTS, by=world.owner)
    theirs = watch(live_db, other, EXPORTS, by=world.owner)
    ledger(live_db, world.project, mine, f"{EXPORTS}/a.mp4")
    ledger(live_db, other, theirs, f"{EXPORTS}/a.mp4")

    assert as_user(world.owner).delete(url(world.project, f"/{mine.id}")).status_code == 204

    assert ledger_of(live_db, world.project) == {}
    assert list(ledger_of(live_db, other)) == [f"{EXPORTS}/a.mp4"]
    assert [f.relative_path for f in folders_of(live_db, other)] == [EXPORTS]


def test_a_removed_folder_can_be_added_back_and_the_second_removal_finds_nothing(
    as_user, live_db, seed, world, root
):
    folder = watch(live_db, world.project, EXPORTS, by=world.owner)
    done = seed.media(world.project, world.owner, name="Done")
    ledger(
        live_db, world.project, folder, f"{EXPORTS}/done.mp4", "imported", fingerprint="f1",
        asset_id=done.id, version_id=seed.versions_of(done)[0].id,
    )
    client = as_user(world.owner)
    path = url(world.project, f"/{folder.id}")

    assert client.delete(path).status_code == 204
    assert client.delete(path).status_code == 404
    again = add(client, world.project, EXPORTS)

    assert again.status_code == 201 and again.json()["id"] != str(folder.id)
    assert list(ledger_of(live_db, world.project)) == [f"{EXPORTS}/done.mp4"]


# ── What the settings page shows ─────────────────────────────────────────────

def listing(client, project):
    resp = client.get(url(project))
    assert resp.status_code == 200
    return resp.json()


def errors_of(body):
    return {f["path"]: f["error"] for f in body["folders"]}


def test_a_project_with_no_folders_lists_none(as_user, world, root):
    assert listing(as_user(world.owner), world.project) == {
        "root_available": True, "scope_path": None, "folders": [],
    }


def test_each_folder_shows_how_its_files_stand(as_user, live_db, seed, world, root):
    mine = watch(live_db, world.project, EXPORTS, by=world.owner)
    watch(live_db, world.project, VALIDATIONS, by=world.owner)
    other = seed.project(world.owner, name="Other project")
    theirs = watch(live_db, other, EXPORTS, by=world.owner)
    states = ["pending", "pending", "importing", "imported", "imported", "imported", "failed"]
    for number, state in enumerate(states):
        ledger(live_db, world.project, mine, f"{EXPORTS}/f{number}.mp4", state, fingerprint=f"p{number}")
    for number in range(5):
        ledger(live_db, other, theirs, f"{EXPORTS}/g{number}.mp4")
    ledger(live_db, world.project, None, f"{EXPORTS}/orphan.mp4", "imported", fingerprint="orphan")

    folders = {f["path"]: f for f in listing(as_user(world.owner), world.project)["folders"]}

    assert folders[EXPORTS]["counts"] == {**NO_COUNTS, "pending": 2, "importing": 1, "imported": 3, "failed": 1}
    assert folders[VALIDATIONS]["counts"] == NO_COUNTS


def test_the_newest_failure_of_each_folder_is_shown_with_its_file(as_user, live_db, world, root):
    older, newer, newest = (datetime(2026, 1, day, tzinfo=timezone.utc) for day in (1, 2, 3))
    one = watch(live_db, world.project, EXPORTS, by=world.owner)
    two = watch(live_db, world.project, VALIDATIONS, by=world.owner)
    three = watch(live_db, world.project, "Clients/Beta", by=world.owner)
    watch(live_db, world.project, "Archive", by=world.owner)
    ledger(live_db, world.project, one, f"{EXPORTS}/old.mp4", "failed", last_error="disk full", updated_at=older)
    ledger(live_db, world.project, one, f"{EXPORTS}/new.mp4", "failed", last_error="bad codec", updated_at=newer)
    ledger(live_db, world.project, one, f"{EXPORTS}/waiting.mp4", "pending", last_error="not a failure", updated_at=newest)
    ledger(live_db, world.project, two, f"{VALIDATIONS}/nameless.mp4", "failed")
    ledger(live_db, world.project, three, "Clients/Beta/long.mp4", "failed", last_error="x" * 500)

    body = listing(as_user(world.owner), world.project)

    shown = {f["path"]: f["last_import_error"] for f in body["folders"]}
    assert shown == {
        EXPORTS: f"{EXPORTS}/new.mp4: bad codec",
        VALIDATIONS: f"{VALIDATIONS}/nameless.mp4: import failed",
        "Clients/Beta": ("Clients/Beta/long.mp4: " + "x" * 500)[:500],
        "Archive": None,
    }


def test_a_folder_deleted_from_the_server_says_so(as_user, live_db, world, root):
    watch(live_db, world.project, EXPORTS, by=world.owner)
    watch(live_db, world.project, VALIDATIONS, by=world.owner)
    shutil.rmtree(root / EXPORTS)

    resp = as_user(world.owner).get(url(world.project))

    body = resp.json()
    assert body["root_available"] is True
    assert errors_of(body) == {EXPORTS: GONE, VALIDATIONS: None}
    assert ROOT_NAME not in resp.text


def test_a_folder_swapped_for_a_link_is_reported_and_not_followed(as_user, live_db, world, root, outside):
    watch(live_db, world.project, "Clients/Beta", by=world.owner)
    (root / "Clients" / "Beta").rmdir()
    make_link(root / "Clients" / "Beta", outside)

    resp = as_user(world.owner).get(url(world.project))

    assert errors_of(resp.json()) == {"Clients/Beta": LINK}
    assert ROOT_NAME not in resp.text


def test_a_root_that_is_not_mounted_is_reported_on_the_page_and_on_every_folder(
    as_user, live_db, world, root, tmp_path, monkeypatch
):
    watch(live_db, world.project, EXPORTS, by=world.owner)
    watch(live_db, world.project, VALIDATIONS, by=world.owner)
    monkeypatch.setattr(settings, "media_source_root", str(tmp_path / "unmounted-4c1d"))

    resp = as_user(world.owner).get(url(world.project))

    body = resp.json()
    assert body["root_available"] is False
    assert errors_of(body) == {EXPORTS: NOT_MOUNTED, VALIDATIONS: NOT_MOUNTED}
    assert "unmounted-4c1d" not in resp.text


def test_a_folder_outside_the_limit_is_reported(as_user, live_db, world, root):
    limit_to(live_db, world.project, "Clients/Acme")
    watch(live_db, world.project, EXPORTS, by=world.owner)
    watch(live_db, world.project, "Clients/Beta", by=world.owner)

    body = listing(as_user(world.owner), world.project)

    assert body["scope_path"] == "Clients/Acme"
    assert errors_of(body) == {EXPORTS: None, "Clients/Beta": OUTSIDE_SCOPE}


def test_what_the_last_scan_remembered_stays_until_something_worse_is_found(as_user, live_db, world, root):
    note = "More than 50000 videos were found. Only the first ones are imported: choose a narrower folder."
    watch(live_db, world.project, EXPORTS, by=world.owner, last_error=note)
    watch(live_db, world.project, VALIDATIONS, by=world.owner, last_error="An older problem")
    shutil.rmtree(root / VALIDATIONS)

    body = listing(as_user(world.owner), world.project)

    assert errors_of(body) == {EXPORTS: note, VALIDATIONS: GONE}


def test_a_mount_that_does_not_answer_is_reported_on_every_folder(as_user, live_db, world, root, monkeypatch):
    watch(live_db, world.project, EXPORTS, by=world.owner)
    watch(live_db, world.project, VALIDATIONS, by=world.owner)
    monkeypatch.setattr(source, "IO_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(folders_service, "live_problems", lambda *args: time.sleep(0.4))

    body = listing(as_user(world.owner), world.project)

    assert body["root_available"] is True
    assert len(body["folders"]) == 2
    assert all("not answering" in f["error"] for f in body["folders"])


# ── The limit an administrator puts on a project ─────────────────────────────

def put_scope(client, project, path):
    return client.put(url(project, "/scope"), json={"path": path})


@pytest.mark.parametrize("who", ["owner", "editor", "viewer", "stranger"])
def test_only_an_instance_administrator_can_limit_a_project(as_user, live_db, world, root, who):
    resp = put_scope(as_user(getattr(world, who)), world.project, "Clients/Acme")

    assert (resp.status_code, resp.json()["detail"]) == (
        403, "Only an instance administrator can limit the folders a project may use.",
    )
    assert scope_of(live_db, world.project) is None
    assert activity(live_db, world.project, "media_scope_updated") == []


def test_an_administrator_sets_changes_and_lifts_the_limit(as_user, live_db, world, admin, root):
    client = as_user(admin)

    first = put_scope(client, world.project, "Clients/Acme/")
    assert (first.status_code, first.json()) == (200, {"scope_path": "Clients/Acme"})
    assert scope_of(live_db, world.project) == "Clients/Acme"
    assert live_db.get(ProjectMediaScope, world.project.id).updated_by == admin.id

    assert put_scope(client, world.project, "Clients/Beta").json() == {"scope_path": "Clients/Beta"}
    assert scope_of(live_db, world.project) == "Clients/Beta"

    assert put_scope(client, world.project, None).json() == {"scope_path": None}
    assert scope_of(live_db, world.project) is None

    put_scope(client, world.project, "Archive")
    assert put_scope(client, world.project, "").json() == {"scope_path": None}
    assert scope_of(live_db, world.project) is None

    assert activity(live_db, world.project, "media_scope_updated") == sorted(
        [
            {"path": "Clients/Acme"}, {"path": "Clients/Beta"}, {"path": None},
            {"path": "Archive"}, {"path": None},
        ],
        key=repr,
    )


def test_the_limit_shows_on_the_page_and_in_the_picker(as_user, live_db, world, admin, root):
    put_scope(as_user(admin), world.project, "Clients/Acme")

    page = listing(as_user(world.owner), world.project)
    picker = browse(as_user(world.owner), world.project).json()

    assert page["scope_path"] == "Clients/Acme"
    assert (picker["path"], picker["parent_path"]) == ("Clients/Acme", None)


def test_putting_the_same_limit_again_changes_and_logs_nothing(as_user, live_db, world, admin, root):
    stamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
    limit_to(live_db, world.project, "Clients/Acme")
    watch(live_db, world.project, EXPORTS, by=world.owner, last_scan_at=stamp, last_error="Remembered")
    client = as_user(admin)

    same = put_scope(client, world.project, "Clients/Acme")

    assert (same.status_code, same.json()) == (200, {"scope_path": "Clients/Acme"})
    (stored,) = folders_of(live_db, world.project)
    assert (stored.last_scan_at, stored.last_error) == (stamp, "Remembered")
    assert activity(live_db, world.project, "media_scope_updated") == []


def test_lifting_a_limit_that_is_not_there_changes_and_logs_nothing(as_user, live_db, world, admin, root):
    resp = put_scope(as_user(admin), world.project, None)

    assert (resp.status_code, resp.json()) == (200, {"scope_path": None})
    assert activity(live_db, world.project, "media_scope_updated") == []


@pytest.mark.parametrize("path,status", [
    ("../x", 400), ("/etc", 400), ("Clients/Missing", 404), ("Clients/notes.txt", 404),
    ("Clients/acme", 404),
])
def test_a_limit_that_is_not_a_folder_of_the_root_is_refused_and_the_old_one_stays(
    as_user, live_db, world, admin, root, path, status
):
    limit_to(live_db, world.project, "Archive")

    resp = put_scope(as_user(admin), world.project, path)

    assert resp.status_code == status
    assert ROOT_NAME not in resp.text
    assert scope_of(live_db, world.project) == "Archive"
    assert activity(live_db, world.project, "media_scope_updated") == []


def test_a_limit_behind_a_link_is_refused(as_user, live_db, world, admin, root, outside):
    make_link(root / "Clients" / "Shortcut", outside)

    resp = put_scope(as_user(admin), world.project, "Clients/Shortcut/inner")

    assert (resp.status_code, resp.json()["detail"]) == (400, LINK)
    assert scope_of(live_db, world.project) is None


def test_a_limit_is_refused_while_nothing_is_mounted(as_user, live_db, world, admin, root, monkeypatch):
    monkeypatch.setattr(settings, "media_source_root", "")

    resp = put_scope(as_user(admin), world.project, "Clients/Acme")

    assert (resp.status_code, resp.json()["detail"]) == (503, NOT_MOUNTED)
    assert scope_of(live_db, world.project) is None


@pytest.mark.parametrize("before,after", [
    (None, "Clients/Beta"), ("Clients/Acme", "Clients/Beta"), ("Clients/Acme", None),
], ids=["set", "change", "lift"])
def test_a_changed_limit_makes_the_importer_look_again_at_this_projects_folders_only(
    as_user, live_db, seed, world, admin, root, before, after
):
    stamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
    if before:
        limit_to(live_db, world.project, before)
    other = seed.project(world.owner, name="Other project")
    remembered = {"last_scan_at": stamp, "last_error": "Remembered", "updated_at": stamp}
    mine = watch(live_db, world.project, EXPORTS, by=world.owner, **remembered)
    theirs = watch(live_db, other, EXPORTS, by=world.owner, **remembered)

    assert put_scope(as_user(admin), world.project, after).status_code == 200

    live_db.expire_all()
    # Nothing is remembered about the old limit, and the folder does not look edited.
    assert (mine.last_scan_at, mine.last_error, mine.updated_at) == (None, None, stamp)
    assert (theirs.last_scan_at, theirs.last_error, theirs.updated_at) == (stamp, "Remembered", stamp)


# ── The routes are part of the API ───────────────────────────────────────────

def test_the_routes_are_in_the_openapi_document(as_user, world):
    paths = as_user(world.owner).get("/openapi.json").json()["paths"]
    base = "/projects/{project_id}/watched-folders"

    assert set(paths[base]) == {"get", "post"}
    assert set(paths[base + "/browse"]) == {"get"}
    assert set(paths[base + "/scope"]) == {"put"}
    assert set(paths[base + "/{folder_id}"]) == {"patch", "delete"}


# ── From the picker to the importer ──────────────────────────────────────────

def test_folders_chosen_through_the_api_feed_their_own_project(
    as_user, live_db, seed, world, root, discover
):
    other = seed.project(world.owner, name="Second project")
    for rel in (
        f"{EXPORTS}/a.mp4", f"{EXPORTS}/2026/deep.mp4", f"{VALIDATIONS}/b.mov",
        f"{VALIDATIONS}/sub/c.mkv", "Archive/z.mp4",
    ):
        touch(root, rel)
    client = as_user(world.owner)
    chosen = {}
    for project, path, deep in (
        (world.project, EXPORTS, False), (world.project, VALIDATIONS, True), (other, EXPORTS, False),
    ):
        created = add(client, project, path, include_subfolders=deep)
        assert created.status_code == 201
        chosen[(project.id, path)] = created.json()["id"]

    discover()

    # The folder that does not include its subfolders does not reach 2026/deep.mp4; the other
    # one does reach sub/c.mkv; nothing outside the chosen folders is seen.
    assert waiting(live_db, world.project) == [
        f"{EXPORTS}/a.mp4", f"{VALIDATIONS}/b.mov", f"{VALIDATIONS}/sub/c.mkv",
    ]
    assert waiting(live_db, other) == [f"{EXPORTS}/a.mp4"]
    page = listing(client, world.project)
    assert {f["path"]: f["counts"]["pending"] for f in page["folders"]} == {EXPORTS: 1, VALIDATIONS: 2}
    assert all(f["last_scan_at"] and f["error"] is None for f in page["folders"])


def test_disabling_and_removing_a_folder_through_the_api_takes_effect_at_once(
    as_user, live_db, world, root, discover
):
    touch(root, f"{VALIDATIONS}/b.mov")
    client = as_user(world.owner)
    folder_id = add(client, world.project, VALIDATIONS).json()["id"]
    discover()
    assert waiting(live_db, world.project) == [f"{VALIDATIONS}/b.mov"]
    path = url(world.project, f"/{folder_id}")

    assert client.patch(path, json={"enabled": False}).status_code == 200
    touch(root, f"{VALIDATIONS}/new.mp4")
    discover()
    assert waiting(live_db, world.project) == [f"{VALIDATIONS}/b.mov"]

    assert client.patch(path, json={"enabled": True}).status_code == 200
    discover()
    assert waiting(live_db, world.project) == [f"{VALIDATIONS}/b.mov", f"{VALIDATIONS}/new.mp4"]

    assert client.delete(path).status_code == 204
    assert waiting(live_db, world.project) == []
    touch(root, f"{VALIDATIONS}/later.mp4")
    discover()
    assert waiting(live_db, world.project) == []


def test_a_limit_set_by_an_administrator_stops_the_import_outside_it_and_lifting_it_resumes(
    as_user, live_db, world, admin, root, discover
):
    touch(root, f"{EXPORTS}/a.mp4")
    touch(root, f"{VALIDATIONS}/b.mov")
    owner = as_user(world.owner)
    for path in (EXPORTS, VALIDATIONS):
        assert add(owner, world.project, path).status_code == 201

    assert put_scope(as_user(admin), world.project, EXPORTS).status_code == 200
    discover()

    assert waiting(live_db, world.project) == [f"{EXPORTS}/a.mp4"]
    assert errors_of(listing(as_user(world.owner), world.project)) == {
        EXPORTS: None, VALIDATIONS: OUTSIDE_SCOPE,
    }

    assert put_scope(as_user(admin), world.project, None).status_code == 200
    discover()

    assert waiting(live_db, world.project) == [f"{EXPORTS}/a.mp4", f"{VALIDATIONS}/b.mov"]
    assert errors_of(listing(as_user(world.owner), world.project)) == {EXPORTS: None, VALIDATIONS: None}
