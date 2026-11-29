"""A superadmin reaches every project; nobody else gains anything.

Against real Postgres: what is tested is which rows the permission queries match
and which status comes back, and the mock session answers every query truthily.
Pinned here: every tier passes for an admin with no membership and the stand-in
membership is never persisted; the ordinary 403s are untouched; every tier taken
past one's own membership lands in the activity log, read tiers and the asset
path included, whether the client reads one asset or a batch of ids, one row per
request and project, and the row outlives a purge of what it names; what a **public**
project already opens to every signed-in account is not logged, a read and a posted
comment included, while a write that needs a project role is; `can_access_asset`, the event
stream and share links agree with the role gate; and over HTTP reading, listing
with `scope=all`, deleting, uploading, moderating someone else's comment and
reading one project's file list from the Storage tab all reach a project the
admin is not in.
"""
import uuid

from fastapi import HTTPException
import pytest

from apps.api.models.activity import ActivityLog
from apps.api.models.asset import Asset, AssetType, AssetVersion
from apps.api.models.comment import Comment, CommentAttachment
from apps.api.models.project import ProjectMember, ProjectRole
from apps.api.models.share import ShareLink, SharePermission
from apps.api.services import downloads, permissions
from apps.api.services.storage import get_allow_original_downloads

ALL_TIERS = [ProjectRole.viewer, ProjectRole.reviewer, ProjectRole.editor, ProjectRole.owner]
BELOW_ADMIN = [None, ProjectRole.viewer, ProjectRole.reviewer, ProjectRole.editor]


def admin_log(db, project_id):
    """The `admin_access` rows recorded for one project."""
    return (
        db.query(ActivityLog)
        .filter(
            ActivityLog.project_id == project_id,
            ActivityLog.action == permissions.ADMIN_ACCESS_ACTION,
        )
        .all()
    )

# ── the flag, and the role gate ───────────────────────────────────────────────

@pytest.mark.parametrize("tier", ALL_TIERS)
def test_superadmin_passes_every_tier_without_membership_and_is_logged(seed, tier):
    """Read tiers included. A review tool's reason for wanting this log is the line that
    says an outsider was in there, and "they only looked" is exactly what a project owner
    asks about afterwards. The stand-in membership is never written to the table."""
    owner = seed.user()
    project = seed.project(owner)
    admin = seed.user(superadmin=True)
    assert permissions.is_instance_admin(admin) is True
    assert permissions.is_instance_admin(owner) is False
    # A share-link caller has no user at all; it must answer, not raise.
    assert permissions.is_instance_admin(None) is False
    member = permissions.require_project_role(seed.db, project.id, admin, tier)
    seed.db.flush()
    assert member.role == ProjectRole.owner
    [logged] = admin_log(seed.db, project.id)
    assert logged.user_id == admin.id
    assert logged.payload == {
        "via": "superadmin", "membership": "none", "required_role": tier.value,
        "scope": tier.value,
    }
    rows = seed.db.query(ProjectMember).filter(
        ProjectMember.project_id == project.id, ProjectMember.deleted_at.is_(None),
    ).all()
    assert [r.user_id for r in rows] == [owner.id]


@pytest.mark.parametrize(
    ("case", "status", "detail"),
    [
        ("an outsider", 403, "Not a project member"),
        ("a member below the tier", 403, "Requires editor role or higher"),
        ("a deleted project, even for an admin", 404, "Project not found"),
    ],
)
def test_the_ordinary_refusals_are_untouched(seed, case, status, detail):
    """An owner of their *own* project elsewhere is still an outsider here: a high project
    role is no instance-wide access, and the flag does not reach into the trash."""
    deleted = case.startswith("a deleted")
    owner = seed.user()
    project = seed.project(owner, deleted=deleted)
    tier = ProjectRole.viewer
    if deleted:
        caller = seed.user(superadmin=True)
    elif case == "an outsider":
        caller = seed.user()
        seed.project(caller)
    else:
        caller = seed.user()
        seed.member(project, caller, ProjectRole.viewer)
        tier = ProjectRole.editor
    with pytest.raises(HTTPException) as refused:
        permissions.require_project_role(seed.db, project.id, caller, tier)
    assert refused.value.status_code == status
    assert refused.value.detail == detail


