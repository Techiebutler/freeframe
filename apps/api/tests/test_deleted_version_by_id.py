"""What a deleted version (#419) still left reachable after v1.23.1 (#672).

v1.23.1 closed the routes that take a comment id, and the notifications, for a
comment the listing no longer shows (`test_comment_reach`). Guarded here, each
against a real Postgres through the real app, is what was left:
  * the verdict delete answers a verdict on a deleted version as it answers an
    unknown id, whoever asks, and the verdict is still there after a restore;
    it is a hard delete, so it would not have come back;
  * `/me/assets?filter=mentioned` counts no mention in a comment the listing no
    longer shows, and still counts one in a reply the listing shows, whatever
    the reply's own version, and beside a hidden one; it decides that in one
    query, whatever the number of mentions;
  * the unused comment deep-link route is gone.
"""
import uuid

import pytest

from apps.api.tests.test_share_links_trashed_content import _auth, client, db  # noqa: F401  (fixtures)
from apps.api.tests.test_delete_a_version import _delete, _restore, _top_comment, w  # noqa: F401  (fixture)
from apps.api.tests.test_comment_reach import _count_queries, _user
from apps.api.tests.test_share_links_trashed_content import _trash_project


def _answer(r):
    return r.status_code, (r.json() if r.content else None)


# ── verdicts ─────────────────────────────────────────────────────────────────

def _approval_on(db, w, version):
    from apps.api.models.approval import Approval
    return db.query(Approval).filter(Approval.version_id == version.id).one()


def _approvals(db, w):
    from apps.api.models.approval import Approval
    db.expire_all()
    return sorted((a.id, a.version_id, a.status, a.user_id) for a in db.query(Approval).filter(
        Approval.asset_id == w.A.id))


def test_a_verdict_on_a_deleted_version_answers_as_an_unknown_id_and_comes_back(client, db, w):
    on_v2 = _approval_on(db, w, w.v2)
    assert _delete(client, w, w.v2).status_code == 200
    before = _approvals(db, w)

    on_hidden = client.delete(f"/assets/{w.A.id}/verdicts/{on_v2.id}", headers=_auth(w.editor))
    on_unknown = client.delete(f"/assets/{w.A.id}/verdicts/{uuid.uuid4()}", headers=_auth(w.editor))

    assert _answer(on_hidden) == _answer(on_unknown) == (404, {"detail": "Verdict not found"})
    assert _approvals(db, w) == before

    assert _restore(client, w, w.v2).status_code == 200
    assert _approvals(db, w) == before, "a restore brings it back"
    listed = client.get(f"/assets/{w.A.id}/verdicts?version_id={w.v2.id}", headers=_auth(w.viewer)).json()
    assert [v["id"] for v in listed] == [str(on_v2.id)]
    # Listed again, the same delete goes through.
    assert client.delete(f"/assets/{w.A.id}/verdicts/{on_v2.id}", headers=_auth(w.editor)).status_code == 204
    assert on_v2.id not in [a[0] for a in _approvals(db, w)]


@pytest.mark.parametrize("who", ["viewer", "outsider", "reviewer", "admin"])
def test_a_verdict_on_a_deleted_version_answers_anyone_as_an_unknown_id(client, db, w, who):
    """The instance admin passes the editor check as an owner and so reaches the
    lookup itself. The viewer, the reviewer and the outsider are refused by that
    check, ahead of the lookup: for them this pins the order, so a refusal cannot
    tell whether the id exists."""
    on_v2 = _approval_on(db, w, w.v2)
    assert _delete(client, w, w.v2).status_code == 200
    before = _approvals(db, w)
    user = _user(db, "admin", is_superadmin=True) if who == "admin" else getattr(w, who)
    headers = _auth(user)

    on_hidden = client.delete(f"/assets/{w.A.id}/verdicts/{on_v2.id}", headers=headers)
    on_unknown = client.delete(f"/assets/{w.A.id}/verdicts/{uuid.uuid4()}", headers=headers)

    assert _answer(on_hidden) == _answer(on_unknown)
    assert _approvals(db, w) == before


