"""One guest cannot take the other comments down with theirs.

Four things a guest on a comment link could store did so, until that comment was
deleted:
  * a timecode of `"inf"`, `"nan"` or `1e999`. Infinity is neither JSON nor a
    frame number, so the share listing and every export answered 500. A finite
    `1e308` got past the listing and still broke the exports;
  * a drawing nested past what the serializer follows. The post answered 500 with
    the row already committed, and the team's listing failed as well;
  * a chain of about 1000 replies, which ran the marker exports into Python's
    recursion limit, and the nightly purge once the chain was in the trash;
  * a control character, which XML has no way to write: the FCPXML and Premiere
    files downloaded, and no program could read them.
Guarded here, against a real Postgres through the real app: each comment route
refuses the first two with a 422 and stores nothing, and a row stored before that
reads as a comment without a timecode or drawing, in the listings and exports.
The exports take the other two as they are.
"""
import csv
import io
import json
import uuid
from xml.etree import ElementTree as ET

import pytest
from fastapi.testclient import TestClient

BAD = ['"inf"', '"-inf"', '"nan"', "1e999", "-1e999", "NaN", "Infinity", "1e308", "-0.5"]
STORED = [float("inf"), float("-inf"), float("nan"), 1e308, -5.0]
EXPORTS = ["csv", "edl", "fcpxml", "premiere_xml"]


class World:
    """One video with a ready version, a link that allows comments, its owner."""

    def __init__(self, db, seed, as_user):
        from apps.api.models.asset import MediaFile
        from apps.api.models.share import ShareLink, SharePermission

        self.db = db
        self.owner = seed.user(name="Olive Owner")
        self.asset = seed.media(seed.project(self.owner), self.owner)
        [self.version] = seed.versions_of(self.asset)
        db.query(MediaFile).filter(MediaFile.version_id == self.version.id).one().fps = 25.0
        self.link = ShareLink(token=f"tok-{uuid.uuid4()}", created_by=self.owner.id,
                              asset_id=self.asset.id, permission=SharePermission.comment)
        db.add(self.link)
        db.flush()
        self.member = as_user(self.owner)
        # Same app, no Authorization header: what a guest without an account sends.
        self.guest = TestClient(self.member.app, raise_server_exceptions=False)

    def row(self, body, start, end=None):
        from apps.api.models.comment import Comment

        c = Comment(asset_id=self.asset.id, version_id=self.version.id, author_id=self.owner.id,
                    body=body, timecode_start=start, timecode_end=end)
        self.db.add(c)
        self.db.flush()
        self.db.expire(c)
        return c

    def bodies(self):
        from apps.api.models.comment import Comment

        return [b for (b,) in self.db.query(Comment.body).filter(Comment.asset_id == self.asset.id)]

    def export(self, fmt):
        return self.member.get(
            f"/assets/{self.asset.id}/comments/export"
            f"?format={fmt}&version_id={self.version.id}&start_tc=01:00:00:00")


@pytest.fixture
def world(live_db, seed, as_user, monkeypatch):
    import apps.api.routers.comments as comments_module

    monkeypatch.setattr(comments_module.event_service, "publish_sync", lambda *a, **k: True)
    return World(live_db, seed, as_user)


def _send(client, url, field, raw, **fields):
    """POST with `raw` spliced in as written: json.dumps cannot spell 1e999."""
    payload = json.dumps({"body": "bad", **fields, field: "@@"}).replace('"@@"', raw)
    return client.post(url, content=payload, headers={"Content-Type": "application/json"})


def _refused(response, field):
    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["loc"] == ["body", field]


# ── writing ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("field", ["timecode_start", "timecode_end"])
@pytest.mark.parametrize("raw", BAD)
def test_a_guest_cannot_store_it(world, field, raw):
    r = _send(world.guest, f"/share/{world.link.token}/comment", field, raw,
              guest_email="guest@example.com", guest_name="Guest")
    _refused(r, field)
    assert world.bodies() == []