@pytest.mark.parametrize(
    ("own", "required", "logged"),
    [
        (ProjectRole.editor, ProjectRole.editor, False),
        (ProjectRole.viewer, ProjectRole.owner, True),
    ],
    ids=["their own role covers it", "past their own role"],
)
def test_a_superadmin_who_is_a_member_uses_their_own_row_until_it_runs_out(
    seed, own, required, logged,
):
    project = seed.project(seed.user())
    admin = seed.user(superadmin=True)
    seed.member(project, admin, own)
    member = permissions.require_project_role(seed.db, project.id, admin, required)
    seed.db.flush()
    rows = admin_log(seed.db, project.id)
    if not logged:
        assert member.id is not None, "the real row, not the stand-in"
        assert member.role == own
        assert rows == [], "their own role covered it, nothing administrative happened"
    else:
        assert member.role == ProjectRole.owner
        [row] = rows
        assert row.payload == {
            "via": "superadmin", "membership": own.value,
            "required_role": required.value, "scope": required.value,
        }

# ── the audit trail: one row per request and project, heaviest access wins ────

@pytest.mark.parametrize(
    "order",
    [("visible", "owner"), ("owner", "visible"), ("owner", "owner", "owner")],
    ids=["read then write", "write then read", "the same gate three times"],
)
def test_one_row_per_request_and_project_reporting_the_heaviest_access(seed, order):
    """A listing runs the gate per item, so an endpoint returning two hundred assets must
    not write two hundred rows. Read then delete reports the delete, a later read never
    downgrades it, and two projects in one request are two rows."""
    owner = seed.user()
    project, second = seed.project(owner), seed.project(owner)
    admin = seed.user(superadmin=True)
    for step in order:
        if step == "visible":
            permissions.require_project_visible(seed.db, project.id, admin)
        else:
            permissions.require_project_role(seed.db, project.id, admin, ProjectRole.owner)
    permissions.require_project_role(seed.db, second.id, admin, ProjectRole.editor)
    seed.db.flush()
    [logged] = admin_log(seed.db, project.id)
    assert logged.payload["required_role"] == "owner"
    assert len(admin_log(seed.db, second.id)) == 1


@pytest.mark.parametrize("scope", ["asset", "events"])
def test_the_asset_and_event_paths_are_logged_once_each(seed, scope):
    """`can_access_asset` has no audit hook on purpose, `require_asset_access` does: the
    comment, attachment and version routes all go through it. The stream re-checks for as
    long as it stays open, so only the connect check carries `audit`."""
    owner = seed.user()
    project = seed.project(owner)
    admin = seed.user(superadmin=True)
    if scope == "asset":
        asset = seed.asset(project, owner)
        permissions.require_asset_access(seed.db, asset, admin)
    else:
        assert permissions.project_events_denial(seed.db, project.id, admin.id, 1, True) is None
        assert permissions.project_events_denial(seed.db, project.id, admin.id, 1) is None
    seed.db.flush()
    [logged] = admin_log(seed.db, project.id)
    assert logged.payload["scope"] == scope
    if scope == "asset":
        assert logged.asset_id == asset.id
        assert logged.payload["required_role"] is None


@pytest.mark.parametrize(
    ("endpoint", "ids"),
    [("/assets/{one}", 1), ("/assets/batch", 3)],
    ids=["one asset per request", "many ids in one request"],
)
def test_an_asset_read_is_logged_whichever_endpoint_the_client_calls(
    seed, as_user, endpoint, ids,
):
    """`GET /assets/batch` is `GET /assets/{id}` for up to a hundred ids in one request, and
    it answers with presigned thumbnail URLs, so an administrator reading someone else's
    project through it has to leave the same row. It gated on `can_access_asset`, which
    writes none by design, so whether the read was recorded depended on which of the two
    endpoints the client happened to call. Still one row per request and project, however
    many ids the batch carries."""
    owner = seed.user()
    project = seed.project(owner)
    assets = [seed.media(project, owner, name=f"clip {i}") for i in range(ids)]
    admin = seed.user(superadmin=True)
    if endpoint == "/assets/batch":
        query = "&".join(f"ids={a.id}" for a in assets)
        resp = as_user(admin).get(f"/assets/batch?{query}")
        assert {a["id"] for a in resp.json()} == {str(a.id) for a in assets}
    else:
        resp = as_user(admin).get(f"/assets/{assets[0].id}")
    assert resp.status_code == 200
    seed.db.flush()
    [logged] = admin_log(seed.db, project.id)
    assert logged.user_id == admin.id
    assert logged.payload["scope"] == "asset"
    assert logged.payload["membership"] == "none"


