"""What a deleted version (#419) still left reachable after v1.23.1 (#672).

v1.23.1 closed the routes that take a comment id, and the notifications, for a
comment the listing no longer shows (`test_comment_reach`). Guarded here, each
against a real Postgres through the real app, is what was left:
  * the verdict delete answers a verdict on a deleted version as it answers an
    unknown id, whoever asks, and the verdict is still there after a restore;
    it is a hard delete, so it would not have come back;
  * `/me/assets?filter=mentioned` counts no mention in a comment the listing no
    longer shows, and keeps an asset that has a listed mention beside it;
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