def test_a_verdict_on_a_live_version_is_still_removed(client, db, w):
    on_v1 = _approval_on(db, w, w.v1)
    assert _delete(client, w, w.v2).status_code == 200

    assert client.delete(f"/assets/{w.A.id}/verdicts/{on_v1.id}", headers=_auth(w.editor)).status_code == 204
    assert on_v1.id not in [a[0] for a in _approvals(db, w)]


# ── mentions ─────────────────────────────────────────────────────────────────

def _mentioned(client, w):
    rows = client.get("/me/assets?filter=mentioned", headers=_auth(w.viewer)).json()
    return sorted(r["id"] for r in rows)


def _on_v2(db, w):
    """The owner's comment on v2."""
    return _top_comment(db, w.v2)


def _reply_on_v1_under_v2(db, w):
    """A reply on v1 whose thread begins on v2: a row `create_comment` wrote
    before replies took their parent's version, and one an older database may
    still hold. The listings select a thread by its root, so it goes with v2."""
    from apps.api.models.comment import Comment

    reply = Comment(asset_id=w.A.id, version_id=w.v1.id, parent_id=_top_comment(db, w.v2).id,
                    author_id=w.owner.id, body="an answer on v1 under v2's thread")
    db.add(reply); db.flush()
    return reply


def _mention_on_b(db, w):
    """A mention on asset B, written after everything else, as the control."""
    from apps.api.models.activity import Mention
    from apps.api.models.comment import Comment

    on_b = Comment(asset_id=w.B.id, version_id=w.b1.id, author_id=w.owner.id, body="@viewer on B")
    db.add(on_b); db.flush()
    db.add(Mention(comment_id=on_b.id, mentioned_user_id=w.viewer.id)); db.flush()


@pytest.mark.parametrize("hidden", [_on_v2, _reply_on_v1_under_v2], ids=["on-v2", "reply-in-v2-thread"])
def test_my_mentions_leave_out_a_comment_on_a_deleted_version(client, db, w, hidden):
    from apps.api.models.activity import Mention

    db.add(Mention(comment_id=hidden(db, w).id, mentioned_user_id=w.viewer.id)); db.flush()
    _mention_on_b(db, w)
    both = sorted([str(w.A.id), str(w.B.id)])
    assert _mentioned(client, w) == both

    assert _delete(client, w, w.v2).status_code == 200
    assert _mentioned(client, w) == [str(w.B.id)]

    assert _restore(client, w, w.v2).status_code == 200
    assert _mentioned(client, w) == both


def test_my_mentions_leave_out_a_reply_under_a_deleted_comment(client, db, w):
    """The listing takes a deleted comment's whole thread out with it."""
    from apps.api.models.activity import Mention
    from apps.api.models.comment import Comment

    parent = _top_comment(db, w.v1)
    reply = Comment(asset_id=w.A.id, version_id=w.v1.id, parent_id=parent.id,
                    author_id=w.owner.id, body="@viewer, a reply")
    db.add(reply); db.flush()
    db.add(Mention(comment_id=reply.id, mentioned_user_id=w.viewer.id)); db.flush()
    _mention_on_b(db, w)
    assert _mentioned(client, w) == sorted([str(w.A.id), str(w.B.id)])

    assert client.delete(f"/comments/{parent.id}", headers=_auth(w.owner)).status_code == 204

    assert _mentioned(client, w) == [str(w.B.id)]


def test_my_mentions_keep_a_listed_reply_on_a_deleted_version(client, db, w):
    """The other way round: a reply on v2 under a comment on v1 is listed once v2
    goes, its thread begins on a live version, so its mention still counts."""
    from apps.api.models.activity import Mention
    from apps.api.models.comment import Comment

    reply = Comment(asset_id=w.A.id, version_id=w.v2.id, parent_id=_top_comment(db, w.v1).id,
                    author_id=w.owner.id, body="@viewer on v2 under v1's thread")
    db.add(reply); db.flush()
    db.add(Mention(comment_id=reply.id, mentioned_user_id=w.viewer.id)); db.flush()

    assert _delete(client, w, w.v2).status_code == 200

    assert _mentioned(client, w) == [str(w.A.id)]