@pytest.mark.parametrize("public", [True, False], ids=["public", "private"])
def test_a_public_project_logs_only_what_the_admin_role_itself_allowed(
    seed, as_user, admin, public,
):
    """Pinned, for a non-member admin: on a public project four reads and a posted comment
    write no row and a rename writes one; on a private project all six write one each.

    A public project is readable by every signed-in account and its comment routes are open
    to every signed-in account too, so the Admin role allowed nothing in either case and
    there is no administrative access to record. `require_project_visible` takes the admin
    branch only for a non-member on a *private* project, and `asset_access_reason` answers
    "public" before it considers the flag, which is what `require_asset_access` and the
    comment routes behind it go through. The other write gate is a different matter:
    `require_project_role` never consults `is_public`, so the rename leaves its row on a
    public project as well. The five further role writes the PR measures (settings, members,
    upload, share link, delete) take that same branch and are not repeated here.

    A project of its own per case, because the audit dedupes to one row per request *and
    project*: on a shared one an endpoint that stopped logging would hide behind the row
    another one left. Pinned so the decision cannot flip unnoticed in either direction,
    which is what the CHANGELOG's upgrade note and `docs/architecture.md` say out loud.
    """
    owner = seed.user()
    client = as_user(admin)
    for read in ("the project", "its asset list", "one asset", "a batch of ids"):
        project = seed.project(owner, public=public)
        one = seed.media(project, owner)
        two = seed.media(project, owner, name="second clip")
        path = {
            "the project": f"/projects/{project.id}",
            "its asset list": f"/projects/{project.id}/assets",
            "one asset": f"/assets/{one.id}",
            "a batch of ids": f"/assets/batch?ids={one.id}&ids={two.id}",
        }[read]
        assert client.get(path).status_code == 200, read
        seed.db.flush()
        assert len(admin_log(seed.db, project.id)) == (0 if public else 1), read
    discussed = seed.project(owner, public=public)
    asset = seed.media(discussed, owner)
    version = seed.versions_of(asset)[0]
    posted = client.post(
        f"/assets/{asset.id}/comments",
        json={"version_id": str(version.id), "body": "a note from the admin"},
    )
    assert posted.status_code == 201
    seed.db.flush()
    assert len(admin_log(seed.db, discussed.id)) == (0 if public else 1), "a comment"
    theirs = seed.project(owner, name="old name", public=public)
    renamed = client.patch(f"/projects/{theirs.id}", json={"name": "new name"})
    assert renamed.status_code == 200
    seed.db.flush()
    [logged] = admin_log(seed.db, theirs.id)
    assert logged.user_id == admin.id
    assert logged.payload["scope"] == "owner"
    assert logged.payload["membership"] == "none"


@pytest.mark.parametrize(
    ("public", "visibility", "rows"),
    [
        (False, "internal", 1),
        (False, "public", 0),
        (True, "internal", 0),
    ],
    ids=[
        "a private project's internal comment",
        "a comment the link alone allowed",
        "a public project's internal comment",
    ],
)
def test_a_share_link_comment_logs_what_the_admin_role_alone_allowed(
    seed, as_user, admin, public, visibility, rows,
):
    """The one comment route that is reached through a share link follows the same rule.

    A signed-in non-member admin holding a comment link may file an `internal` comment,
    which the share listing never returns and which an ordinary signed-in non-member is
    refused on a private project. The Admin role alone allowed that, so it is logged.
    Two neighbours say what the row means: a `public` comment is what the link itself
    allows anybody holding it, and on a public project the asset gate answers "public"
    before it considers the flag, so neither is an administrative reach and neither
    writes a row.

    A project of its own per case, because the audit dedupes to one row per request
    *and* project.
    """
    from apps.api.main import app
    from apps.api.middleware.auth import get_optional_user

    owner = seed.user()
    project = seed.project(owner, public=public)
    asset = seed.media(project, owner)
    link = ShareLink(
        token=f"tok-{uuid.uuid4().hex}", asset_id=asset.id,
        permission=SharePermission.comment, created_by=owner.id, is_enabled=True,
    )
    seed.db.add(link)
    seed.db.flush()
    client = as_user(admin)
    app.dependency_overrides[get_optional_user] = lambda: admin
    posted = client.post(
        f"/share/{link.token}/comment",
        json={"body": "a note from the admin", "visibility": visibility},
    )
    assert posted.status_code == 201
    seed.db.flush()
    filed = seed.db.query(Comment).filter(Comment.asset_id == asset.id).one()
    assert filed.visibility == visibility
    assert filed.author_id == admin.id
    assert len(admin_log(seed.db, project.id)) == rows


