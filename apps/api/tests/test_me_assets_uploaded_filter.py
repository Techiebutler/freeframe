"""`GET /me/assets?filter=uploaded`: the assets the caller uploaded a version of (#399).

`filter=owned` is `Asset.created_by`, the creator of the ASSET, which misses
the uploads panel's history in two directions: a new version uploaded onto a
colleague's asset is the caller's upload and is not listed, and an asset
created long ago is paged by that date, so a version the caller sent of it
today sits pages down. `uploaded` is `AssetVersion.created_by`, newest upload
first, and each row names the version it is listed for in `uploaded_version`,
which is not always `latest_version`.

`owned` keeps its meaning (the assets page has an Owned tab, where the asset's
creator is the right answer), and `test_me_assets_owned_filter.py` still pins
it.
"""
import uuid
from datetime import datetime, timedelta, timezone

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _seed(real_db):
    """The caller and a colleague, both editors in one project."""
    from apps.api.models.user import User
    from apps.api.models.project import Project, ProjectType, ProjectMember, ProjectRole

    caller = User(email=f"uploaded-a-{uuid.uuid4()}@t.local", name="caller")
    colleague = User(email=f"uploaded-b-{uuid.uuid4()}@t.local", name="colleague")
    real_db.add_all([caller, colleague]); real_db.flush()

    project = Project(name="t", project_type=ProjectType.personal, created_by=colleague.id)
    real_db.add(project); real_db.flush()
    real_db.add_all([
        ProjectMember(project_id=project.id, user_id=colleague.id, role=ProjectRole.owner),
        ProjectMember(project_id=project.id, user_id=caller.id, role=ProjectRole.editor),
    ])
    real_db.flush()
    return caller, colleague, project


def _asset(real_db, project, owner, name, day):
    """An asset `owner` created on `day`, with its v1, uploaded by them then."""
    from apps.api.models.asset import Asset, AssetType

    a = Asset(project_id=project.id, name=name, asset_type=AssetType.video,
              created_by=owner.id, created_at=T0 + timedelta(days=day))
    real_db.add(a); real_db.flush()
    _version(real_db, a, owner, 1, day)
    return a


def _version(real_db, asset, uploader, number, day, deleted=False, status=None):
    """Version `number` of `asset`, uploaded by `uploader` on `day`, with its file."""
    from apps.api.models.asset import AssetVersion, FileType, MediaFile, ProcessingStatus

    when = T0 + timedelta(days=day)
    v = AssetVersion(asset_id=asset.id, version_number=number,
                     processing_status=status or ProcessingStatus.ready,
                     created_by=uploader.id, created_at=when,
                     deleted_at=when + timedelta(hours=1) if deleted else None)
    real_db.add(v); real_db.flush()
    real_db.add(MediaFile(version_id=v.id, file_type=FileType.video,
                          original_filename=f"{asset.name}-v{number}.mov",
                          mime_type="video/quicktime", file_size_bytes=number,
                          s3_key_raw=f"raw/{v.id}/original.mov"))
    real_db.flush()
    return v


def _uploaded(real_db, caller, **kw):
    from apps.api.routers.me import list_my_assets

    params = {"filter": "uploaded", "q": None, "skip": 0, "limit": 20, **kw}
    return list_my_assets(db=real_db, current_user=caller, **params)


def _names(rows):
    return [r.name for r in rows]


def test_the_response_names_the_upload_over_http(live_db, as_user):
    """What the uploads panel reads, as it arrives: `uploaded_version` with its
    file, next to a `latest_version` that is the colleague's."""
    caller, colleague, project = _seed(live_db)
    theirs = _asset(live_db, project, colleague, "theirs", day=0)
    mine = _version(live_db, theirs, caller, 2, day=1)
    _version(live_db, theirs, colleague, 3, day=2)

    r = as_user(caller).get("/me/assets?filter=uploaded&skip=0&limit=20")

    assert r.status_code == 200, r.text
    [row] = r.json()
    assert row["uploaded_version"]["id"] == str(mine.id)
    assert row["uploaded_version"]["created_by"] == str(caller.id)
    assert row["uploaded_version"]["files"][0]["original_filename"] == "theirs-v2.mov"
    assert row["latest_version"]["version_number"] == 3