@pytest.mark.parametrize("field", ["timecode_start", "timecode_end"])
@pytest.mark.parametrize("raw", BAD)
def test_a_member_cannot_store_it(world, field, raw):
    r = _send(world.member, f"/assets/{world.asset.id}/comments", field, raw,
              version_id=str(world.version.id))
    _refused(r, field)
    assert world.bodies() == []


@pytest.mark.parametrize("raw", BAD)
def test_a_reply_cannot_store_it(world, raw):
    root = world.row("root", 1.0)
    r = _send(world.member, f"/assets/{world.asset.id}/comments/{root.id}/replies",
              "timecode_start", raw, version_id=str(world.version.id))
    _refused(r, "timecode_start")
    assert world.bodies() == ["root"]


@pytest.mark.parametrize("raw", ["null", "0", "0.0", "12.345", "90000"])
def test_an_ordinary_timecode_is_stored_as_sent(world, raw):
    r = _send(world.guest, f"/share/{world.link.token}/comment", "timecode_start", raw,
              guest_email="guest@example.com", guest_name="Guest")
    assert r.status_code == 201, r.text
    assert r.json()["timecode_start"] == json.loads(raw)
    [listed] = world.guest.get(f"/share/{world.link.token}/comments").json()
    assert listed["timecode_start"] == json.loads(raw)


def test_infinity_elsewhere_in_a_refused_body_is_answered(world):
    """The 422 echoes what was sent, and the whole body when a field is missing.
    Infinity is not JSON, so the answer itself used to fail with a 500."""
    r = world.guest.post(f"/share/{world.link.token}/comment",
                         content='{"annotation": {"drawing_data": {"x": [1e999]}}}',
                         headers={"Content-Type": "application/json"})
    assert r.status_code == 422, r.text
    assert r.json()["detail"][0]["loc"] == ["body", "body"]


# ── reading rows stored before ────────────────────────────────────────────────

@pytest.mark.parametrize("field", ["timecode_start", "timecode_end"])
@pytest.mark.parametrize("value", STORED)
def test_a_stored_one_reads_as_no_timecode(world, field, value):
    good = world.row("good", 1.0, 2.0)
    bad = world.row("bad", **{"start": 1.0, "end": None, field.removeprefix("timecode_"): value})

    for client, url in [(world.guest, f"/share/{world.link.token}/comments"),
                        (world.member, f"/assets/{world.asset.id}/comments")]:
        r = client.get(url)
        assert r.status_code == 200, r.text
        rows = {row["id"]: row for row in r.json()}
        assert rows[str(bad.id)][field] is None
        assert (rows[str(good.id)]["timecode_start"], rows[str(good.id)]["timecode_end"]) == (1.0, 2.0)


@pytest.mark.parametrize("fmt", EXPORTS)
@pytest.mark.parametrize("value", STORED)
def test_a_stored_one_does_not_break_an_export(world, fmt, value):
    world.row("good", 1.0, 2.0)
    world.row("bad start", value)
    world.row("bad end", 3.0, value)

    r = world.export(fmt)
    assert r.status_code == 200, r.text
    assert "good" in r.text and "bad end" in r.text
    # Without a timecode a comment is a CSV row and no marker, as any other.
    assert ("bad start" in r.text) == (fmt == "csv")
    if fmt == "csv":
        rows = {row["body"]: row for row in csv.DictReader(io.StringIO(r.text.lstrip("\ufeff")))}
        assert rows["bad start"]["timecode_smpte"] == ""
        assert rows["bad start"]["timecode_start_seconds"] == ""
        assert rows["bad end"]["timecode_end_seconds"] == ""
        assert rows["good"]["timecode_smpte"] == "00:00:01:00"


# ── drawings ──────────────────────────────────────────────────────────────────