@pytest.mark.parametrize(
    "purge", ["the asset", "the whole project"],
    ids=["the asset is purged", "the project is purged"],
)
def test_the_admin_audit_outlives_a_purge_of_what_it_names(seed, as_user, monkeypatch, purge):
    """A read, a trash and a purge used to leave no record of the read: the retention
    cascade deletes a purged row's activity by `project_id` and by `asset_id`, and the
    audit row names both. The audit's whole job is to say an outsider was in there, so it
    stays; the foreign key is cleared, because what it pointed at is gone, and the id moves
    into `payload`. Ordinary activity on the same project still goes with it."""
    from apps.api.models.activity import ActivityLog as Row
    from apps.api.tasks import cleanup_tasks as ct
    monkeypatch.setattr(ct, "delete_object", lambda key: None)
    monkeypatch.setattr(ct, "delete_prefix", lambda key: None)

    owner = seed.user()
    project = seed.project(owner)
    asset = seed.media(project, owner)
    admin = seed.user(superadmin=True)
    assert as_user(admin).get(f"/assets/{asset.id}").status_code == 200
    ordinary = Row(project_id=project.id, asset_id=asset.id, action="created", payload={})
    seed.db.add(ordinary)
    seed.db.flush()
    [audit] = admin_log(seed.db, project.id)
    audit_id, ordinary_id = audit.id, ordinary.id

    seed.trash(asset if purge == "the asset" else project)
    counts = ct.PurgeCounts()
    if purge == "the asset":
        ct._purge_asset(seed.db, asset.id, counts)
    else:
        ct._purge_project(seed.db, project.id, counts)
    seed.db.flush()

    kept = seed.db.query(Row).filter(Row.id == audit_id).one()
    assert kept.payload["via"] == "superadmin"
    assert kept.asset_id is None
    assert kept.payload["purged_asset_id"] == str(asset.id)
    if purge != "the asset":
        assert kept.project_id is None
        assert kept.payload["purged_project_id"] == str(project.id)
    assert seed.db.query(Row).filter(Row.id == ordinary_id).count() == 0


@pytest.mark.parametrize(
    "case",
    ["a member's own write", "filtering a list per item", "a member subscribing",
     "a read-only request", "a read-only request on a dirty session"],
)
def test_which_requests_write_an_admin_access_row_and_which_never_do(seed, case):
    """`can_access_asset` is read per item to decide who a mention resolves to and who sees
    a comment; a row per item is the flood the audit has to avoid, and a member exercising
    their own right is no administrative reach even if they are a superadmin. A GET never
    commits, so its row would be dropped at session close: the helper `get_db` calls on its
    way out writes it, and only it, because half of somebody else's transaction is the
    worse bug by far."""
    owner = seed.user(superadmin=True)
    project = seed.project(owner)
    if case == "a member's own write":
        permissions.require_project_role(seed.db, project.id, owner, ProjectRole.owner)
    elif case == "filtering a list per item":
        admin = seed.user(superadmin=True)
        assets = [seed.asset(project, owner) for _ in range(20)]
        assert all(permissions.can_access_asset(seed.db, a, admin) for a in assets)
    elif case == "a member subscribing":
        assert permissions.project_events_denial(seed.db, project.id, owner.id, 1, True) is None
    else:
        admin = seed.user(superadmin=True)
        permissions.require_project_visible(seed.db, project.id, admin)
        if case.endswith("dirty session"):
            seed.db.add(Asset(
                project_id=project.id, name="half written", asset_type=AssetType.video,
                created_by=admin.id,
            ))
            assert permissions.persist_admin_access_audit(seed.db) == 0
            return
        assert permissions.persist_admin_access_audit(seed.db) == 1
        assert len(admin_log(seed.db, project.id)) == 1
        return
    seed.db.flush()
    assert admin_log(seed.db, project.id) == [], "not an administrative reach"


def test_a_read_only_request_commits_the_admin_access_row_on_its_way_out(seed, monkeypatch):
    """`get_db` is where a GET's row is written, so the wiring needs its own case: the gate
    leaves the row pending, the request commits nothing of its own, and without the call in
    the dependency's `finally` the row would be dropped at session close and the audit would
    show writes only."""
    from apps.api import database
    monkeypatch.setattr(database, "SessionLocal", lambda: seed.db)
    monkeypatch.setattr(seed.db, "close", lambda: None)
    owner = seed.user()
    project = seed.project(owner)
    admin = seed.user(superadmin=True)
    gen = database.get_db()
    permissions.require_project_visible(next(gen), project.id, admin)
    assert seed.db.new, "the gate adds the row without committing it"
    gen.close()
    assert not seed.db.new, "the dependency wrote the row on its way out"
    [logged] = admin_log(seed.db, project.id)
    assert logged.user_id == admin.id


