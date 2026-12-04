"""Who a comment, its thread and what quotes it reach, measured against Postgres.

Every read of a comment outside the asset's listing has to agree with that
listing about who may read it:

  * a route that takes a bare comment id (`PATCH`, `DELETE`, resolve, react,
    reactions, attachments) serves only a caller who can reach the asset right
    now, and only a comment the asset's listing still shows (not one in a thread
    that begins on a deleted version, nor one under a deleted comment). Having
    written the comment is not a standing grant. Anyone else gets the 404 an
    unknown id gets, and a reply route answers such a parent as an unknown one;
  * a response that carries a thread carries what the caller's own listing would
    show of it, by the same builder;
  * a share link's listing names its guests but not their addresses, and on a
    link with "Show all versions" off it lists the one version the link shows;
  * `GET /me/notifications` and `GET /me/assets` leave out assets the user can
    no longer open, and notifications about comments the listing no longer shows,
    the bell in its query so its cost does not grow with what it leaves out;
  * an administrator outside the project who reaches a comment by id is logged.

Through the real app, with the savepoint session from
`test_share_links_trashed_content`.
"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from apps.api.tests.test_share_links_trashed_content import _auth, client, db  # noqa: F401

NOT_FOUND = {"detail": "Comment not found"}
TEAM_NOTE = "team-only reply"


class W:
    pass


def _user(db, name, **kw):
    from apps.api.models.user import User
    u = User(email=f"{name}-{uuid.uuid4().hex[:8]}@t.local", name=name, **kw)
    db.add(u); db.flush(); db.refresh(u)
    return u


@pytest.fixture(autouse=True)
def _no_mail(monkeypatch):
    """Mentions here would queue real mention emails on the shared dispatch pool,
    and a broker that never answers keeps that pool full for later tests."""
    monkeypatch.setattr("apps.api.routers.comments.send_task_safe", lambda *a, **k: None)


@pytest.fixture
def s3(monkeypatch):
    """Readable presigned URLs, and a record of every object deleted."""
    import apps.api.services.s3_service as s3_service
    deleted = []
    monkeypatch.setattr(s3_service, "generate_presigned_get_url",
                        lambda key, **k: f"https://s3.test/{key}?sig")
    monkeypatch.setattr(s3_service, "generate_presigned_put_url", lambda key, **k: "https://put.test")
    monkeypatch.setattr(s3_service, "delete_object", lambda key: deleted.append(key))
    return deleted


@pytest.fixture
def w(db, client, s3):
    from apps.api.models.project import Project, ProjectType, ProjectMember, ProjectRole
    from apps.api.models.asset import (Asset, AssetType, AssetVersion, MediaFile, FileType,
                                       ProcessingStatus)
    from apps.api.models.share import AssetShare
    w = W()
    w.deleted_objects = s3
    for n in ("owner", "editor", "viewer", "former", "direct", "linkuser", "outsider"):
        setattr(w, n, _user(db, n))
    w.project = Project(name="P", project_type=ProjectType.team, created_by=w.owner.id)
    db.add(w.project); db.flush()
    for u, role in ((w.owner, ProjectRole.owner), (w.editor, ProjectRole.editor),
                    (w.viewer, ProjectRole.viewer), (w.former, ProjectRole.reviewer)):
        db.add(ProjectMember(project_id=w.project.id, user_id=u.id, role=role))
    w.A = Asset(project_id=w.project.id, name="A", asset_type=AssetType.video,
                created_by=w.owner.id, last_version_number=2)
    db.add(w.A); db.flush()
    w.v = []
    for n in (1, 2):
        v = AssetVersion(asset_id=w.A.id, version_number=n, processing_status=ProcessingStatus.ready,
                         created_by=w.owner.id)
        db.add(v); db.flush()
        db.add(MediaFile(version_id=v.id, file_type=FileType.video, original_filename=f"A{n}.mov",
                         mime_type="video/quicktime", file_size_bytes=1000,
                         s3_key_raw=f"raw/{v.id}.mov", s3_key_processed=f"p/{v.id}/m.m3u8",
                         s3_key_thumbnail=f"t/{v.id}.jpg", duration_seconds=10.0, fps=24.0))
        w.v.append(v)
    db.flush()
    w.dshare = AssetShare(asset_id=w.A.id, shared_with_user_id=w.direct.id, shared_by=w.owner.id)
    db.add(w.dshare); db.flush()
    r = client.post(f"/assets/{w.A.id}/share", json={"permission": "comment"}, headers=_auth(w.owner))
    assert r.status_code == 201, r.text
    w.token = r.json()["token"]
    return w


def _comment(client, w, user, body, **extra):
    r = client.post(f"/assets/{w.A.id}/comments",
                    json={"version_id": str(w.v[1].id), "body": body, **extra}, headers=_auth(user))
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _reply(client, w, parent_id, body, visibility="public", user=None):
    r = client.post(f"/assets/{w.A.id}/comments/{parent_id}/replies",
                    json={"version_id": str(w.v[1].id), "body": body, "visibility": visibility},
                    headers=_auth(user or w.owner))
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _attach(client, w, comment_id, user, name="notes.pdf"):
    r = client.post(f"/comments/{comment_id}/attachments",
                    json={"file_name": name, "file_size": 10, "content_type": "application/pdf"},
                    headers=_auth(user))
    assert r.status_code == 201, r.text
    return r.json()["attachment_id"]


def _bodies(thread):
    out = []
    for r in thread.get("replies", []):
        out.append(r["body"])
        out.extend(_bodies(r))
    return out


def _end_access(client, db, w, ending, me):
    """End `me`'s reach to asset A the way `ending` says."""
    if ending == "link-revoked":
        assert client.delete(f"/share/{w.token}", headers=_auth(w.owner)).status_code == 204
    elif ending == "link-disabled":
        assert client.patch(f"/share/{w.token}", json={"is_enabled": False},
                            headers=_auth(w.owner)).status_code == 200
    elif ending == "member-removed":
        assert client.delete(f"/projects/{w.project.id}/members/{me.id}",
                             headers=_auth(w.owner)).status_code == 204
    elif ending == "share-removed":
        # No route removes an asset's direct share; this is what the folder route does.
        w.dshare.deleted_at = datetime.now(timezone.utc); db.flush()
    elif ending == "asset-trashed":
        assert client.delete(f"/assets/{w.A.id}", headers=_auth(w.owner)).status_code == 204
    elif ending == "project-made-private":
        pass  # the `ended` fixture makes the project private again itself
    db.expire_all()