@pytest.mark.parametrize("hidden_first", [True, False], ids=["hidden-first", "live-first"])
def test_a_listed_mention_keeps_its_asset_beside_a_hidden_one(client, db, w, hidden_first):
    """Two mentions on A, one hidden with v2 and one on v1, then one on B: A stays
    whichever the query returns first, and B, written last, is not lost behind
    A's second. The query has no order, so A's two are written in either order,
    comment and mention alike."""
    from apps.api.models.activity import Mention
    from apps.api.models.comment import Comment

    for version in ((w.v2, w.v1) if hidden_first else (w.v1, w.v2)):
        c = Comment(asset_id=w.A.id, version_id=version.id, author_id=w.owner.id,
                    body=f"@viewer on v{version.version_number}")
        db.add(c); db.flush()
        db.add(Mention(comment_id=c.id, mentioned_user_id=w.viewer.id)); db.flush()
    _mention_on_b(db, w)

    assert _delete(client, w, w.v2).status_code == 200

    assert _mentioned(client, w) == sorted([str(w.A.id), str(w.B.id)])


def test_my_mentions_leave_out_someone_elses(client, db, w):
    from apps.api.models.activity import Mention

    db.add(Mention(comment_id=_top_comment(db, w.v1).id, mentioned_user_id=w.editor.id)); db.flush()
    _mention_on_b(db, w)

    assert _mentioned(client, w) == [str(w.B.id)]


def test_my_mentions_keep_one_two_replies_down(client, db, w):
    """root on v1 <- a reply with no mention <- a reply with one: the walk goes up
    through every comment above the mention, not only through mentioned ones."""
    from apps.api.models.activity import Mention
    from apps.api.models.comment import Comment

    middle = Comment(asset_id=w.A.id, version_id=w.v1.id, parent_id=_top_comment(db, w.v1).id,
                     author_id=w.owner.id, body="a reply")
    db.add(middle); db.flush()
    reply = Comment(asset_id=w.A.id, version_id=w.v1.id, parent_id=middle.id,
                    author_id=w.owner.id, body="@viewer, below it")
    db.add(reply); db.flush()
    db.add(Mention(comment_id=reply.id, mentioned_user_id=w.viewer.id)); db.flush()

    assert _mentioned(client, w) == [str(w.A.id)]


def test_my_mentions_leave_out_a_deleted_comment(client, db, w):
    from apps.api.models.activity import Mention

    db.add(Mention(comment_id=_top_comment(db, w.v1).id, mentioned_user_id=w.viewer.id)); db.flush()
    _mention_on_b(db, w)
    assert _mentioned(client, w) == sorted([str(w.A.id), str(w.B.id)])

    assert client.delete(f"/comments/{_top_comment(db, w.v1).id}", headers=_auth(w.owner)).status_code == 204

    assert _mentioned(client, w) == [str(w.B.id)]


def _through_b(db, w):
    """root on A <- middle on B <- reply on A: the listing of A hangs a reply only
    under a parent on A, so it never reaches the reply."""
    from apps.api.models.comment import Comment

    middle = Comment(asset_id=w.B.id, version_id=w.b1.id, parent_id=_top_comment(db, w.v1).id,
                     author_id=w.owner.id, body="middle on B")
    db.add(middle); db.flush()
    reply = Comment(asset_id=w.A.id, version_id=w.v1.id, parent_id=middle.id,
                    author_id=w.owner.id, body="@viewer, under B")
    db.add(reply); db.flush()
    return reply


def _rooted_on_b(db, w):
    """A reply on A under a root on A filed with B's version, a row written before
    `version_id` was checked against the asset. No version of A begins its thread."""
    from apps.api.models.comment import Comment

    root = Comment(asset_id=w.A.id, version_id=w.b1.id, author_id=w.owner.id, body="on B's version")
    db.add(root); db.flush()
    reply = Comment(asset_id=w.A.id, version_id=w.v1.id, parent_id=root.id,
                    author_id=w.owner.id, body="@viewer, under it")
    db.add(reply); db.flush()
    return reply


@pytest.mark.parametrize("hidden", [_through_b, _rooted_on_b], ids=["through-b", "rooted-on-b"])
def test_my_mentions_leave_out_a_thread_that_leaves_the_asset(client, db, w, hidden):
    from apps.api.models.activity import Mention

    db.add(Mention(comment_id=hidden(db, w).id, mentioned_user_id=w.viewer.id)); db.flush()

    assert _mentioned(client, w) == []