def test_restoring_someone_elses_project_runs_through_the_gate_and_is_logged(seed, as_user):
    """`POST /projects/{id}/restore` is the one project endpoint whose subject is a project
    the gate would answer 404 for, so it used to spell the superadmin check out by hand and
    wrote no row: an outsider could take a project back out of the trash and leave no trace
    of having been there, while the upgrade note promises that every reach past an admin's
    own membership is logged. It now goes through `require_project_role` with the trashed
    project in hand, so the owner tier, the refusals and the audit row are the same ones
    every other reach gets. An owner restoring their own project is not an administrative
    reach and is still not logged."""
    owner = seed.user()
    project = seed.project(owner, deleted=True)
    admin = seed.user(superadmin=True)
    assert as_user(admin).post(f"/projects/{project.id}/restore").status_code == 200
    seed.db.refresh(project)
    assert project.deleted_at is None
    [logged] = admin_log(seed.db, project.id)
    assert logged.user_id == admin.id
    assert logged.payload == {
        "via": "superadmin", "membership": "none",
        "scope": "owner", "required_role": "owner",
    }
    mine = seed.project(owner, deleted=True)
    assert as_user(owner).post(f"/projects/{mine.id}/restore").status_code == 200
    assert admin_log(seed.db, mine.id) == [], "an owner's own restore is no admin reach"

# ── visibility, assets, the event stream and share links ──────────────────────

def test_visibility_and_asset_access_follow_the_same_rule_as_the_role_gate(seed):
    """A public project stays readable by a non-member, answered with None rather than a
    membership; a private one is not readable at all; and no flag reaches an asset whose
    project is in the trash."""
    owner = seed.user()
    project = seed.project(owner)
    asset = seed.asset(project, owner)
    admin = seed.user(superadmin=True)
    assert permissions.require_project_visible(
        seed.db, project.id, admin,
    ).role == ProjectRole.owner
    with pytest.raises(HTTPException) as refused:
        permissions.require_project_visible(seed.db, project.id, seed.user())
    assert refused.value.status_code == 403
    public = seed.project(seed.user(), public=True)
    assert permissions.require_project_visible(seed.db, public.id, seed.user()) is None
    assert permissions.can_access_asset(seed.db, asset, admin) is True
    assert permissions.can_access_asset(seed.db, asset, seed.user()) is False
    seed.trash(project)
    assert permissions.can_access_asset(seed.db, asset, admin) is False


@pytest.mark.parametrize(
    ("who", "bump", "expected"),
    [
        ("admin", 0, None),
        ("outsider", 0, "EVENTS_ACCESS_REVOKED"),
        ("admin", 1, "EVENTS_TOKEN_REVOKED"),
    ],
    ids=["admin may subscribe", "non-member is revoked", "a stale token beats the flag"],
)
def test_the_event_stream_and_a_share_link_follow_the_same_rules(seed, who, bump, expected):
    """The customer-facing share path reads nothing off a user: the flag cannot change
    which links resolve, and a link into a trashed project stays unresolvable."""
    owner = seed.user()
    project = seed.project(owner)
    caller = seed.user(superadmin=(who == "admin"))
    link = ShareLink(
        token=f"tok-{uuid.uuid4().hex}", project_id=project.id,
        permission=SharePermission.view, created_by=owner.id, is_enabled=True,
    )
    seed.db.add(link)
    seed.db.flush()
    denial = permissions.project_events_denial(
        seed.db, project.id, caller.id, caller.token_version + bump,
    )
    assert denial == (getattr(permissions, expected) if expected else None)
    assert permissions.validate_share_link(seed.db, link.token).id == link.id
    seed.trash(project)
    with pytest.raises(HTTPException) as refused:
        permissions.validate_share_link(seed.db, link.token)
    assert refused.value.status_code == 404

# ── over HTTP: reading and listing someone else's project ─────────────────────

@pytest.mark.parametrize("caller", ["admin", "outsider", "outsider on a public project"])
def test_who_opens_a_project_and_its_member_list_uninvited(seed, as_user, caller):
    """An admin reaches the project and its member list; the member list only ever holds the
    real member, and `role` stays the caller's own membership (null for an admin who is not
    in the project), which is what the web's `effectiveProjectRole` expects. A public
    project is readable by anyone, but who can reach it never is."""
    owner = seed.user()
    public = caller.endswith("public project")
    project = seed.project(owner, name="theirs", public=public)
    is_admin = caller == "admin"
    client = as_user(seed.user(superadmin=is_admin, name="caller"))
    body = client.get(f"/projects/{project.id}")
    members = client.get(f"/projects/{project.id}/members")
    assert members.status_code == (200 if is_admin else 403)
    if is_admin:
        assert body.json()["name"] == "theirs"
        assert body.json()["role"] is None
        assert [m["user_id"] for m in members.json()] == [str(owner.id)]
    elif not public:
        assert body.status_code == 403
        assert body.json()["detail"] == "Not a project member"


