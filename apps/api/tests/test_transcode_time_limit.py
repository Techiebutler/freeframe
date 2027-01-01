"""How long an ffmpeg run may take, and what happens when it takes longer (#398).

Every run got four hours. A CPU budget makes the same work take longer, so a
long master ran into that, and running into it was not handled at all.
"""
import asyncio
import json
import subprocess
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from apps.api.tests.test_processing_lifecycle import _seed_stuck, _status
from packages.transcoder.base import TranscodeJob
from packages.transcoder.ffmpeg_transcoder import FFmpegTranscoder, run_timeout

HOUR = 3600
RUNGS = ["1080p", "720p", "360p"]


@pytest.mark.parametrize("seconds, rungs, cores, hours", [
    # Nothing gets less than the four hours it always had.
    (60, 1, 16, 4),
    (HOUR, 3, 16, 4),
    (None, 3, 3, 4),
    (float("nan"), 3, 3, 4),
    # The master of the issue: 1.5 s per second of video, so 4.4 hours.
    (3 * HOUR, 3, 3, 24),
    (3 * HOUR, 3, 6, 12),
    (3 * HOUR, 1, 3, 8),
    # A header can claim any length, and a hung run still has to end.
    (1e12, 3, 3, 48),
    (float("inf"), 3, 3, 48),
])
def test_the_limit_follows_the_length_the_rungs_and_the_cores(seconds, rungs, cores, hours):
    assert run_timeout(seconds, rungs, cores) == hours * HOUR


def _transcode(monkeypatch, *, backend="cpu", slow_attempts=0, budget="3", copy=False,
               with_progress=False, seconds=3.0 * HOUR):
    """Run the real transcode with ffmpeg and ffprobe mocked.

    The first `slow_attempts` encodes run out of the time they were given.
    Returns the result, the encodes as (command, seconds allowed) and the links
    as (URL, seconds it is good for).
    """
    encodes, links = [], []
    stream = {"codec_name": "h264", "pix_fmt": "yuv420p", "r_frame_rate": "30/1",
              "duration": str(seconds), "width": 1920, "height": 1080}

    def encode(cmd, timeout):
        encodes.append((cmd, timeout))
        if len(encodes) <= slow_attempts:
            raise subprocess.TimeoutExpired(cmd, timeout)

    def run(cmd, timeout=None, **_kwargs):
        out = ""
        if cmd[0] == "ffprobe":
            picture = cmd[cmd.index("-select_streams") + 1] == "V:0"
            out = json.dumps({"streams": [stream] if picture else []})
        elif "hls" in cmd:
            encode(cmd, timeout)
        return MagicMock(returncode=0, stdout=out, stderr="")

    def presign(_operation, Params, ExpiresIn):
        links.append((f"https://s3.example.com/in.mp4?X-Amz-Signature={len(links)}", ExpiresIn))
        return links[-1][0]

    s3 = MagicMock()
    s3.generate_presigned_url.side_effect = presign
    monkeypatch.setenv("TRANSCODER_CPU_LIMIT", budget)
    module = "packages.transcoder.ffmpeg_transcoder"
    monkeypatch.setattr(f"{module}.available_cpus", lambda: 16)
    monkeypatch.setattr(f"{module}.get_backend", lambda: backend)
    monkeypatch.setattr("packages.transcoder.thumbnail.automatic_thumbnail", lambda *a, **k: True)
    if copy:
        monkeypatch.setenv("TRANSCODER_SOURCE_COPY", "1")
        monkeypatch.setattr(FFmpegTranscoder, "_copy_keyframe_refusal", lambda *a, **k: None)
    monkeypatch.setattr(
        FFmpegTranscoder, "_run_with_progress",
        lambda self, cmd, timeout, **_kwargs: encode(cmd, timeout),
    )
    job = TranscodeJob(
        media_id="m1", version_id="v1", input_s3_key="raw/in.mp4",
        output_s3_prefix="processed/m1/v1", qualities=["1080p"] if copy else RUNGS,
        progress_cb=(lambda _percent: None) if with_progress else None,
    )
    with patch("subprocess.run", side_effect=run):
        result = asyncio.run(FFmpegTranscoder(s3, "bucket").transcode(job))
    return SimpleNamespace(result=result, encodes=encodes, links=links)


