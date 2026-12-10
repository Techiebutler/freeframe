"""The comment export picks a version's comments by thread, as the listing does.

The comment listings select a thread by its root's version and hang every reply
under it by `parent_id`, whatever version the reply itself carries. Rows written
before replies took their parent's version (v1.23.0, #615) can sit on another
version than their thread's root. Guarded here, each against a real Postgres
through the real app, for the CSV and an FCPXML marker export:
  * a reply on v1 under a thread on a deleted v2 is in neither export, and
    comes back with v2's thread after a restore;
  * a reply on v2 under a thread on v1 is in v1's export and not in v2's;
  * a reply under a deleted comment, a reply filed under another asset, and
    comments in a cycle in bad data stay out;
  * the export holds the same comments as the listing of the same version.
"""
import csv
import io

import pytest

from apps.api.tests.test_share_links_trashed_content import _auth, client, db  # noqa: F401  (fixtures)
from apps.api.tests.test_delete_a_version import _delete, _restore, _top_comment, w  # noqa: F401  (fixture)


def _comment(db, w, version, body, parent=None, asset=None, tc=None):
    """A comment row as an older database may hold it: on `version`, whatever
    version its parent is on."""
    from apps.api.models.comment import Comment

    row = Comment(asset_id=(asset or w.A).id, version_id=version.id,
                  parent_id=parent.id if parent else None, author_id=w.owner.id,
                  body=body, timecode_start=tc)
    db.add(row); db.flush()
    return row


def _csv(client, w, version, asset=None):
    """The CSV export of `version`, as {comment_id: row}."""
    asset = asset or w.A
    r = client.get(f"/assets/{asset.id}/comments/export?format=csv&version_id={version.id}",
                   headers=_auth(w.viewer))
    assert r.status_code == 200, r.text
    return {row["comment_id"]: row for row in csv.DictReader(io.StringIO(r.text.lstrip("﻿")))}


def _fcpxml(client, w, version):
    r = client.get(f"/assets/{w.A.id}/comments/export?format=fcpxml&version_id={version.id}",
                   headers=_auth(w.viewer))
    assert r.status_code == 200, r.text
    return r.text


def _listed(client, w, version):
    """Every comment id the listing of `version` shows, replies included."""
    r = client.get(f"/assets/{w.A.id}/comments?version_id={version.id}", headers=_auth(w.viewer))
    assert r.status_code == 200, r.text
    ids = set()

    def walk(rows):
        for row in rows:
            ids.add(row["id"])
            walk(row["replies"])

    walk(r.json())
    return ids


def test_a_reply_on_v1_under_a_thread_on_a_deleted_v2_is_not_exported(client, db, w):
    reply = _comment(db, w, w.v1, "old answer on v1 under v2", parent=_top_comment(db, w.v2))
    assert _delete(client, w, w.v2).status_code == 200

    exported = _csv(client, w, w.v1)
    assert str(reply.id) not in exported
    assert str(_top_comment(db, w.v1).id) in exported
    assert "old answer on v1 under v2" not in _fcpxml(client, w, w.v1)


def test_the_thread_comes_back_to_v2_s_export_with_the_restore(client, db, w):
    root = _top_comment(db, w.v2)
    reply = _comment(db, w, w.v1, "old answer on v1 under v2", parent=root)
    assert _delete(client, w, w.v2).status_code == 200
    assert _restore(client, w, w.v2).status_code == 200

    exported = _csv(client, w, w.v2)
    assert {str(root.id), str(reply.id)} <= set(exported)
    assert exported[str(reply.id)]["version_number"] == "2", "the exported version, not the row's"
    assert "old answer on v1 under v2" in _fcpxml(client, w, w.v2)
    assert str(reply.id) not in _csv(client, w, w.v1)


def test_a_reply_on_v2_under_a_thread_on_v1_is_in_v1_s_export_and_not_v2_s(client, db, w):
    reply = _comment(db, w, w.v2, "old answer on v2 under v1", parent=_top_comment(db, w.v1))
    deeper = _comment(db, w, w.v1, "and an answer to that", parent=reply)

    on_v1 = _csv(client, w, w.v1)
    assert {str(reply.id), str(deeper.id)} <= set(on_v1)
    assert on_v1[str(reply.id)]["version_number"] == "1", "the exported version, not the row's"
    marker = _fcpxml(client, w, w.v1)
    assert "old answer on v2 under v1" in marker and "and an answer to that" in marker

    on_v2 = _csv(client, w, w.v2)
    assert str(reply.id) not in on_v2 and str(deeper.id) not in on_v2
    assert "old answer on v2 under v1" not in _fcpxml(client, w, w.v2)