# Who wrote the comment, and how their reach to the asset ends. "link-live" is a
# signed-in non-member who commented through a link that is still live: the link
# reaches the share routes, never the asset routes.
ENDINGS = [
    ("linkuser", "link-live"),
    ("linkuser", "link-revoked"),
    ("linkuser", "link-disabled"),
    ("former", "member-removed"),
    ("direct", "share-removed"),
    ("outsider", "project-made-private"),
    ("linkuser", "asset-trashed"),
    ("viewer", "asset-trashed"),
]


@pytest.fixture
def ended(client, db, w, request):
    """`me` wrote a comment with an attachment while they could; the team then
    replied, internally and not, with files; and then `me`'s reach ended."""
    from apps.api.models.project import Project
    who, ending = request.param
    me = getattr(w, who)
    if who == "linkuser":
        r = client.post(f"/share/{w.token}/comment", json={"body": "mine"}, headers=_auth(me))
        assert r.status_code == 201, r.text
        own = r.json()["id"]
        own_att = None
    else:
        if ending == "project-made-private":
            db.query(Project).filter(Project.id == w.project.id).update({"is_public": True})
            db.flush()
        own = _comment(client, w, me, "mine")
        own_att = _attach(client, w, own, me, "mine.png")
    team_reply = _reply(client, w, own, TEAM_NOTE, visibility="internal")
    _attach(client, w, team_reply, w.owner, "team-notes.pdf")
    if ending == "project-made-private":
        db.query(Project).filter(Project.id == w.project.id).update({"is_public": False})
        db.flush()
    _end_access(client, db, w, ending, me)
    if ending != "asset-trashed":
        _reply(client, w, own, "written after", visibility="public")
    return me, ending, own, own_att


@pytest.mark.parametrize("ended", ENDINGS, indirect=True, ids=[f"{a}-{b}" for a, b in ENDINGS])
def test_an_author_who_cannot_reach_the_asset_cannot_reach_the_comment(client, db, w, ended):
    from apps.api.models.comment import Comment, CommentAttachment, CommentReaction
    me, ending, own, own_att = ended
    h = _auth(me)
    assert client.get(f"/assets/{w.A.id}/comments", headers=h).status_code in (403, 404)

    calls = {
        "edit": client.patch(f"/comments/{own}", json={"body": "rewritten"}, headers=h),
        "resolve": client.post(f"/comments/{own}/resolve", headers=h),
        "react": client.post(f"/comments/{own}/react", json={"emoji": "+1"}, headers=h),
        "reactions": client.get(f"/comments/{own}/reactions", headers=h),
        "attach": client.post(f"/comments/{own}/attachments",
                              json={"file_name": "x.png", "file_size": 1, "content_type": "image/png"},
                              headers=h),
        "delete": client.delete(f"/comments/{own}", headers=h),
    }
    if own_att is not None:
        calls["delete-attachment"] = client.delete(f"/comments/{own}/attachments/{own_att}", headers=h)
    for name, r in calls.items():
        assert (r.status_code, r.json()) == (404, NOT_FOUND), (name, r.status_code, r.text)
        assert TEAM_NOTE not in r.text and "s3.test" not in r.text, name

    db.expire_all()
    row = db.get(Comment, uuid.UUID(own))
    assert row.body == "mine" and row.deleted_at is None and row.resolved is False
    assert db.query(CommentReaction).filter(CommentReaction.comment_id == row.id).count() == 0
    assert db.query(CommentAttachment).filter(CommentAttachment.comment_id == row.id).count() == (
        1 if own_att else 0)
    assert w.deleted_objects == []


@pytest.mark.parametrize("who", ["owner", "editor", "viewer", "direct"])
def test_an_author_who_can_reach_the_asset_edits_and_deletes_as_before(client, db, w, who):
    """Unchanged for anyone with access: the edit answers with the whole thread
    their listing shows, team-only replies and guest addresses included."""
    me = getattr(w, who)
    own = _comment(client, w, me, "mine")
    att = _attach(client, w, own, me)
    _reply(client, w, own, TEAM_NOTE, visibility="internal")
    g = client.post(f"/share/{w.token}/comment",
                    json={"body": "guest says", "parent_id": own,
                          "guest_email": "guest@client.test", "guest_name": "Gee"})
    assert g.status_code == 201, g.text

    r = client.patch(f"/comments/{own}", json={"body": "edited"}, headers=_auth(me))
    assert r.status_code == 200, r.text
    assert r.json()["body"] == "edited"
    assert sorted(_bodies(r.json())) == sorted([TEAM_NOTE, "guest says"])
    [listed] = [c for c in client.get(f"/assets/{w.A.id}/comments", headers=_auth(me)).json()
                if c["id"] == own]
    assert listed["replies"] == r.json()["replies"]
    guest_reply = next(x for x in r.json()["replies"] if x["body"] == "guest says")
    assert guest_reply["guest_author"]["email"] == "guest@client.test"

    resolved = client.post(f"/comments/{own}/resolve", headers=_auth(me))
    assert resolved.status_code == 200 and resolved.json()["replies"] == listed["replies"]
    assert client.post(f"/comments/{own}/react", json={"emoji": "+1"}, headers=_auth(me)).status_code == 204
    assert client.get(f"/comments/{own}/reactions", headers=_auth(me)).status_code == 200
    assert client.delete(f"/comments/{own}/attachments/{att}", headers=_auth(me)).status_code == 204
    assert len(w.deleted_objects) == 1
    assert client.delete(f"/comments/{own}", headers=_auth(me)).status_code == 204