def test_uploaded_lists_a_version_the_caller_uploaded_onto_someone_elses_asset(real_db):
    """The case `owned` leaves out, and the version it is listed for.

    The colleague created the asset and has uploaded again since, so the asset's
    latest version is theirs. The row is still the caller's upload: the panel
    shows its file, its status and its time, not the colleague's.
    """
    from apps.api.routers.me import list_my_assets

    caller, colleague, project = _seed(real_db)
    theirs = _asset(real_db, project, colleague, "theirs", day=0)
    mine = _version(real_db, theirs, caller, 2, day=1)
    _version(real_db, theirs, colleague, 3, day=2)
    _asset(real_db, project, colleague, "untouched", day=3)

    rows = _uploaded(real_db, caller)
    owned = list_my_assets(filter="owned", q=None, skip=0, limit=20,
                           db=real_db, current_user=caller)

    assert _names(rows) == ["theirs"]
    assert _names(owned) == []
    row = rows[0]
    assert row.uploaded_version.id == mine.id
    assert row.uploaded_version.created_by == caller.id
    assert [f.original_filename for f in row.uploaded_version.files] == ["theirs-v2.mov"]
    # The asset's own fields are as every listing reports them.
    assert row.latest_version.version_number == 3
    assert row.latest_version.files[0].original_filename == "theirs-v3.mov"


def test_uploaded_pages_by_the_callers_newest_upload_not_by_the_asset(real_db):
    """An asset created long ago that the caller sent a version of today comes
    first, where the panel, which sorts by the upload's time, lists it."""
    caller, colleague, project = _seed(real_db)
    old = _asset(real_db, project, caller, "old", day=0)
    _asset(real_db, project, caller, "recent", day=5)
    _asset(real_db, project, colleague, "colleagues", day=6)
    _version(real_db, old, caller, 2, day=9)

    rows = _uploaded(real_db, caller)

    assert _names(rows) == ["old", "recent"]
    assert [r.uploaded_version.version_number for r in rows] == [2, 1]
    assert [r.uploaded_version.created_at for r in rows] == [
        T0 + timedelta(days=9), T0 + timedelta(days=5),
    ]
    # Paged in that same order.
    assert _names(_uploaded(real_db, caller, limit=1)) == ["old"]
    assert _names(_uploaded(real_db, caller, skip=1, limit=1)) == ["recent"]


def test_a_deleted_version_is_not_an_upload(real_db):
    """A version deleted on its own, a discarded upload included, no longer
    counts: the asset is listed for the caller's newest live version, or not at
    all when they have none left."""
    caller, colleague, project = _seed(real_db)
    discarded = _asset(real_db, project, colleague, "discarded", day=0)
    _version(real_db, discarded, caller, 2, day=1, deleted=True)
    mine = _asset(real_db, project, caller, "mine", day=2)
    _version(real_db, mine, caller, 2, day=3, deleted=True)

    rows = _uploaded(real_db, caller)

    assert _names(rows) == ["mine"]
    assert rows[0].uploaded_version.version_number == 1
    assert rows[0].uploaded_version.created_at == T0 + timedelta(days=2)


def test_an_upload_that_has_not_finished_or_failed_is_still_the_callers(real_db):
    """The panel lists uploads in every state, so the filter takes them all, and
    names the unfinished one even though the asset shows the version before it."""
    from apps.api.models.asset import ProcessingStatus

    caller, colleague, project = _seed(real_db)
    theirs = _asset(real_db, project, colleague, "theirs", day=0)
    sending = _version(real_db, theirs, caller, 2, day=1, status=ProcessingStatus.uploading)
    broken = _asset(real_db, project, colleague, "broken", day=2)
    failed = _version(real_db, broken, caller, 2, day=3, status=ProcessingStatus.failed)

    rows = {r.name: r for r in _uploaded(real_db, caller)}

    assert rows["theirs"].uploaded_version.id == sending.id
    assert rows["theirs"].latest_version.version_number == 1
    assert rows["broken"].uploaded_version.id == failed.id