@pytest.mark.parametrize(
    "caller, expected",
    [
        ("owner", "owner"),
        ("viewer", "viewer"),
        ("admin who is a viewer", "viewer"),
        ("admin who is not a member", None),
        ("admin who is not a member of a public project", None),
    ],
)
def test_the_role_of_a_project_is_only_ever_a_stored_membership(seed, as_user, caller, expected):
    """`GET /projects/{id}` says what the caller's own membership is. The owner-equivalent
    stand-in that lets an admin through a private project is never stored, so it must not
    show up as `role`: the answer is the same null as on a public project and in
    `scope=all`. Members, and an admin's own row, still report their role."""
    owner = seed.user()
    public = caller.endswith("public project")
    project = seed.project(owner, public=public)
    if caller == "owner":
        user = owner
    else:
        user = seed.user(superadmin=caller.startswith("admin"))
        if caller.endswith("viewer"):
            seed.member(project, user, ProjectRole.viewer)
    body = as_user(user).get(f"/projects/{project.id}")
    assert body.status_code == 200
    assert body.json()["role"] == expected


def test_scope_all_shows_every_project_to_a_superadmin_and_to_nobody_else(seed, as_user):
    """The default is untouched: without the switch an admin sees what they always saw, and
    an unknown scope is rejected rather than silently treated as the default."""
    theirs = seed.project(seed.user(), name="theirs")
    admin = seed.user(superadmin=True)
    mine = seed.project(admin, name="mine")
    trashed = seed.project(seed.user(), name="gone", deleted=True)
    client = as_user(admin)
    all_ids = {p["id"] for p in client.get("/projects?scope=all").json()}
    mine_ids = {p["id"] for p in client.get("/projects").json()}
    assert {str(theirs.id), str(mine.id)} <= all_ids
    assert str(trashed.id) not in all_ids, "the trash is not a project list"
    assert str(mine.id) in mine_ids
    assert str(theirs.id) not in mine_ids
    assert client.get("/projects?scope=everything").status_code == 422
    outsider = seed.user()
    seed.project(outsider)
    refused = as_user(outsider).get("/projects?scope=all")
    assert refused.status_code == 403
    assert refused.json()["detail"] == "Admin access required"


def test_the_overview_endpoints_keep_a_narrow_contract(seed, as_user):
    """Owner names, asset counts and the originals/derived split were dropped with the
    columns that showed them; left in the response they would be back in the table within
    a release. Largest first, instance-wide, and the detail endpoint nests the versions."""
    owner = seed.user()
    big = seed.project(owner, name="big project")
    small = seed.project(owner, name="small project")
    seed.media(big, owner, original=100_000, derived=400_000)
    seed.media(small, owner, original=1_000, derived=2_000)
    client = as_user(seed.user(superadmin=True))
    body = client.get("/admin/storage").json()
    totals = [r["total_bytes"] for r in body["projects"]]
    assert totals == sorted(totals, reverse=True)
    assert set(body["projects"][0]) == {"project_id", "name", "total_bytes"}
    for gone in ("counted_sources", "original_bytes", "derived_bytes", "file_count"):
        assert gone not in body
    seed.media(big, owner, name="multi", versions=3, original=10, derived=0)
    detail = client.get(f"/admin/storage/projects/{big.id}").json()
    multi = next(a for a in detail["assets"] if a["name"] == "multi")
    # Newest first, and only the newest carries the flag the delete gate reads.
    assert [v["version_number"] for v in multi["versions"]] == [3, 2, 1]
    assert [v["is_latest"] for v in multi["versions"]] == [True, False, False]