def test_moderation_of_someone_elses_comment_is_unchanged(client, db, w):
    """Owner may edit and delete a member's comment, an editor may drop its
    attachment, a viewer may do neither and is told so (they can see it)."""
    theirs = _comment(client, w, w.viewer, "viewer's")
    att = _attach(client, w, theirs, w.viewer)
    r = client.patch(f"/comments/{theirs}", json={"body": "x"}, headers=_auth(w.editor))
    assert (r.status_code, r.json()["detail"]) == (403, "Can only edit your own comments")
    r = client.delete(f"/comments/{theirs}", headers=_auth(w.editor))
    assert (r.status_code, r.json()["detail"]) == (403, "Can only delete your own comments")
    mine = _comment(client, w, w.editor, "editor's")
    r = client.delete(f"/comments/{mine}/attachments/{_attach(client, w, mine, w.editor)}",
                      headers=_auth(w.viewer))
    assert (r.status_code, r.json()["detail"]) == (403, "Not authorized to delete this attachment")
    assert client.delete(f"/comments/{theirs}/attachments/{att}", headers=_auth(w.editor)).status_code == 204
    assert client.patch(f"/comments/{theirs}", json={"body": "by owner"},
                        headers=_auth(w.owner)).status_code == 200
    assert client.delete(f"/comments/{theirs}", headers=_auth(w.owner)).status_code == 204


def test_a_stranger_gets_the_unknown_id_answer(client, db, w):
    own = _comment(client, w, w.owner, "the team's")
    for r in (
        client.patch(f"/comments/{own}", json={"body": "x"}, headers=_auth(w.outsider)),
        client.delete(f"/comments/{own}", headers=_auth(w.outsider)),
        client.post(f"/comments/{own}/resolve", headers=_auth(w.outsider)),
        client.patch(f"/comments/{uuid.uuid4()}", json={"body": "x"}, headers=_auth(w.outsider)),
    ):
        assert (r.status_code, r.json()) == (404, NOT_FOUND)


def test_the_single_comment_builder_honours_the_share_rule(db, w, client):
    """`_build_comment_response` is the listing's builder: with `exclude_internal`
    it drops a team-only reply and everything under it, as the share listing does."""
    from apps.api.models.comment import Comment
    from apps.api.routers.comments import _build_comment_response
    top = _comment(client, w, w.owner, "top")
    internal = _reply(client, w, top, TEAM_NOTE, visibility="internal")
    _reply(client, w, internal, "under the team note")
    _reply(client, w, top, "public answer")
    row = db.get(Comment, uuid.UUID(top))
    assert sorted(_bodies(_build_comment_response(row, db).model_dump())) == sorted(
        [TEAM_NOTE, "under the team note", "public answer"])
    assert _bodies(_build_comment_response(row, db, exclude_internal=True).model_dump()) == [
        "public answer"]


# ── the share link's own listing ────────────────────────────────────────────

def _share_list(client, w, query=""):
    r = client.get(f"/share/{w.token}/comments{query}")
    assert r.status_code == 200, r.text
    return r.json()


def _flat(cs):
    out = []
    for c in cs:
        out.append(c)
        out.extend(_flat(c.get("replies", [])))
    return out


def test_the_share_listing_names_guests_without_their_addresses(client, db, w):
    a = client.post(f"/share/{w.token}/comment",
                    json={"body": "one", "guest_email": "one@client.test", "guest_name": "One"})
    assert a.status_code == 201
    assert a.json()["guest_author"] == {"id": a.json()["guest_author"]["id"], "name": "One", "email": None}
    b = client.post(f"/share/{w.token}/comment",
                    json={"body": "two", "parent_id": a.json()["id"],
                          "guest_email": "two@other.test", "guest_name": "Two"})
    assert b.status_code == 201
    for headers in ({}, _auth(w.linkuser), _auth(w.owner)):
        listed = client.get(f"/share/{w.token}/comments", headers=headers).json()
        guests = [c["guest_author"] for c in _flat(listed) if c["guest_author"]]
        assert sorted(g["name"] for g in guests) == ["One", "Two"]
        assert all(g["email"] is None for g in guests)
        assert "client.test" not in str(listed) and "other.test" not in str(listed)
    # The team's own listing, behind asset access, still carries them.
    team = client.get(f"/assets/{w.A.id}/comments", headers=_auth(w.owner)).json()
    assert {c["guest_author"]["email"] for c in _flat(team) if c["guest_author"]} == {
        "one@client.test", "two@other.test"}


