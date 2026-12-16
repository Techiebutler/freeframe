"""The worker says which transcoding backend it picked, and why not the GPU (#707).

Detection used to fall back to the CPU without a word when /dev/dri was missing
or ffmpeg had no VAAPI encoder, so the only sign was slow transcodes.
"""
import pytest

from packages.transcoder import ffmpeg_transcoder as ft


@pytest.fixture
def env(monkeypatch):
    monkeypatch.delenv("TRANSCODER_PIPELINE", raising=False)
    monkeypatch.delenv("TRANSCODER_BACKEND", raising=False)
    monkeypatch.setattr(ft, "_BACKEND_CACHE", None)

    def set_hw(nvidia=False, dri=False, encoders=()):
        monkeypatch.setattr(ft, "_nvidia_available", lambda: nvidia)
        monkeypatch.setattr(ft, "_intel_available", lambda: dri)
        monkeypatch.setattr(ft, "_ffmpeg_has_encoder", lambda e: e in encoders)

    return set_hw


def test_intel_asked_and_available(env, monkeypatch):
    env(dri=True, encoders=("hevc_vaapi",))
    monkeypatch.setenv("TRANSCODER_PIPELINE", "Intel")
    assert ft.resolve_backend() == ("vaapi", "TRANSCODER_PIPELINE=Intel", None)


def test_intel_asked_without_dev_dri(env, monkeypatch):
    env(dri=False, encoders=("hevc_vaapi",))
    monkeypatch.setenv("TRANSCODER_PIPELINE", "Intel")
    backend, asked, reason = ft.resolve_backend()
    assert (backend, asked) == ("cpu", "TRANSCODER_PIPELINE=Intel")
    assert "/dev/dri is missing" in reason


def test_intel_asked_without_the_vaapi_encoder(env, monkeypatch):
    env(dri=True, encoders=())
    monkeypatch.setenv("TRANSCODER_PIPELINE", "Intel")
    backend, _, reason = ft.resolve_backend()
    assert backend == "cpu"
    assert "hevc_vaapi" in reason and "ENABLE_HWACCEL" in reason


def test_nvidia_asked_without_a_gpu(env, monkeypatch):
    env(nvidia=False, encoders=("hevc_nvenc",))
    monkeypatch.setenv("TRANSCODER_PIPELINE", "NVIDIA")
    backend, _, reason = ft.resolve_backend()
    assert backend == "cpu"
    assert "nvidia-smi" in reason


def test_software_asked(env, monkeypatch):
    env(nvidia=True, dri=True, encoders=("hevc_nvenc", "hevc_vaapi"))
    monkeypatch.setenv("TRANSCODER_PIPELINE", "Software")
    assert ft.resolve_backend() == ("cpu", "TRANSCODER_PIPELINE=Software", None)


@pytest.mark.parametrize("hw, expected", [
    (dict(nvidia=True, dri=True, encoders=("hevc_nvenc", "hevc_vaapi")), "nvenc"),
    (dict(dri=True, encoders=("hevc_vaapi",)), "vaapi"),
    (dict(), "cpu"),
])
def test_auto_order_is_unchanged(env, hw, expected):
    env(**hw)
    assert ft.resolve_backend() == (expected, "auto", None)
    assert ft.detect_backend() == expected


def test_legacy_backend_setting_still_works(env, monkeypatch):
    env(dri=True, encoders=("hevc_qsv",))
    monkeypatch.setenv("TRANSCODER_BACKEND", "qsv")
    assert ft.resolve_backend() == ("qsv", "TRANSCODER_BACKEND=qsv", None)


def test_the_worker_logs_its_pick_once(env, monkeypatch, capsys):
    env(dri=False, encoders=("hevc_vaapi",))
    monkeypatch.setenv("TRANSCODER_PIPELINE", "Intel")
    assert ft.get_backend() == "cpu"
    assert ft.get_backend() == "cpu"
    out = capsys.readouterr().out.strip().splitlines()
    assert out == [
        "[transcoder] backend: cpu (TRANSCODER_PIPELINE=Intel could not be used: "
        "/dev/dri is missing (pass the device through to the worker))"
    ]


def test_the_log_line_when_the_pick_is_what_was_asked(env, monkeypatch, capsys):
    env(dri=True, encoders=("hevc_vaapi",))
    monkeypatch.setenv("TRANSCODER_PIPELINE", "Intel")
    ft.get_backend()
    assert capsys.readouterr().out.strip() == "[transcoder] backend: vaapi (TRANSCODER_PIPELINE=Intel)"