@pytest.mark.parametrize(
    ("caller", "logged"),
    [("an outsider with the flag", True), ("a member with the flag", False)],
    ids=["uninvited", "their own membership covers it"],
)
def test_the_storage_tab_detail_is_logged_like_every_other_reach_into_one_project(
    seed, as_user, caller, logged,
):
    """`GET /admin/storage/projects/{id}` is the only endpoint on the admin router that
    reveals what is inside one project, the names of its files and their versions. It
    stopped at the superadmin check and wrote nothing, so the same administrator reading
    the same project was logged when they opened it in the app and not when they read its
    file list from the Storage tab, while the upgrade note promises that every reach past
    an admin's own membership is recorded. It now goes through `require_project_role` at
    the viewer tier with the project it already loaded, so the row, its payload and the
    one-per-request rule are the same ones every other reach gets.

    The instance-wide lists are deliberately not routed through it: `/admin/storage`,
    `/admin/trash` and `GET /projects?scope=all` answer what the instance holds, a name,
    a size and a count per project, and a row per listed project on every page open is
    the flood the dedupe in the gate exists to prevent.
    """
    owner = seed.user()
    project = seed.project(owner, name="theirs")
    seed.media(project, owner, name="their clip")
    admin = seed.user(superadmin=True)
    if not logged:
        seed.member(project, admin, ProjectRole.viewer)
    resp = as_user(admin).get(f"/admin/storage/projects/{project.id}")
    seed.db.flush()
    assert resp.status_code == 200
    assert [a["name"] for a in resp.json()["assets"]] == ["their clip"]
    rows = admin_log(seed.db, project.id)
    if not logged:
        assert rows == [], "a member reading their own project is no administrative reach"
        return
    [row] = rows
    assert row.user_id == admin.id
    assert row.payload == {
        "via": "superadmin", "membership": "none",
        "scope": "viewer", "required_role": "viewer",
    }

# ── deleting through the app's own trash ──────────────────────────────────────

def test_deleting_as_a_superadmin_puts_things_in_the_existing_trash(seed, as_user):
    """No new hard-delete path: the admin surface calls the same endpoint the asset menu
    calls, the row is soft-deleted, it shows up in the project's trash and it can be
    restored from there."""
    owner = seed.user()
    project = seed.project(owner)
    asset = seed.media(project, owner)
    admin = seed.user(superadmin=True)
    client = as_user(admin)
    assert client.delete(f"/assets/{asset.id}").status_code == 204
    seed.db.refresh(asset)
    assert asset.deleted_at is not None
    trash = client.get(f"/projects/{project.id}/trash").json()
    assert [a["id"] for a in trash["assets"]] == [str(asset.id)]
    assert client.post(f"/assets/{asset.id}/restore").status_code == 200
    seed.db.refresh(asset)
    assert asset.deleted_at is None

    # And the delete is in the activity log as an administrative reach.
    client.delete(f"/assets/{asset.id}")
    [logged] = admin_log(seed.db, project.id)
    assert logged.user_id == admin.id
    assert logged.payload["membership"] == "none"
    assert client.delete(f"/projects/{project.id}").status_code == 204
    seed.db.refresh(project)
    assert project.deleted_at is not None


@pytest.mark.parametrize(
    "role", [None, ProjectRole.viewer, ProjectRole.reviewer],
    ids=["outsider", "viewer", "reviewer"],
)
def test_nobody_below_editor_can_delete(seed, as_user, role):
    owner = seed.user()
    project = seed.project(owner)
    asset = seed.media(project, owner)
    other = seed.user()
    if role is not None:
        seed.member(project, other, role)
    client = as_user(other)
    assert client.delete(f"/assets/{asset.id}").status_code == 403
    assert client.delete(f"/projects/{project.id}").status_code == 403


@pytest.mark.parametrize("admin", [True, False], ids=["superadmin may", "outsider may not"])
def test_only_a_superadmin_uploads_into_a_project_they_are_not_in(
    seed, as_user, monkeypatch, admin,
):
    owner = seed.user()
    project = seed.project(owner)
    caller = seed.user(superadmin=admin)
    monkeypatch.setattr(
        "apps.api.routers.upload.create_multipart_upload",
        lambda key, content_type: "upload-1" if admin else pytest.fail(
            "an outsider must not reach S3",
        ),
    )
    resp = as_user(caller).post("/upload/initiate", json={
        "project_id": str(project.id),
        "asset_name": "admin upload",
        "original_filename": "admin.mp4",
        "mime_type": "video/mp4",
        "file_size_bytes": 1_000_000,
    })
    if not admin:
        assert resp.status_code == 403
        return
    assert resp.status_code == 200
    created = seed.db.query(Asset).filter(Asset.id == resp.json()["asset_id"]).one()
    assert created.project_id == project.id
    assert created.created_by == caller.id

# ── someone else's comment, and its attachment ────────────────────────────────

def _comment(db, asset, author, body="theirs"):
    version = db.query(AssetVersion).filter(AssetVersion.asset_id == asset.id).one()
    c = Comment(asset_id=asset.id, version_id=version.id, author_id=author.id, body=body)
    db.add(c)
    db.flush()
    return c