def test_a_latest_only_link_lists_the_latest_versions_comments_alone(client, db, w):
    old = client.post(f"/assets/{w.A.id}/comments",
                      json={"version_id": str(w.v[0].id), "body": "on v1"}, headers=_auth(w.owner))
    assert old.status_code == 201
    _comment(client, w, w.owner, "on v2")
    _comment(client, w, w.owner, "team v2", visibility="internal")

    def bodies(q=""):
        return sorted(c["body"] for c in _share_list(client, w, q))

    # "Show all versions" on: every version's comments, as before.
    assert bodies() == ["on v1", "on v2"]
    assert bodies(f"?version_id={w.v[0].id}") == ["on v1"]
    assert client.patch(f"/share/{w.token}", json={"show_versions": False},
                        headers=_auth(w.owner)).status_code == 200
    assert bodies() == ["on v2"]
    assert bodies(f"?version_id={w.v[1].id}") == ["on v2"]
    assert bodies(f"?version_id={w.v[0].id}") == []
    assert bodies("?latest_only=true") == ["on v2"]


# ── notifications ───────────────────────────────────────────────────────────

def _notes(client, user):
    r = client.get("/me/notifications", headers=_auth(user))
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.parametrize("who,ending", [("former", "member-removed"), ("direct", "share-removed")])
def test_notifications_go_once_the_asset_cannot_be_opened(client, db, w, who, ending):
    me = getattr(w, who)
    own = _comment(client, w, me, "mine")
    _comment(client, w, w.owner, f"ping @{me.email}", visibility="internal",
             mention_user_ids=[str(me.id)])
    _reply(client, w, own, TEAM_NOTE, visibility="internal")
    before = _notes(client, me)
    assert sorted(n["type"] for n in before) == ["comment", "mention"]
    assert {n["comment_preview"] for n in before} == {f"ping @{me.email}", TEAM_NOTE}

    _end_access(client, db, w, ending, me)
    assert _notes(client, me) == []
    assert client.get("/me/notifications?unread_only=true", headers=_auth(me)).json() == []
    # The member who stayed is unaffected.
    _comment(client, w, w.owner, f"hi @{w.viewer.email}", mention_user_ids=[str(w.viewer.id)])
    assert [n["type"] for n in _notes(client, w.viewer)] == ["mention"]


def test_notifications_about_comments_the_listing_no_longer_shows_are_left_out(client, db, w):
    from apps.api.models.asset import AssetVersion
    me = w.viewer
    mention = dict(mention_user_ids=[str(me.id)])
    gone = _comment(client, w, w.owner, "deleted later", **mention)
    parent = _comment(client, w, w.owner, "parent deleted later")
    under = client.post(f"/assets/{w.A.id}/comments/{parent}/replies",
                        json={"version_id": str(w.v[1].id), "body": "under it", **mention},
                        headers=_auth(w.owner))
    assert under.status_code == 201
    on_v1 = client.post(f"/assets/{w.A.id}/comments",
                        json={"version_id": str(w.v[0].id), "body": "on v1", **mention},
                        headers=_auth(w.owner))
    assert on_v1.status_code == 201
    kept = _comment(client, w, w.owner, "still here", **mention)
    assert len(_notes(client, me)) == 4

    assert client.delete(f"/comments/{gone}", headers=_auth(w.owner)).status_code == 204
    assert client.delete(f"/comments/{parent}", headers=_auth(w.owner)).status_code == 204
    db.query(AssetVersion).filter(AssetVersion.id == w.v[0].id).update(
        {"deleted_at": datetime.now(timezone.utc)})
    db.flush(); db.expire_all()
    assert [(n["comment_id"], n["comment_preview"]) for n in _notes(client, me)] == [
        (kept, "still here")]


def test_notifications_page_past_the_ones_left_out(client, db, w):
    """The 50 shown are the newest 50 the user may see, however many newer ones
    about an asset they cannot open come first."""
    from apps.api.models.activity import Notification, NotificationType
    from apps.api.models.asset import Asset, AssetType
    from apps.api.models.project import Project, ProjectType
    other_project = Project(name="Q", project_type=ProjectType.team, created_by=w.owner.id)
    db.add(other_project); db.flush()
    hidden = Asset(project_id=other_project.id, name="hidden", asset_type=AssetType.video,
                   created_by=w.owner.id)
    db.add(hidden); db.flush()
    now = datetime.now(timezone.utc)
    for i in range(60):
        db.add(Notification(user_id=w.viewer.id, type=NotificationType.assignment,
                            asset_id=w.A.id, created_at=now - timedelta(hours=1, minutes=i)))
    for i in range(250):
        db.add(Notification(user_id=w.viewer.id, type=NotificationType.assignment,
                            asset_id=hidden.id, created_at=now - timedelta(minutes=i)))
    db.flush()
    shown = _notes(client, w.viewer)
    assert len(shown) == 50
    assert {n["asset_id"] for n in shown} == {str(w.A.id)}


def _count_queries(db):
    """Run a request and count the statements it sends."""
    from sqlalchemy import event

    class Count:
        n = 0

        def __enter__(self):
            event.listen(db.get_bind(), "before_cursor_execute", self.tick)
            return self

        def tick(self, *a, **k):
            self.n += 1

        def __exit__(self, *a):
            event.remove(db.get_bind(), "before_cursor_execute", self.tick)

    return Count()


def _hidden_asset(db, w, name="hidden"):
    """An asset in a project of its own, which nobody in `w` but its owner opens."""
    from apps.api.models.asset import Asset, AssetType
    from apps.api.models.project import Project, ProjectType
    other = Project(name=f"Q-{name}", project_type=ProjectType.team, created_by=w.owner.id)
    db.add(other); db.flush()
    hidden = Asset(project_id=other.id, name=name, asset_type=AssetType.video, created_by=w.owner.id)
    db.add(hidden); db.flush()
    return hidden