def test_uploaded_lists_only_what_the_caller_can_still_open(real_db):
    """Like every other filter: an upload is a record of the past and not a way
    in, so once the caller has left the project its assets leave the list."""
    from apps.api.models.project import ProjectMember

    caller, colleague, project = _seed(real_db)
    theirs = _asset(real_db, project, colleague, "theirs", day=0)
    _version(real_db, theirs, caller, 2, day=1)
    assert _names(_uploaded(real_db, caller)) == ["theirs"]

    real_db.query(ProjectMember).filter(
        ProjectMember.project_id == project.id, ProjectMember.user_id == caller.id,
    ).update({"deleted_at": T0 + timedelta(days=2)})
    real_db.flush()

    assert _uploaded(real_db, caller) == []


def test_a_trashed_asset_folder_or_project_leaves_the_list(live_db, as_user):
    """Trash goes through the real routes: an asset trashed on its own, an
    asset inside a subfolder of a trashed folder, and every asset of a trashed
    project all leave the caller's uploads, while a live one stays.

    Folder trash reaches the asset only through the `deleted_at` it cascades
    onto the assets below it, and `accessible_asset_clause` checks only that
    the project is live, so the `Asset.deleted_at` filter in the `uploaded`
    branch is what drops the first two.
    """
    from apps.api.models.folder import Folder

    caller, colleague, project = _seed(live_db)
    top = Folder(project_id=project.id, name="top", created_by=colleague.id)
    live_db.add(top); live_db.flush()
    inner = Folder(project_id=project.id, name="inner", parent_id=top.id, created_by=colleague.id)
    live_db.add(inner); live_db.flush()

    kept = _asset(live_db, project, colleague, "kept", day=0)
    trashed = _asset(live_db, project, colleague, "trashed", day=1)
    nested = _asset(live_db, project, colleague, "nested", day=2)
    nested.folder_id = inner.id
    live_db.flush()
    for i, a in enumerate([kept, trashed, nested]):
        _version(live_db, a, caller, 2, day=3 + i)
    assert sorted(_names(_uploaded(live_db, caller))) == ["kept", "nested", "trashed"]

    owner = as_user(colleague)
    assert owner.delete(f"/assets/{trashed.id}").status_code == 204
    assert owner.delete(f"/folders/{top.id}").status_code == 204
    live_db.expire_all()

    assert _names(_uploaded(live_db, caller)) == ["kept"]
    r = as_user(caller).get("/me/assets?filter=uploaded&skip=0&limit=20")
    assert r.status_code == 200, r.text
    assert [row["name"] for row in r.json()] == ["kept"]

    assert as_user(colleague).delete(f"/projects/{project.id}").status_code == 204
    live_db.expire_all()

    assert _uploaded(live_db, caller) == []


def test_uploaded_searches_by_asset_name(real_db):
    caller, _colleague, project = _seed(real_db)
    _asset(real_db, project, caller, "Interview", day=0)
    _asset(real_db, project, caller, "B-roll", day=1)

    assert _names(_uploaded(real_db, caller, q="inter")) == ["Interview"]


def test_other_filters_do_not_carry_an_uploaded_version(real_db):
    """`uploaded_version` is the version a row is listed for under `uploaded`;
    elsewhere no version was asked about, so it stays null."""
    from apps.api.routers.me import list_my_assets

    caller, _colleague, project = _seed(real_db)
    _asset(real_db, project, caller, "mine", day=0)

    for arm in ("owned", None):
        rows = list_my_assets(filter=arm, q=None, skip=0, limit=20,
                              db=real_db, current_user=caller)
        assert _names(rows) == ["mine"]
        assert rows[0].uploaded_version is None