@pytest.mark.parametrize("role", ["superadmin", *BELOW_ADMIN])
def test_only_a_superadmin_moderates_a_comment_and_an_attachment_they_do_not_own(
    seed, as_user, monkeypatch, role,
):
    """The comment route used to query project_members itself, so an administrator could
    put the whole project in the trash but not fix one comment in it. Unchanged for anyone
    below superadmin, the message included; a project owner still moderates their own
    project, and that is not an admin reach."""
    is_admin = role == "superadmin"
    owner = seed.user()
    project = seed.project(owner)
    asset = seed.media(project, owner)
    comment = _comment(seed.db, asset, owner)
    attachment = CommentAttachment(
        comment_id=comment.id, file_type="image", s3_key="attachments/x.png",
        original_filename="x.png", file_size_bytes=10,
    )
    seed.db.add(attachment)
    seed.db.flush()
    # The attachment gate is checked for the roles it is written for: an admin
    # may, a viewer may not. An editor's own attachment rights are unchanged by
    # this PR and are covered where that route's own tests live.
    checks_attachment = is_admin or role == ProjectRole.viewer
    monkeypatch.setattr(
        "apps.api.services.s3_service.delete_object",
        (lambda key: None) if is_admin else (
            lambda key: pytest.fail("a viewer must not reach S3")
        ),
    )
    caller = seed.user(superadmin=is_admin)
    if not is_admin and role is not None:
        seed.member(project, caller, role)
    client = as_user(caller)
    edited = client.patch(f"/comments/{comment.id}", json={"body": "edited by admin"})
    dropped = (
        client.delete(f"/comments/{comment.id}/attachments/{attachment.id}")
        if checks_attachment else None
    )
    if not is_admin:
        removed = client.delete(f"/comments/{comment.id}")
        if role is None:
            # Not in the project at all, so the comment is not theirs to see:
            # the same 404 as an unknown id, not a refusal that confirms it.
            for r in (edited, removed):
                assert r.status_code == 404
                assert r.json()["detail"] == "Comment not found"
        else:
            assert edited.status_code == 403
            assert edited.json()["detail"] == "Can only edit your own comments"
            if dropped is not None:
                assert dropped.status_code == 403
                assert dropped.json()["detail"] == "Not authorized to delete this attachment"
            assert removed.status_code == 403
            assert removed.json()["detail"] == "Can only delete your own comments"
        seed.db.refresh(comment)
        assert comment.body == "theirs"
        assert comment.deleted_at is None
        # The owner still moderates their own project, and that is no admin reach.
        assert as_user(owner).patch(
            f"/comments/{comment.id}", json={"body": "owner edit"},
        ).status_code == 200
        assert admin_log(seed.db, project.id) == []
        return
    assert edited.status_code == 200
    assert edited.json()["body"] == "edited by admin"
    assert dropped.status_code == 204
    seed.db.refresh(comment)
    assert comment.body == "edited by admin"
    # Recorded as an administrative reach, like the delete path.
    [logged] = admin_log(seed.db, project.id)
    assert logged.user_id == caller.id
    assert logged.payload["membership"] == "none"
    assert client.delete(f"/comments/{comment.id}").status_code == 204
    seed.db.refresh(comment)
    assert comment.deleted_at is not None


# ── what the flag deliberately does not change ────────────────────────────────

def test_an_original_download_still_keys_on_real_membership(seed):
    """Deliberately unchanged: the download helper asks who is a member, not who is an admin.

    With original downloads off, a non-member admin is treated like any other non-member
    and gets the transcode, while the creator and the project's members get the master.
    `may_download_original` is shared with the share-link download routes, so an
    instance-admin branch in it would also decide what a link holder is served, and on a
    public project an original would leave no `admin_project_access` row. An admin who
    needs the master adds themselves to the project, which is a membership change and is
    logged, or turns the instance setting on.
    """
    owner = seed.user()
    project = seed.project(owner)
    asset = seed.asset(project, owner)
    admin = seed.user(superadmin=True)
    outsider = seed.user()
    assert get_allow_original_downloads(seed.db) is False
    assert downloads.may_download_original(seed.db, asset, owner) is True
    assert downloads.may_download_original(seed.db, asset, admin) is False
    assert downloads.may_download_original(seed.db, asset, outsider) is False
    assert downloads.original_allowed_for_download(
        seed.db, asset, admin, rendition="original", prefer_original=False,
    ) is False
    # Membership is the thing that flips it, for an admin as for anybody else.
    seed.member(project, admin, ProjectRole.viewer)
    assert downloads.may_download_original(seed.db, asset, admin) is True