@pytest.mark.parametrize("with_progress", [True, False])
@pytest.mark.parametrize("budget, hours", [("3", 24), ("6", 12), ("", 4.5)])
def test_a_low_budget_gives_a_long_master_more_time(monkeypatch, budget, hours, with_progress):
    ran = _transcode(monkeypatch, budget=budget, with_progress=with_progress)
    assert ran.result.success, ran.result.error
    assert [limit for _, limit in ran.encodes] == [hours * HOUR]


@pytest.mark.parametrize("with_progress", [True, False])
def test_a_gpu_that_hangs_leaves_the_job_to_the_cpu(monkeypatch, capsys, with_progress):
    ran = _transcode(monkeypatch, backend="nvenc", slow_attempts=1, with_progress=with_progress)
    assert ran.result.success, ran.result.error
    first, second = (" ".join(cmd) for cmd, _ in ran.encodes)
    assert "h264_nvenc" in first
    # Not the other GPU tier: that is the same device.
    assert "nvenc" not in second and "cuda" not in second and "libx264" in second
    log = capsys.readouterr().out
    assert "failed at runtime (timed out); retrying on the software pipeline" in log
    assert "X-Amz-Signature" not in log


def test_every_attempt_reads_through_a_link_that_lasts_as_long(monkeypatch):
    """The link of the probe is good for two hours. An attempt may take longer,
    and the one after it would then start with a link that no longer works."""
    ran = _transcode(monkeypatch, backend="nvenc", slow_attempts=1)
    good_for = dict(ran.links)
    used = [next(arg for arg in cmd if arg.startswith("https://")) for cmd, _ in ran.encodes]
    assert len(set(used)) == 2
    for url, (_, limit) in zip(used, ran.encodes):
        assert good_for[url] >= limit


def test_a_remux_that_takes_too_long_is_encoded(monkeypatch, capsys):
    ran = _transcode(monkeypatch, copy=True, slow_attempts=1)
    assert ran.result.success, ran.result.error
    first, second = (cmd for cmd, _ in ran.encodes)
    assert first[first.index("-c:v") + 1] == "copy"
    assert "libx264" in " ".join(second)
    log = capsys.readouterr().out
    assert "encoding it instead" in log
    assert "X-Amz-Signature" not in log


def test_out_of_time_in_software_fails_and_names_the_setting(monkeypatch):
    ran = _transcode(monkeypatch, slow_attempts=9)
    assert not ran.result.success
    assert len(ran.encodes) == 1, "the same encode would take as long again"
    assert ran.result.error == (
        "ffmpeg did not finish within 24 hours and was stopped. TRANSCODER_CPU_LIMIT gives it "
        "3 of 16 core(s): raise it, or ask for fewer TRANSCODER_QUALITIES"
    )


def test_out_of_time_without_a_budget_does_not_blame_it(monkeypatch):
    ran = _transcode(monkeypatch, slow_attempts=9, budget="")
    assert ran.result.error == "ffmpeg did not finish within 4.5 hours and was stopped"


# ── The sweep for stuck versions ─────────────────────────────────────────────
#
# It went by the start of the attempt, which was enough while no encode could
# take longer than its six hours.

