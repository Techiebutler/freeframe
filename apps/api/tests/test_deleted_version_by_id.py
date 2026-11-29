"""What a deleted version (#419) still left reachable after v1.23.1 (#672).

v1.23.1 closed the routes that take a comment id, and the notifications, for a
comment the listing no longer shows (`test_comment_reach`). Guarded here, each
against a real Postgres through the real app, is what was left:
  * the verdict delete answers a verdict on a deleted version as it answers an
    unknown id, whoever asks, and the verdict is still there after a restore;
    it is a hard delete, so it would not have come back;
  * `/me/assets?filter=mentioned` counts no mention in a comment the listing no
    longer shows, and still counts one in a reply the listing shows, whatever
    the reply's own version, and beside a hidden one;
  * the unused comment deep-link route is gone.
"""
import uuid

import pytest

from apps.api.tests.test_share_links_trashed_content import _auth, client, db  # noqa: F401  (fixtures)
from apps.api.tests.test_delete_a_version import _delete, _restore, _top_comment, w  # noqa: F401  (fixture)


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


@pytest.mark.parametrize("who", ["viewer", "outsider", "reviewer"])
def test_a_verdict_on_a_deleted_version_answers_anyone_as_an_unknown_id(client, db, w, who):
    on_v2 = _approval_on(db, w, w.v2)
    assert _delete(client, w, w.v2).status_code == 200
    before = _approvals(db, w)
    headers = _auth(getattr(w, who))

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


# ── deep link ────────────────────────────────────────────────────────────────

def test_the_comment_deep_link_route_is_gone():
    """It built `/assets/{id}?comment=`, a page the web app does not serve and a
    parameter the review page does not read, and nothing called it."""
    from apps.api.main import app
    assert "/assets/{asset_id}/comments/{comment_id}/link" not in app.openapi()["paths"]