def _nested(depth, kind=list):
    """A drawing `depth` containers deep, itself included."""
    value = 1
    for _ in range(depth - 1):
        value = [value] if kind is list else {"a": value}
    return {"objects": value}


def _annotate(world, comment, drawing):
    from apps.api.models.comment import Annotation

    world.db.add(Annotation(comment_id=comment.id, drawing_data=drawing))
    world.db.flush()


def _listings(world):
    return [(world.guest, f"/share/{world.link.token}/comments"),
            (world.member, f"/assets/{world.asset.id}/comments")]


@pytest.mark.parametrize("kind", [list, dict])
@pytest.mark.parametrize("depth", [65, 300, 900])
def test_a_drawing_nested_too_deep_is_refused(world, depth, kind):
    root = world.row("root", 1.0)
    annotation = {"drawing_data": _nested(depth, kind)}
    for client, url, extra in [
        (world.guest, f"/share/{world.link.token}/comment",
         {"guest_email": "guest@example.com", "guest_name": "Guest"}),
        (world.member, f"/assets/{world.asset.id}/comments", {}),
        (world.member, f"/assets/{world.asset.id}/comments/{root.id}/replies", {}),
    ]:
        r = client.post(url, json={"body": "deep", "version_id": str(world.version.id),
                                   "annotation": annotation, **extra})
        assert r.status_code == 422, r.text[:200]
        assert r.json()["detail"][0]["loc"] == ["body", "annotation", "drawing_data"]
    assert world.bodies() == ["root"]


def test_the_deepest_drawing_allowed_is_listed_on_the_deepest_reply(world):
    from apps.api.models.comment import COMMENT_TREE_MAX_DEPTH

    drawing = _nested(64)
    r = world.guest.post(f"/share/{world.link.token}/comment",
                         json={"body": "c0", "guest_email": "g@example.com", "guest_name": "G",
                               "annotation": {"drawing_data": drawing}})
    assert r.status_code == 201, r.text
    for n in range(1, COMMENT_TREE_MAX_DEPTH + 1):
        r = world.member.post(f"/assets/{world.asset.id}/comments/{r.json()['id']}/replies",
                              json={"body": f"c{n}", "version_id": str(world.version.id),
                                    "annotation": {"drawing_data": drawing}})
        assert r.status_code == 201, r.text

    for client, url in _listings(world):
        r = client.get(url)
        assert r.status_code == 200, r.text
        [row] = r.json()
        for _ in range(COMMENT_TREE_MAX_DEPTH):
            assert row["annotation"]["drawing_data"] == drawing
            [row] = row["replies"]
        assert row["body"] == f"c{COMMENT_TREE_MAX_DEPTH}"
        assert row["annotation"]["drawing_data"] == drawing


@pytest.mark.parametrize("depth", [253, 300, 900])
def test_a_stored_one_reads_as_no_drawing(world, depth):
    good, bad = world.row("good", 1.0), world.row("bad", 2.0)
    _annotate(world, good, {"objects": []})
    _annotate(world, bad, _nested(depth))

    for client, url in _listings(world):
        r = client.get(url)
        assert r.status_code == 200, r.text
        rows = {row["body"]: row for row in r.json()}
        assert rows["bad"]["annotation"] is None
        assert rows["good"]["annotation"]["drawing_data"] == {"objects": []}


# ── exports ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("fmt", EXPORTS)
def test_a_very_long_reply_chain_is_exported_whole_and_in_order(world, fmt):
    import sys
    from apps.api.models.comment import Comment

    depth = sys.getrecursionlimit() + 200
    parent = world.row("root", 1.0)
    ids = [uuid.uuid4() for _ in range(depth)]
    world.db.bulk_save_objects([
        Comment(id=ids[n], asset_id=world.asset.id, version_id=world.version.id,
                author_id=world.owner.id, body=f"r{n}.", parent_id=ids[n - 1] if n else parent.id)
        for n in range(depth)
    ])
    world.db.flush()

    r = world.export(fmt)
    assert r.status_code == 200, r.text[:200]
    assert f"r{depth - 1}." in r.text
    if fmt != "csv":  # ordered by time there, and these were all written at once
        assert r.text.index("r0.") < r.text.index("r1.") < r.text.index(f"r{depth - 1}.")