def _encode_for(hours, live_db, version, monkeypatch, *, percents=range(0, 100), fails=False):
    """Run the real _process_video over an encode that reports `percents`
    evenly over `hours`. Returns how often the version was stamped."""
    from apps.api.tasks import transcode_tasks
    from packages.transcoder.base import TranscodeResult

    started = datetime.now(timezone.utc) - timedelta(hours=hours)
    clock = SimpleNamespace(passed=0.0)
    stamps = []

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            stamps.append(clock.passed)
            return started + timedelta(seconds=clock.passed)

    async def transcode(_self, job):
        for done, percent in enumerate(percents, 1):
            clock.passed = hours * HOUR * done / len(percents)
            job.progress_cb(percent)
        return TranscodeResult(success=True, hls_prefix="processed/p/a/v")

    version.last_activity_at = started
    live_db.flush()
    monkeypatch.setattr(transcode_tasks, "datetime", Clock)
    monkeypatch.setattr(transcode_tasks, "time", SimpleNamespace(monotonic=lambda: clock.passed))
    monkeypatch.setattr(transcode_tasks, "_publish_event", lambda *a, **k: False)
    # Its own session, which it closes: here the one of the test.
    session = MagicMock(wraps=live_db)
    session.close = lambda: None
    if fails:
        session.commit = MagicMock(side_effect=RuntimeError("connection lost"))
    monkeypatch.setattr(transcode_tasks, "SessionLocal", lambda: session)
    with patch("packages.transcoder.ffmpeg_transcoder.FFmpegTranscoder.transcode", transcode):
        transcode_tasks._process_video(
            MagicMock(), SimpleNamespace(id=version.asset_id, project_id="p"), version,
            SimpleNamespace(s3_key_raw="raw/x"), MagicMock(), "processed/p/a/v",
        )
    live_db.refresh(version)
    return len(stamps)


def _sweep(live_db):
    from apps.api.tasks import cleanup_tasks

    with patch("apps.api.services.redis_service.get_redis", return_value=MagicMock()), \
         patch("apps.api.tasks.celery_app.send_task_safe") as send:
        cleanup_tasks._requeue_stuck_processing(live_db, 6)
    return send.call_count


@pytest.mark.parametrize("trash_asset", [False, True])
def test_an_encode_longer_than_the_sweep_waits_is_not_taken_for_stuck(
        seed, live_db, monkeypatch, trash_asset):
    version = _seed_stuck(seed, datetime.now(timezone.utc), trash_asset=trash_asset)
    _encode_for(20, live_db, version, monkeypatch)
    assert _sweep(live_db) == 0
    assert _status(live_db, version).value == "processing"


def test_one_that_stopped_getting_on_is(seed, live_db, monkeypatch):
    version = _seed_stuck(seed, datetime.now(timezone.utc))
    _encode_for(0.5, live_db, version, monkeypatch)
    version.last_activity_at -= timedelta(hours=6)
    live_db.flush()
    assert _sweep(live_db) == 1


def test_the_attempt_after_a_failed_one_counts_as_well(seed, live_db, monkeypatch):
    """It starts from zero, so its progress is not shown until it has caught up."""
    version = _seed_stuck(seed, datetime.now(timezone.utc))
    _encode_for(20, live_db, version, monkeypatch, percents=[90, *range(0, 80)])
    assert _sweep(live_db) == 0


def test_it_is_stamped_every_few_minutes_and_not_at_every_percent(seed, live_db, monkeypatch):
    version = _seed_stuck(seed, datetime.now(timezone.utc))
    assert _encode_for(0.5, live_db, version, monkeypatch) == 5


def test_a_database_that_is_away_does_not_stop_the_encode(seed, live_db, monkeypatch):
    version = _seed_stuck(seed, datetime.now(timezone.utc))
    _encode_for(1, live_db, version, monkeypatch, fails=True)


def test_a_version_that_was_settled_meanwhile_is_left_alone(seed, live_db, monkeypatch):
    from apps.api.models.asset import ProcessingStatus

    version = _seed_stuck(seed, datetime.now(timezone.utc))
    version.processing_status = ProcessingStatus.failed
    _encode_for(8, live_db, version, monkeypatch)
    assert version.last_activity_at < datetime.now(timezone.utc) - timedelta(hours=7)