def test_my_mentions_end_on_a_parent_cycle(client, db, w):
    """No route can write one, but the walk up the thread must still end if one
    is ever there; a statement timeout turns a walk that never ends into a
    failure instead of a hang."""
    from sqlalchemy import text

    from apps.api.models.activity import Mention
    from apps.api.models.comment import Comment

    db.execute(text("SET LOCAL statement_timeout = '3s'"))
    first = Comment(asset_id=w.A.id, version_id=w.v1.id, author_id=w.owner.id, body="@viewer, one")
    db.add(first); db.flush()
    second = Comment(asset_id=w.A.id, version_id=w.v1.id, parent_id=first.id,
                     author_id=w.owner.id, body="two")
    db.add(second); db.flush()
    first.parent_id = second.id
    db.add(Mention(comment_id=first.id, mentioned_user_id=w.viewer.id)); db.flush()
    _mention_on_b(db, w)

    assert _mentioned(client, w) == [str(w.B.id)]


def test_my_mentions_leave_out_a_trashed_project(client, db, w):
    from apps.api.models.activity import Mention

    db.add(Mention(comment_id=_top_comment(db, w.v1).id, mentioned_user_id=w.viewer.id)); db.flush()
    assert _mentioned(client, w) == [str(w.A.id)]

    _trash_project(client, db, w)

    assert _mentioned(client, w) == []


def _mentioned_assets(db, w, project, count):
    """`count` assets in `project`, each with three mentions of the viewer: a
    comment, a reply to it, and a comment on a deleted version."""
    from datetime import datetime, timezone

    from apps.api.models.activity import Mention
    from apps.api.models.asset import Asset, AssetType, AssetVersion, ProcessingStatus
    from apps.api.models.comment import Comment

    for i in range(count):
        a = Asset(project_id=project.id, name=f"M{i}", asset_type=AssetType.video,
                  created_by=w.owner.id, last_version_number=2)
        db.add(a); db.flush()
        live, gone = (AssetVersion(asset_id=a.id, version_number=n, created_by=w.owner.id,
                                   processing_status=ProcessingStatus.ready) for n in (1, 2))
        gone.deleted_at = datetime.now(timezone.utc)
        db.add_all([live, gone]); db.flush()
        root = Comment(asset_id=a.id, version_id=live.id, author_id=w.owner.id, body="@viewer")
        hidden = Comment(asset_id=a.id, version_id=gone.id, author_id=w.owner.id, body="@viewer")
        db.add_all([root, hidden]); db.flush()
        reply = Comment(asset_id=a.id, version_id=live.id, parent_id=root.id,
                        author_id=w.owner.id, body="@viewer")
        db.add(reply); db.flush()
        db.add_all([Mention(comment_id=c.id, mentioned_user_id=w.viewer.id) for c in (root, reply, hidden)])
    db.flush()


def test_my_mentions_cost_the_same_however_many_assets_they_name(client, db, w):
    """Which mentions count is decided in one query over all of them, so Mentioned
    sends the same statements for one mentioned asset as for forty, and for
    mentions in projects the user cannot open. Walking each mention's thread
    from Python cost a few statements per mentioned asset on every load."""
    from apps.api.models.project import Project, ProjectType

    def cost():
        with _count_queries(db) as c:
            r = client.get("/me/assets?filter=mentioned&limit=100", headers=_auth(w.viewer))
        assert r.status_code == 200, r.text
        return c.n, len(r.json())

    _mentioned_assets(db, w, w.project, 1)
    before, listed = cost()
    assert listed == 1

    _mentioned_assets(db, w, w.project, 40)
    elsewhere = Project(name="Q", project_type=ProjectType.team, created_by=w.owner.id)
    db.add(elsewhere); db.flush()
    _mentioned_assets(db, w, elsewhere, 40)

    assert cost() == (before, 41)


# ── deep link ────────────────────────────────────────────────────────────────

def test_the_comment_deep_link_route_is_gone():
    """It built `/assets/{id}?comment=`, a page the web app does not serve and a
    parameter the review page does not read, and nothing called it."""
    from apps.api.main import app
    assert "/assets/{asset_id}/comments/{comment_id}/link" not in app.openapi()["paths"]