def test_the_bell_costs_the_same_however_much_it_leaves_out(client, db, w):
    """Notifications about assets the user can no longer open are left out by the
    query itself, so the bell reads the same few pages whether there are none of
    them or hundreds, and so are notifications about deleted comments. Filtering
    them one row at a time read the user's whole history on every fetch for anyone
    removed from a busy project."""
    from apps.api.models.activity import Notification, NotificationType
    hidden = _hidden_asset(db, w)
    cid = uuid.UUID(_comment(client, w, w.owner, "visible"))
    now = datetime.now(timezone.utc)
    db.add_all([Notification(user_id=w.viewer.id, type=NotificationType.mention, asset_id=w.A.id,
                             comment_id=cid, created_at=now - timedelta(days=1, minutes=i))
                for i in range(50)])
    db.flush()

    def cost():
        with _count_queries(db) as c:
            shown = _notes(client, w.viewer)
        assert len(shown) == 50
        assert {n["asset_id"] for n in shown} == {str(w.A.id)}
        return c.n

    before = cost()
    gone = _comment(client, w, w.owner, "deleted later")
    assert client.delete(f"/comments/{gone}", headers=_auth(w.owner)).status_code == 204
    db.add_all([Notification(user_id=w.viewer.id, type=NotificationType.assignment,
                             asset_id=hidden.id, created_at=now - timedelta(seconds=i))
                for i in range(300)])
    # A deleted comment is left out by the query too, not one row at a time.
    db.add_all([Notification(user_id=w.viewer.id, type=NotificationType.mention,
                             asset_id=w.A.id, comment_id=uuid.UUID(gone),
                             created_at=now - timedelta(minutes=10, seconds=i))
                for i in range(200)])
    db.flush()
    assert cost() == before


def test_a_notification_whose_comment_is_on_another_asset_is_left_out(client, db, w):
    """A row written before replies were held to their parent's asset can name one
    asset and quote a comment on another. The bell would then quote, under an
    asset's name, a comment that asset's listing never shows."""
    from apps.api.models.activity import Notification, NotificationType
    from apps.api.models.asset import Asset, AssetType, AssetVersion, ProcessingStatus
    from apps.api.models.comment import Comment
    B = Asset(project_id=w.project.id, name="B", asset_type=AssetType.video, created_by=w.owner.id)
    db.add(B); db.flush()
    bv = AssetVersion(asset_id=B.id, version_number=1, processing_status=ProcessingStatus.ready,
                      created_by=w.owner.id)
    db.add(bv); db.flush()
    on_b = Comment(asset_id=B.id, version_id=bv.id, author_id=w.owner.id, body="said on B")
    db.add(on_b); db.flush()
    kept = uuid.UUID(_comment(client, w, w.owner, "said on A"))
    now = datetime.now(timezone.utc)
    db.add_all([
        Notification(user_id=w.viewer.id, type=NotificationType.mention, asset_id=w.A.id,
                     comment_id=on_b.id, created_at=now),
        Notification(user_id=w.viewer.id, type=NotificationType.mention, asset_id=w.A.id,
                     comment_id=kept, created_at=now - timedelta(minutes=1)),
    ])
    db.flush()
    assert [n["comment_preview"] for n in _notes(client, w.viewer)] == ["said on A"]


def test_a_reply_whose_thread_passes_through_another_asset_is_left_out(client, db, w):
    """root on A <- middle on B <- reply on A. The listing of A never reaches the
    reply, because it hangs a reply only under a parent on the same asset, so the
    bell must not quote it either, although the reply and its root are both on A
    and the root is on a live version of A."""
    from apps.api.models.activity import Notification, NotificationType
    from apps.api.models.asset import Asset, AssetType, AssetVersion, ProcessingStatus
    from apps.api.models.comment import Comment
    B = Asset(project_id=w.project.id, name="B", asset_type=AssetType.video, created_by=w.owner.id)
    db.add(B); db.flush()
    bv = AssetVersion(asset_id=B.id, version_number=1, processing_status=ProcessingStatus.ready,
                      created_by=w.owner.id)
    db.add(bv); db.flush()
    root = uuid.UUID(_comment(client, w, w.owner, "root on A"))
    middle = Comment(asset_id=B.id, version_id=bv.id, parent_id=root, author_id=w.owner.id,
                     body="middle on B")
    db.add(middle); db.flush()
    reply = Comment(asset_id=w.A.id, version_id=w.v[1].id, parent_id=middle.id,
                    author_id=w.owner.id, body="reply on A")
    db.add(reply); db.flush()
    now = datetime.now(timezone.utc)
    db.add_all([
        Notification(user_id=w.viewer.id, type=NotificationType.mention, asset_id=w.A.id,
                     comment_id=reply.id, created_at=now),
        Notification(user_id=w.viewer.id, type=NotificationType.mention, asset_id=w.A.id,
                     comment_id=root, created_at=now - timedelta(minutes=1)),
    ])
    db.flush()
    assert "reply on A" not in str(
        client.get(f"/assets/{w.A.id}/comments", headers=_auth(w.owner)).json())
    assert [n["comment_preview"] for n in _notes(client, w.viewer)] == ["root on A"]