def test_a_reply_under_a_deleted_comment_is_not_exported(client, db, w):
    from datetime import datetime, timezone

    gone = _comment(db, w, w.v1, "deleted answer", parent=_top_comment(db, w.v1))
    below = _comment(db, w, w.v2, "below the deleted answer", parent=gone)
    gone.deleted_at = datetime.now(timezone.utc)
    db.flush()

    for version in (w.v1, w.v2):
        exported = _csv(client, w, version)
        assert str(gone.id) not in exported and str(below.id) not in exported
    assert "below the deleted answer" not in _fcpxml(client, w, w.v1)


def test_a_thread_under_a_deleted_root_is_not_exported(client, db, w):
    from datetime import datetime, timezone

    root = _comment(db, w, w.v1, "deleted root", tc=2.0)
    reply = _comment(db, w, w.v1, "answer to the deleted root", parent=root)
    root.deleted_at = datetime.now(timezone.utc)
    db.flush()

    exported = _csv(client, w, w.v1)
    assert str(root.id) not in exported and str(reply.id) not in exported


def test_a_reply_filed_under_another_asset_is_not_exported(client, db, w):
    """Bad data: a reply on asset B below a comment on A, and a comment on B
    carrying A's version. Neither asset's export lists them."""
    on_b_below_a = _comment(db, w, w.b1, "B's row under A's thread",
                            parent=_top_comment(db, w.v1), asset=w.B)
    on_b_with_a_version = _comment(db, w, w.v1, "B's row on A's version", asset=w.B)
    on_a_below_b = _comment(db, w, w.v1, "A's row under B's thread",
                            parent=_top_comment(db, w.b1))

    on_a = _csv(client, w, w.v1)
    on_b = _csv(client, w, w.b1, asset=w.B)
    for row in (on_b_below_a, on_b_with_a_version, on_a_below_b):
        assert str(row.id) not in on_a and str(row.id) not in on_b
    assert str(_top_comment(db, w.b1).id) in on_b


def test_comments_in_a_cycle_have_no_root_and_are_not_exported(client, db, w):
    """Bad data: two comments that are each other's parent. The request
    answers, and neither is exported, as neither is listed."""
    first = _comment(db, w, w.v1, "cycle one")
    second = _comment(db, w, w.v1, "cycle two", parent=first)
    first.parent_id = second.id
    db.flush()

    exported = _csv(client, w, w.v1)
    assert str(first.id) not in exported and str(second.id) not in exported
    assert str(_top_comment(db, w.v1).id) in exported


@pytest.mark.parametrize("deleted", [False, True], ids=["both-live", "v2-deleted"])
def test_the_export_holds_what_the_listing_shows(client, db, w, deleted):
    """The comparison holds within the listing's depth cap
    (COMMENT_TREE_MAX_DEPTH); below it the export goes deeper by design."""
    from datetime import datetime, timezone

    v1_root, v2_root = _top_comment(db, w.v1), _top_comment(db, w.v2)
    a = _comment(db, w, w.v2, "on v2 under v1", parent=v1_root)
    _comment(db, w, w.v1, "on v1 under that", parent=a)
    b = _comment(db, w, w.v1, "on v1 under v2", parent=v2_root)
    _comment(db, w, w.v2, "on v2 under that", parent=b)
    gone = _comment(db, w, w.v1, "deleted", parent=v1_root)
    _comment(db, w, w.v1, "under the deleted one", parent=gone)
    gone.deleted_at = datetime.now(timezone.utc)
    _comment(db, w, w.b1, "another asset's row", parent=v1_root, asset=w.B)
    orphan_parent = _comment(db, w, w.v1, "a parent of another asset", asset=w.B)
    _comment(db, w, w.v1, "under another asset's row", parent=orphan_parent)
    # Both listed, and both kept in the export: a resolved thread and a team-only reply.
    done = _comment(db, w, w.v1, "a resolved thread", tc=4.0)
    done.resolved = True
    _comment(db, w, w.v2, "an answer to the resolved thread", parent=done)
    _comment(db, w, w.v1, "a team-only answer", parent=v1_root).visibility = "internal"
    db.flush()
    if deleted:
        assert _delete(client, w, w.v2).status_code == 200

    versions = (w.v1,) if deleted else (w.v1, w.v2)
    for version in versions:
        listed = _listed(client, w, version)
        assert listed, "the listing has something to compare with"
        assert set(_csv(client, w, version)) == listed