def _trash_a_very_long_chain(world):
    """A chain deeper than the recursion limit, its root deleted past the retention."""
    import sys
    from datetime import datetime, timedelta, timezone
    from apps.api.models.comment import Annotation, Comment

    root = world.row("root", 1.0)
    ids = [uuid.uuid4() for _ in range(sys.getrecursionlimit() + 200)]
    world.db.bulk_save_objects([
        Comment(id=ids[n], asset_id=world.asset.id, version_id=world.version.id,
                author_id=world.owner.id, body="r", parent_id=ids[n - 1] if n else root.id)
        for n in range(len(ids))
    ])
    world.db.add(Annotation(comment_id=ids[-1], drawing_data={"objects": []}))
    root.deleted_at = datetime.now(timezone.utc) - timedelta(days=60)
    world.db.flush()
    return ids


def test_a_very_long_reply_chain_does_not_stop_the_nightly_purge(world, monkeypatch):
    from apps.api.models.comment import Annotation
    from apps.api.tasks import cleanup_tasks

    monkeypatch.setattr(cleanup_tasks.settings, "soft_delete_retention_days", 30)
    replies = _trash_a_very_long_chain(world)
    kept = world.row("kept", 1.0)

    counts = cleanup_tasks._run_cleanup(world.db)
    assert counts.comments == len(replies) + 1
    assert world.bodies() == [kept.body]
    assert world.db.query(Annotation).filter(Annotation.comment_id == replies[-1]).count() == 0


def test_a_purge_takes_every_branch_of_a_thread_and_nothing_else(world):
    from apps.api.models.comment import Comment
    from apps.api.tasks import cleanup_tasks

    rows = {}
    for body, parent in [("root", None), ("a", "root"), ("b", "root"), ("a1", "a"), ("a2", "a"),
                         ("a1x", "a1"), ("b1", "b"), ("other", None), ("other1", "other")]:
        rows[body] = Comment(asset_id=world.asset.id, version_id=world.version.id, body=body,
                             author_id=world.owner.id, parent_id=rows[parent].id if parent else None)
        world.db.add(rows[body])
        world.db.flush()

    counts = cleanup_tasks.PurgeCounts()
    cleanup_tasks._purge_comment(world.db, rows["root"].id, counts)
    assert counts.comments == 7
    assert sorted(world.bodies()) == ["other", "other1"]


def test_each_reply_is_followed_by_its_own_replies():
    from types import SimpleNamespace
    from apps.api.services.comment_export import _descendants

    children = {"root": ["a", "b"], "a": ["a1", "a2"], "a1": ["a1x"], "b": ["b1"]}
    rows = {parent: [SimpleNamespace(id=i) for i in ids] for parent, ids in children.items()}
    assert [r.id for r in _descendants("root", rows)] == ["a", "a1", "a1x", "a2", "b", "b1"]


@pytest.mark.parametrize("fmt", ["fcpxml", "premiere_xml"])
def test_what_xml_cannot_hold_is_left_out_of_the_file(world, fmt):
    r = world.guest.post(f"/share/{world.link.token}/comment",
                         json={"body": "be\x01fo\x1bre \u00e9\U0001f3ac\tafter\ufffe", "timecode_start": 1,
                               "guest_email": "guest@example.com", "guest_name": "Gu\x0best"})
    assert r.status_code == 201, r.text

    r = world.export(fmt)
    assert r.status_code == 200, r.text
    ET.fromstring(r.content)
    assert "Guest: before \u00e9\U0001f3ac" in r.text and "after" in r.text