def test_paging_past_dropped_rows_with_one_timestamp_shows_each_row_once(client, db, w):
    """A notification about a reply under a deleted comment is dropped after the
    query, so the bell reads on, page by page, until it has the ones it may show:
    here three pages, every row on one timestamp, and each kept row shown once.

    The id in the ORDER BY is what makes offsets safe on a shared timestamp. This
    does not catch its removal: Postgres happens to return ties in a stable order
    here. It pins the reading on."""
    from apps.api.models.activity import Notification, NotificationType
    parent = _comment(client, w, w.owner, "parent deleted later")
    under = uuid.UUID(_reply(client, w, parent, "under it"))
    assert client.delete(f"/comments/{parent}", headers=_auth(w.owner)).status_code == 204
    at = datetime.now(timezone.utc) - timedelta(hours=1)
    dropped = [Notification(user_id=w.viewer.id, type=NotificationType.mention, asset_id=w.A.id,
                            comment_id=under, created_at=at) for _ in range(170)]
    kept = [Notification(user_id=w.viewer.id, type=NotificationType.assignment, asset_id=w.A.id,
                         created_at=at) for _ in range(45)]
    db.add_all(dropped + kept); db.flush()
    shown = [n["id"] for n in _notes(client, w.viewer)]
    assert len(shown) == len(set(shown)) == 45
    assert set(shown) == {str(n.id) for n in kept}


# ── the admin audit on the routes that take a comment id ────────────────────

@pytest.mark.parametrize("route", ["resolve", "react", "reactions", "attach", "patch", "delete"])
def test_an_admin_reaching_a_comment_by_id_is_logged_once(client, db, w, route):
    """An administrator outside the project gets through these routes on the admin
    flag alone, so each request writes one `admin_project_access` row: the gate
    every one of them shares is the audited one. A member's request writes none."""
    from apps.api.models.activity import ActivityLog
    from apps.api.services.permissions import ADMIN_ACCESS_ACTION
    admin = _user(db, "admin", is_superadmin=True)
    cid = _comment(client, w, w.owner, "x")

    def call(user):
        h = _auth(user)
        return {
            "resolve": lambda: client.post(f"/comments/{cid}/resolve", headers=h),
            "react": lambda: client.post(f"/comments/{cid}/react", json={"emoji": "+1"}, headers=h),
            "reactions": lambda: client.get(f"/comments/{cid}/reactions", headers=h),
            "attach": lambda: client.post(
                f"/comments/{cid}/attachments",
                json={"file_name": "a.pdf", "file_size": 1, "content_type": "application/pdf"},
                headers=h),
            "patch": lambda: client.patch(f"/comments/{cid}", json={"body": "y"}, headers=h),
            "delete": lambda: client.delete(f"/comments/{cid}", headers=h),
        }[route]()

    def rows():
        db.expire_all()
        return db.query(ActivityLog).filter(
            ActivityLog.project_id == w.project.id, ActivityLog.action == ADMIN_ACCESS_ACTION,
        ).all()

    if route not in ("patch", "delete"):
        assert call(w.editor).status_code < 300
        assert rows() == [], "a member's own request is no admin reach"
    r = call(admin)
    assert r.status_code < 300, r.text
    [logged] = rows()
    assert logged.user_id == admin.id
    assert logged.payload["membership"] == "none"


# ── /me/assets ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("who,ending", [("former", "member-removed"), ("direct", "share-removed")])
@pytest.mark.parametrize("arm", ["mentioned", "assigned", "due_soon", None])
def test_my_assets_lists_only_what_can_be_opened(client, db, w, who, ending, arm):
    from apps.api.models.asset import Asset
    me = getattr(w, who)
    _comment(client, w, w.owner, f"over to @{me.email}", mention_user_ids=[str(me.id)])
    db.query(Asset).filter(Asset.id == w.A.id).update(
        {"assignee_id": me.id, "due_date": datetime.now(timezone.utc) + timedelta(days=1)})
    db.flush()
    path = "/me/assets" + (f"?filter={arm}" if arm else "")

    def names(user):
        r = client.get(path, headers=_auth(user))
        assert r.status_code == 200, r.text
        return [a["name"] for a in r.json()]

    assert names(me) == ["A"]
    _end_access(client, db, w, ending, me)
    assert client.get(f"/assets/{w.A.id}", headers=_auth(me)).status_code == 403
    assert names(me) == []


def test_the_listing_filter_agrees_with_can_access_asset_on_every_path(db, w):
    """`accessible_asset_clause` is `asset_access_reason` in SQL; the two must
    give the same answer for every way in and every way out."""
    from apps.api.models.asset import Asset, AssetType
    from apps.api.models.project import Project, ProjectMember, ProjectRole, ProjectType
    from apps.api.services.permissions import accessible_asset_clause, can_access_asset

    admin = _user(db, "admin", is_superadmin=True)
    public = Project(name="pub", project_type=ProjectType.team, created_by=w.owner.id, is_public=True)
    trashed = Project(name="gone", project_type=ProjectType.team, created_by=w.owner.id,
                      deleted_at=datetime.now(timezone.utc))
    db.add_all([public, trashed]); db.flush()
    assets = [w.A]
    for project, creator in ((public, w.owner), (trashed, w.owner), (w.project, w.outsider)):
        a = Asset(project_id=project.id, name=f"x-{project.name}", asset_type=AssetType.video,
                  created_by=creator.id)
        db.add(a); db.flush()
        assets.append(a)
    removed = _user(db, "removed")
    db.add(ProjectMember(project_id=w.project.id, user_id=removed.id, role=ProjectRole.viewer,
                         deleted_at=datetime.now(timezone.utc)))
    db.flush()

    people = [w.owner, w.viewer, w.direct, w.outsider, w.linkuser, admin, removed]
    for user in people:
        listed = {
            a.id for a in db.query(Asset).filter(
                Asset.id.in_([x.id for x in assets]), accessible_asset_clause(user),
            )
        }
        expected = {a.id for a in assets if can_access_asset(db, a, user)}
        assert listed == expected, user.name
    # And it is not vacuous: each path lets somebody in and keeps somebody out.
    assert any(can_access_asset(db, a, w.outsider) for a in assets)  # public + own asset
    assert not can_access_asset(db, w.A, w.outsider)
    assert can_access_asset(db, w.A, w.direct) and not can_access_asset(db, w.A, removed)


# ── A comment the listing has stopped showing ─────────────────────────────────
# A thread that begins on a deleted version (#419) and a subtree under a deleted
# comment both leave the asset's listing. Every by-id route has to agree with it.

HIDDEN_NOTE = "team-only, under the hidden comment"


def _by_id(client, w, user, cid, att):
    h = _auth(user)
    return {
        "patch": lambda: client.patch(f"/comments/{cid}", json={"body": "rewritten"}, headers=h),
        "resolve": lambda: client.post(f"/comments/{cid}/resolve", headers=h),
        "react": lambda: client.post(f"/comments/{cid}/react", json={"emoji": "+1"}, headers=h),
        "reactions": lambda: client.get(f"/comments/{cid}/reactions", headers=h),
        "attach": lambda: client.post(f"/comments/{cid}/attachments",
                                      json={"file_name": "x.png", "file_size": 1,
                                            "content_type": "image/png"}, headers=h),
        "delete-attachment": lambda: client.delete(f"/comments/{cid}/attachments/{att}", headers=h),
        "delete": lambda: client.delete(f"/comments/{cid}", headers=h),
    }


def _thread_to_hide(client, w, where, target):
    """A root by the viewer, the viewer's reply to it with a file, and a team-only
    reply under that. On v1 when the version is what gets deleted."""
    version = w.v[0] if where == "version" else w.v[1]
    r = client.post(f"/assets/{w.A.id}/comments",
                    json={"version_id": str(version.id), "body": "root"}, headers=_auth(w.viewer))
    assert r.status_code == 201, r.text
    root = r.json()["id"]
    r = client.post(f"/assets/{w.A.id}/comments/{root}/replies",
                    json={"version_id": str(version.id), "body": "viewer's reply"},
                    headers=_auth(w.viewer))
    assert r.status_code == 201, r.text
    reply = r.json()["id"]
    r = client.post(f"/assets/{w.A.id}/comments/{reply}/replies",
                    json={"version_id": str(version.id), "body": HIDDEN_NOTE, "visibility": "internal"},
                    headers=_auth(w.owner))
    assert r.status_code == 201, r.text
    cid = root if target == "root" else reply
    return root, cid, _attach(client, w, cid, w.viewer, "viewer.png")


def _hide(client, w, where, root):
    if where == "version":
        r = client.delete(f"/assets/{w.A.id}/versions/{w.v[0].id}", headers=_auth(w.editor))
        assert r.status_code == 200, r.text
    else:
        assert client.delete(f"/comments/{root}", headers=_auth(w.owner)).status_code == 204


HIDINGS = [("version", "root"), ("version", "reply"), ("parent", "reply")]


@pytest.mark.parametrize("caller", ["viewer", "owner"])
@pytest.mark.parametrize("route", ["patch", "resolve", "react", "reactions", "attach",
                                   "delete-attachment", "delete"])
@pytest.mark.parametrize("where,target", HIDINGS, ids=[f"{a}-{b}" for a, b in HIDINGS])
@pytest.mark.parametrize("hidden", [False, True], ids=["listed", "hidden"])
def test_a_comment_the_listing_no_longer_shows_is_not_reached_by_id(
        client, db, w, where, target, route, caller, hidden):
    from apps.api.models.comment import Comment, CommentAttachment, CommentReaction
    root, cid, att = _thread_to_hide(client, w, where, target)
    me = getattr(w, caller)
    if not hidden:
        # The control: the same call is one the route accepts while it is listed.
        r = _by_id(client, w, me, cid, att)[route]()
        assert r.status_code < 300, (route, r.status_code, r.text)
        return
    _hide(client, w, where, root)
    listed = client.get(f"/assets/{w.A.id}/comments", headers=_auth(me)).json()
    assert HIDDEN_NOTE not in str(listed)

    r = _by_id(client, w, me, cid, att)[route]()
    unknown = _by_id(client, w, me, uuid.uuid4(), att)[route]()
    assert (r.status_code, r.json()) == (unknown.status_code, unknown.json()) == (404, NOT_FOUND), (
        route, r.status_code, r.text)
    assert HIDDEN_NOTE not in r.text and "s3.test" not in r.text

    db.expire_all()
    row = db.get(Comment, uuid.UUID(cid))
    assert row.body in ("root", "viewer's reply") and row.resolved is False
    assert row.deleted_at is None
    assert db.query(CommentReaction).filter(CommentReaction.comment_id == row.id).count() == 0
    assert db.query(CommentAttachment).filter(CommentAttachment.comment_id == row.id).count() == 1
    assert w.deleted_objects == []


@pytest.mark.parametrize("route", ["patch", "resolve", "react", "reactions", "attach",
                                   "delete-attachment", "delete"])
@pytest.mark.parametrize("thread_on", ["deleted", "live"])
def test_a_reply_on_another_version_than_its_thread_goes_with_the_thread(
        client, db, w, route, thread_on):
    """A reply written before replies took their parent's version (#615) can sit
    on another version than the comment its thread begins with. The listing goes
    by the thread's root, so a route handed the reply's id does too: hidden with
    a thread on a deleted version, reached under a root on a live one, whatever
    the reply's own version says."""
    from apps.api.models.comment import Comment, CommentAttachment
    live, gone = w.v[0], w.v[1]
    root_version, own_version = (gone, live) if thread_on == "deleted" else (live, gone)
    root = Comment(asset_id=w.A.id, version_id=root_version.id, author_id=w.viewer.id, body="root")
    db.add(root); db.flush()
    reply = Comment(asset_id=w.A.id, version_id=own_version.id, parent_id=root.id,
                    author_id=w.viewer.id, body="an older reply")
    db.add(reply); db.flush()
    att = _attach(client, w, reply.id, w.viewer, "viewer.png")
    r = client.delete(f"/assets/{w.A.id}/versions/{gone.id}", headers=_auth(w.editor))
    assert r.status_code == 200, r.text
    listed = client.get(f"/assets/{w.A.id}/comments", headers=_auth(w.viewer)).json()
    assert ("an older reply" in str(listed)) == (thread_on == "live")

    r = _by_id(client, w, w.viewer, reply.id, att)[route]()
    if thread_on == "live":
        assert r.status_code < 300, (route, r.status_code, r.text)
        return
    unknown = _by_id(client, w, w.viewer, uuid.uuid4(), att)[route]()
    assert (r.status_code, r.json()) == (unknown.status_code, unknown.json()) == (404, NOT_FOUND), (
        route, r.status_code, r.text)
    db.expire_all()
    row = db.get(Comment, reply.id)
    assert (row.body, row.resolved, row.deleted_at) == ("an older reply", False, None)
    assert db.query(CommentAttachment).filter(CommentAttachment.comment_id == reply.id).count() == 1
    assert w.deleted_objects == []


def test_a_comment_under_a_deleted_one_takes_no_replies(client, db, w):
    """Each reply route answers a comment under a deleted one as it answers an
    unknown parent, and writes nothing."""
    from apps.api.models.comment import Comment
    root, reply, _ = _thread_to_hide(client, w, "parent", "reply")
    _hide(client, w, "parent", root)
    before = db.query(Comment).count()

    def calls(parent):
        return [
            client.post(f"/assets/{w.A.id}/comments/{parent}/replies",
                        json={"version_id": str(w.v[1].id), "body": "re"}, headers=_auth(w.viewer)),
            client.post(f"/assets/{w.A.id}/comments",
                        json={"version_id": str(w.v[1].id), "body": "re", "parent_id": str(parent)},
                        headers=_auth(w.viewer)),
            client.post(f"/share/{w.token}/comment",
                        json={"body": "re", "parent_id": str(parent),
                              "guest_email": "g@client.test", "guest_name": "G"}),
        ]

    for r, unknown in zip(calls(reply), calls(uuid.uuid4())):
        assert unknown.status_code in (400, 404), unknown.text
        assert (r.status_code, r.json()) == (unknown.status_code, unknown.json()), r.text
    db.expire_all()
    assert db.query(Comment).count() == before


def test_the_export_leaves_out_what_sits_under_a_deleted_comment(client, db, w):
    """The listing hides a deleted comment's whole subtree, team-only replies and
    public ones alike, and the CSV export leaves out the same rows."""
    root, reply, _ = _thread_to_hide(client, w, "parent", "reply")
    kept = _comment(client, w, w.owner, "still listed")

    def csv():
        r = client.get(f"/assets/{w.A.id}/comments/export?format=csv&version_id={w.v[1].id}",
                       headers=_auth(w.viewer))
        assert r.status_code == 200, r.text
        return r.text

    before = csv()
    assert "viewer's reply" in before and HIDDEN_NOTE in before
    _hide(client, w, "parent", root)
    after = csv()
    assert "viewer's reply" not in after and HIDDEN_NOTE not in after
    assert "still listed" in after and kept


@pytest.mark.parametrize("who", ["outsider", "former", "viewer", "owner"])
@pytest.mark.parametrize("route", ["patch", "resolve", "react", "reactions", "attach",
                                   "delete-attachment", "delete"])
def test_a_comment_in_a_deleted_project_answers_as_an_unknown_id(client, db, w, who, route):
    """Whoever asks, a real comment id in a trashed project gets what an id that
    never existed gets: the answer does not say the comment is there."""
    from apps.api.models.comment import Comment, CommentReaction
    own = _comment(client, w, w.former, "the former member's")
    att = _attach(client, w, own, w.former)
    if who == "outsider":
        assert client.delete(f"/projects/{w.project.id}/members/{w.former.id}",
                             headers=_auth(w.owner)).status_code == 204
    assert client.delete(f"/projects/{w.project.id}", headers=_auth(w.owner)).status_code == 204
    db.expire_all()
    me = getattr(w, who)
    r = _by_id(client, w, me, own, att)[route]()
    unknown = _by_id(client, w, me, uuid.uuid4(), att)[route]()
    assert (r.status_code, r.json()) == (unknown.status_code, unknown.json()) == (404, NOT_FOUND), (
        route, r.status_code, r.text)
    db.expire_all()
    row = db.get(Comment, uuid.UUID(own))
    assert row.body == "the former member's" and row.resolved is False and row.deleted_at is None
    assert db.query(CommentReaction).filter(CommentReaction.comment_id == row.id).count() == 0
    assert w.deleted_objects == []
