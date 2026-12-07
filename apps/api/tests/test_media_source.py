"""How the media folder is read: the paths that are accepted, the links that are refused, what a
scan sees, how a file is opened and fingerprinted, and what a mount that stops answering costs.

These run on a real temporary folder. Tests that need a link skip when the system does not let
the current user make one.
"""
import errno
import os
import subprocess
import threading
import time

import pytest

from apps.api.config import settings
from apps.api.schemas.upload import ALLOWED_MIME_TYPES
from apps.api.services import media_source as source

MIB = 1024 * 1024


@pytest.fixture
def root(tmp_path, monkeypatch):
    media = tmp_path / "media"
    media.mkdir()
    monkeypatch.setattr(settings, "media_source_root", str(media))
    return media


def make(root, rel, data=b"x" * 10):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def make_link(link, target, *, directory=False):
    try:
        os.symlink(target, link, target_is_directory=directory)
    except (OSError, NotImplementedError):
        pytest.skip("this system does not let the test make links")


def refused(call, code, root=None):
    """Run `call`, expect the module's error with `code`, and check it names no server path."""
    with pytest.raises(source.MediaSourceError) as caught:
        call()
    error = caught.value
    assert error.code == code
    if root is not None:
        for secret in (str(root), os.path.realpath(root), str(root.parent)):
            assert secret not in error.message
    return error


def deny(monkeypatch, function, name, error=None):
    """Make `os.<function>` fail for a path whose last segment is `name`, as a mount that
    refuses access (or a failing disk) would."""
    real = getattr(os, function)
    failure = error or PermissionError(errno.EACCES, "Permission denied")

    def guarded(path, *args, **kwargs):
        if os.path.basename(os.fspath(path)) == name:
            raise failure
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, function, guarded)


def on_entry_stat(monkeypatch, hook):
    """Call `hook(name)` ahead of every DirEntry.stat of a listing. The hook may raise."""
    real_scandir = os.scandir

    class Entry:
        def __init__(self, entry):
            self._entry = entry
            self.name = entry.name

        def is_dir(self, follow_symlinks=True):
            return self._entry.is_dir(follow_symlinks=follow_symlinks)

        def stat(self, follow_symlinks=True):
            hook(self.name)
            return self._entry.stat(follow_symlinks=follow_symlinks)

    class Listing:
        def __init__(self, path):
            self._listing = real_scandir(path)

        def __enter__(self):
            return (Entry(entry) for entry in self._listing.__enter__())

        def __exit__(self, *exc_info):
            return self._listing.__exit__(*exc_info)

    monkeypatch.setattr(os, "scandir", Listing)


DENIALS = [PermissionError(errno.EACCES, "Permission denied"), OSError(errno.EIO, "Input/output error")]


def lead_elsewhere(monkeypatch, name, target):
    """Make the real path of whatever is called `name` come out as `target`, as if it had been
    swapped for a link after the module looked at it."""
    real = os.path.realpath

    def swapped(path, *args, **kwargs):
        if os.path.basename(os.fspath(path)) == name:
            return str(target)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", swapped)


# ── Paths ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("given,expected", [
    ("", ""),
    ("a", "a"),
    ("Clients/Acme/Exports", "Clients/Acme/Exports"),
    ("Clients/Acme/Exports/", "Clients/Acme/Exports"),
    ("Clients/Acme Films/été 2024", "Clients/Acme Films/été 2024"),
])
def test_valid_paths_keep_the_spelling_they_have(given, expected):
    assert source.normalize_relative_path(given) == expected


@pytest.mark.parametrize("given", [
    "/etc", "/", "//server/share", "C:/Windows", "c:\\Windows", "C:", "a\\b",
    "..", "../x", "a/..", "a/../b", ".", "./a", "a/./b", "a//b", "a//", "//",
    "a\x00b", "a\nb", "a\tb", "a\x7fb", "a\ud800b",
    "x" * 1025, "é" * 1001,
    None, 5, b"a", ["a"],
])
def test_a_path_that_could_leave_the_root_or_is_malformed_is_refused(given):
    error = refused(lambda: source.normalize_relative_path(given), "invalid_path")
    assert error.status_code == 400


def test_the_root_is_a_folder_but_never_a_file():
    assert source.normalize_relative_path("") == ""
    refused(lambda: source.normalize_relative_path("", allow_root=False), "invalid_path")


def test_the_longest_accepted_path_is_accepted():
    assert source.normalize_relative_path("x" * source.MAX_PATH_CHARS) == "x" * source.MAX_PATH_CHARS


def test_path_pieces():
    assert source.join_path("", "a") == "a"
    assert source.join_path("a/b", "c") == "a/b/c"
    assert source.parent_path("a/b/c.mp4") == "a/b"
    assert source.parent_path("c.mp4") == ""
    assert source.base_name("a/b/c.mp4") == "c.mp4"
    assert source.is_within("a/b", "a") and source.is_within("a", "a") and source.is_within("a", "")
    assert not source.is_within("ab", "a") and not source.is_within("a", "a/b")


@pytest.mark.parametrize("a,recursive_a,b,recursive_b,overlap", [
    ("A", False, "A", False, True),
    ("A", True, "A", False, True),
    ("A", False, "A", True, True),
    ("A", True, "A/B", False, True),
    ("A/B", False, "A", True, True),
    ("A", True, "A/B/C", True, True),
    ("", True, "A/B", False, True),
    ("A", False, "A/B", False, False),
    ("A", False, "A/B", True, False),
    ("A/B", True, "A", False, False),
    ("A", True, "AB", True, False),
    ("A", True, "B", True, False),
    ("", False, "A", False, False),
])
def test_two_folders_overlap_when_they_cover_a_file_in_common(a, recursive_a, b, recursive_b, overlap):
    assert source.folders_overlap(a, recursive_a, b, recursive_b) is overlap
    assert source.folders_overlap(b, recursive_b, a, recursive_a) is overlap


@pytest.mark.parametrize("folder,recursive,file,covers", [
    ("A", False, "A/x.mp4", True),
    ("A", False, "A/B/x.mp4", False),
    ("A", True, "A/B/x.mp4", True),
    ("A", True, "AB/x.mp4", False),
    ("", False, "x.mp4", True),
    ("", False, "A/x.mp4", False),
    ("", True, "A/x.mp4", True),
])
def test_a_folder_covers_the_files_directly_inside_and_below_only_when_recursive(folder, recursive, file, covers):
    assert source.folder_covers_file(folder, recursive, file) is covers


@pytest.mark.parametrize("name,mime", [
    ("clip.mp4", "video/mp4"), ("CLIP.MP4", "video/mp4"), ("a.b.mov", "video/quicktime"),
    ("x.mkv", "video/x-matroska"), ("x.webm", "video/webm"), ("x.mpeg", "video/mpeg"),
    ("x.mpg", "video/mpeg"), ("x.m4v", "video/x-m4v"), ("x.avi", "video/x-msvideo"),
    ("x.wmv", "video/x-ms-wmv"),
    ("clip.mp4.part", None), ("clip.part.mp4", None), ("clip.tmp.mov", None),
    ("clip.TEMP.mov", None), ("clip.crdownload", None), ("clip.!qB.mp4", None),
    ("clip.uploading.mp4", None), ("clip.lock.mkv", None), ("clip.incomplete.avi", None),
    (".clip.mp4", None), ("~clip.mp4", None), ("clip.txt", None), ("clip", None),
    ("mp4", None), (".mp4", None), ("photo.jpg", None), ("sound.wav", None), ("clip.mp4 ", None),
])
def test_which_file_names_are_videos(name, mime):
    assert source.video_mime_type(name) == mime


def test_every_imported_type_is_one_the_upload_api_accepts():
    assert set(source.VIDEO_MIME_BY_EXTENSION.values()) <= ALLOWED_MIME_TYPES


@pytest.mark.parametrize("name,ok", [
    ("Exports", True), ("été", True), ("a b", True),
    ("", False), (".", False), ("..", False), ("a/b", False), ("a\\b", False),
    ("a\nb", False), ("a\x00", False), ("bad\udcff", False),
])
def test_which_names_can_be_part_of_a_path(name, ok):
    assert source.selectable_name(name) is ok


@pytest.mark.parametrize("name,ignored", [
    ("@eaDir", True), ("#recycle", True), ("#snapshot", True), ("$RECYCLE.BIN", True),
    ("System Volume Information", True), ("lost+found", True), ("__MACOSX", True),
    (".git", True), (".hidden", True),
    ("Exports", False), ("eaDir", False), ("recycle", False),
])
def test_housekeeping_folders_are_ignored(name, ignored):
    assert source.is_ignored_directory(name) is ignored


# ── The root ─────────────────────────────────────────────────────────────────

def test_nothing_is_available_without_a_mounted_folder(monkeypatch, tmp_path):
    file = tmp_path / "file"
    file.write_text("x")
    for value in ("", "   ", None, str(tmp_path / "missing"), str(file)):
        monkeypatch.setattr(settings, "media_source_root", value)
        assert source.root_available() is False
        error = refused(source.root_directory, "not_mounted")
        assert error.status_code == 503
        assert str(tmp_path) not in error.message


def test_a_mounted_folder_is_available(root):
    assert source.root_available() is True
    assert source.root_directory() == os.path.realpath(root)


def test_the_root_itself_may_be_a_link(tmp_path, monkeypatch):
    real = tmp_path / "real"
    (real / "in").mkdir(parents=True)
    link = tmp_path / "mount"
    make_link(link, real, directory=True)
    monkeypatch.setattr(settings, "media_source_root", str(link))

    assert source.root_available() is True
    assert source.list_subdirectories("", 10) == (["in"], False)


# ── Folders ──────────────────────────────────────────────────────────────────

def test_a_folder_is_resolved_under_the_root(root):
    (root / "Clients" / "Acme").mkdir(parents=True)
    base = os.path.realpath(root)

    assert source.resolve_directory("") == base
    assert source.resolve_directory("Clients/Acme") == os.path.join(base, "Clients", "Acme")
    assert source.folder_problem("Clients/Acme") is None


def test_a_missing_folder_and_a_file_are_not_folders(root, tmp_path):
    make(root, "file.mp4")

    assert refused(lambda: source.resolve_directory("nope"), "not_found", root).status_code == 404
    assert refused(lambda: source.resolve_directory("file.mp4"), "not_a_folder", root).status_code == 404
    assert source.folder_problem("nope") == "This folder does not exist on the server."


@pytest.mark.parametrize("path", ["../outside", "/etc", "a/../..", "C:/Windows", "a\\b"])
def test_a_forged_path_never_reaches_the_file_system(root, path):
    refused(lambda: source.resolve_directory(path), "invalid_path", root)
    refused(lambda: source.list_subdirectories(path, 10), "invalid_path", root)
    refused(lambda: source.scan_folder(path, recursive=True, max_files=10), "invalid_path", root)
    refused(lambda: source.open_source_file(path), "invalid_path", root)


def test_a_linked_folder_is_refused_wherever_it_is_in_the_path(root, tmp_path):
    outside = tmp_path / "outside"
    (outside / "inner").mkdir(parents=True)
    (root / "real").mkdir()
    make_link(root / "shortcut", outside, directory=True)
    make_link(root / "real" / "inside", outside, directory=True)

    for path in ("shortcut", "shortcut/inner", "real/inside", "real/inside/inner"):
        error = refused(lambda: source.resolve_directory(path), "link", root)
        assert error.status_code == 400
    assert source.folder_problem("shortcut") == "This path goes through a link, and links are not followed."


@pytest.mark.skipif(os.name != "nt", reason="junctions exist on Windows only")
def test_a_windows_junction_is_a_link_too(root, tmp_path):
    outside = tmp_path / "outside"
    (outside / "inner").mkdir(parents=True)
    make(outside, "secret.mp4")
    done = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(root / "junction"), str(outside)], capture_output=True,
    )
    if done.returncode != 0:
        pytest.skip("this system does not let the test make a junction")
    make(root, "in/ok.mp4")

    refused(lambda: source.resolve_directory("junction"), "link", root)
    refused(lambda: source.list_subdirectories("junction", 10), "link", root)
    refused(lambda: source.scan_folder("junction", recursive=True, max_files=10), "link", root)
    refused(lambda: source.open_source_file("junction/secret.mp4"), "link", root)
    assert source.list_subdirectories("", 10) == (["in"], False)
    scan = source.scan_folder("", recursive=True, max_files=10)
    assert [v.path for v in scan.videos] == ["in/ok.mp4"]


def test_a_folder_that_ends_up_somewhere_else_than_it_looked_is_refused(root, tmp_path, monkeypatch):
    # The last check: no segment looked like a link, but the folder is not where it was said to be.
    (root / "Clients").mkdir()
    (tmp_path / "outside").mkdir()
    lead_elsewhere(monkeypatch, "Clients", tmp_path / "outside")

    refused(lambda: source.resolve_directory("Clients"), "link", root)
    refused(lambda: source.list_subdirectories("Clients", 10), "link", root)
    refused(lambda: source.scan_folder("Clients", recursive=True, max_files=10), "link", root)


def test_saving_a_folder_needs_the_spelling_it_has_on_disk(root):
    (root / "Clients").mkdir()

    assert source.resolve_directory("Clients", exact_names=True)
    refused(lambda: source.resolve_directory("clients", exact_names=True), "not_found", root)


def test_the_listing_names_the_folders_directly_inside(root):
    for name in ("Zeta", "alpha", "Beta", "@eaDir", "#recycle", ".git", "$RECYCLE.BIN"):
        (root / name).mkdir()
    (root / "alpha" / "deeper").mkdir()
    make(root, "file.mp4")

    assert source.list_subdirectories("", 100) == (["alpha", "Beta", "Zeta"], False)
    assert source.list_subdirectories("alpha", 100) == (["deeper"], False)
    assert source.list_subdirectories("Beta", 100) == ([], False)


def test_the_listing_is_cut_at_its_limit(root):
    for n in range(5):
        (root / f"d{n}").mkdir()

    assert source.list_subdirectories("", 3) == (["d0", "d1", "d2"], True)
    assert source.list_subdirectories("", 5) == (["d0", "d1", "d2", "d3", "d4"], False)


def test_the_listing_leaves_links_out(root, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "real").mkdir()
    make_link(root / "shortcut", outside, directory=True)

    assert source.list_subdirectories("", 10) == (["real"], False)


def test_listing_a_missing_folder_says_so(root):
    refused(lambda: source.list_subdirectories("missing", 10), "not_found", root)


@pytest.mark.parametrize("denial", DENIALS, ids=["denied", "io-error"])
def test_a_folder_the_server_cannot_read_is_reported_in_words(root, monkeypatch, denial):
    (root / "Locked").mkdir()
    deny(monkeypatch, "scandir", "Locked", denial)

    for call in (
        lambda: source.list_subdirectories("Locked", 10),
        lambda: source.scan_folder("Locked", recursive=True, max_files=10),
    ):
        error = refused(call, "unreadable", root)
        assert error.status_code == 503 and "access rights" in error.message


@pytest.mark.parametrize("denial", DENIALS, ids=["denied", "io-error"])
def test_a_segment_the_server_cannot_look_at_is_reported_in_words(root, monkeypatch, denial):
    make(root, "Locked/inside/clip.mp4")
    deny(monkeypatch, "lstat", "Locked", denial)

    error = refused(lambda: source.resolve_directory("Locked/inside"), "unreadable", root)

    assert error.status_code == 503


# ── Scanning ─────────────────────────────────────────────────────────────────

def test_a_scan_sees_the_videos_of_the_folder(root):
    make(root, "in/b.mp4")
    make(root, "in/a.MOV", b"y" * 20)
    make(root, "in/notes.txt")
    make(root, "in/sub/c.mp4")

    scan = source.scan_folder("in", recursive=False, max_files=100)

    assert [(v.path, v.size) for v in scan.videos] == [("in/a.MOV", 20), ("in/b.mp4", 10)]
    assert scan.complete is True and scan.note is None
    assert scan.videos[0].mtime_ns == os.stat(root / "in" / "a.MOV").st_mtime_ns


def test_a_recursive_scan_goes_down_but_skips_housekeeping_folders(root):
    for rel in (
        "in/z.mp4", "in/a/one.mp4", "in/a/deep/two.mp4", "in/b/three.mp4",
        "in/@eaDir/thumb.mp4", "in/.hidden/hid.mp4", "in/#recycle/old.mp4",
    ):
        make(root, rel)

    scan = source.scan_folder("in", recursive=True, max_files=100)

    assert sorted(v.path for v in scan.videos) == [
        "in/a/deep/two.mp4", "in/a/one.mp4", "in/b/three.mp4", "in/z.mp4",
    ]
    assert scan.complete is True


def test_a_scan_can_start_at_the_root(root):
    make(root, "top.mp4")
    make(root, "in/inner.mp4")

    assert [v.path for v in source.scan_folder("", recursive=False, max_files=10).videos] == ["top.mp4"]
    assert sorted(v.path for v in source.scan_folder("", recursive=True, max_files=10).videos) == [
        "in/inner.mp4", "top.mp4",
    ]


def test_a_scan_does_not_follow_links(root, tmp_path):
    outside = tmp_path / "outside"
    make(outside, "secret.mp4")
    make(root, "in/real.mp4")
    make_link(root / "in" / "link.mp4", outside / "secret.mp4")
    make_link(root / "in" / "linked", outside, directory=True)

    scan = source.scan_folder("in", recursive=True, max_files=100)

    assert [v.path for v in scan.videos] == ["in/real.mp4"]


def test_a_scan_of_a_missing_folder_fails_with_the_reason(root):
    refused(lambda: source.scan_folder("missing", recursive=True, max_files=10), "not_found", root)


def test_a_scan_that_finds_too_many_videos_stops_and_says_so(root):
    for n in range(5):
        make(root, f"in/v{n}.mp4")

    scan = source.scan_folder("in", recursive=False, max_files=3)
    assert [v.path for v in scan.videos] == ["in/v0.mp4", "in/v1.mp4", "in/v2.mp4"]
    assert scan.complete is False and "narrower" in scan.note

    exact = source.scan_folder("in", recursive=False, max_files=5)
    assert len(exact.videos) == 5 and exact.complete is True and exact.note is None


def test_a_scan_that_runs_out_of_time_says_so(root):
    make(root, "in/a.mp4")
    make(root, "in/sub/b.mp4")

    scan = source.scan_folder("in", recursive=True, max_files=10, deadline=time.monotonic() - 1)

    assert scan.complete is False and scan.videos == [] and "too long" in scan.note


def test_a_scan_goes_down_to_the_depth_limit_and_no_further(root):
    deepest = "in" + "/d" * source.MAX_DEPTH
    make(root, f"{deepest}/inside.mp4")
    make(root, f"{deepest}/d/beyond.mp4")

    scan = source.scan_folder("in", recursive=True, max_files=10)

    assert [v.path for v in scan.videos] == [f"{deepest}/inside.mp4"]


def test_a_scan_does_not_look_at_what_it_cannot_use(root, monkeypatch):
    make(root, "in/clip.mp4")
    make(root, "in/notes.txt")
    make(root, "in/photo.jpg")
    statted = []
    on_entry_stat(monkeypatch, statted.append)

    scan = source.scan_folder("in", recursive=False, max_files=10)

    assert [v.path for v in scan.videos] == ["in/clip.mp4"]
    assert statted == ["clip.mp4"]


def test_a_subfolder_that_cannot_be_read_is_skipped_and_the_scan_says_it_is_incomplete(root, monkeypatch):
    make(root, "in/a.mp4")
    make(root, "in/Open/b.mp4")
    make(root, "in/Locked/c.mp4")
    deny(monkeypatch, "scandir", "Locked")

    scan = source.scan_folder("in", recursive=True, max_files=10)

    assert [v.path for v in scan.videos] == ["in/a.mp4", "in/Open/b.mp4"]
    assert scan.complete is False
    assert scan.note == "Some files or subfolders could not be read and were skipped."


def test_a_file_that_cannot_be_looked_at_leaves_the_scan_incomplete(root, monkeypatch):
    make(root, "in/ok.mp4")
    make(root, "in/broken.mp4")

    def hook(name):
        if name == "broken.mp4":
            raise OSError(errno.EIO, "Input/output error")

    on_entry_stat(monkeypatch, hook)

    scan = source.scan_folder("in", recursive=False, max_files=10)

    assert [v.path for v in scan.videos] == ["in/ok.mp4"]
    assert scan.complete is False and "could not be read" in scan.note


def test_a_file_that_vanished_since_it_was_listed_is_simply_gone(root, monkeypatch):
    make(root, "in/ok.mp4")
    make(root, "in/gone.mp4")

    def hook(name):
        if name == "gone.mp4":
            raise FileNotFoundError(name)

    on_entry_stat(monkeypatch, hook)

    scan = source.scan_folder("in", recursive=False, max_files=10)

    assert [v.path for v in scan.videos] == ["in/ok.mp4"]
    assert scan.complete is True and scan.note is None


# ── Opening and reading a file ───────────────────────────────────────────────

def test_a_file_is_read_at_any_offset(root):
    body = os.urandom(5000)
    path = make(root, "in/clip.mp4", body)

    with source.open_source_file("in/clip.mp4") as opened:
        assert opened.size == 5000
        assert opened.current_state() == (5000, os.stat(path).st_mtime_ns)
        assert opened.read_at(0, 100) == body[:100]
        assert opened.read_at(4000, 1000) == body[4000:]
        assert opened.read_at(4900, 500) == body[4900:]
        assert opened.read_at(5000, 10) == b""
    opened.close()


def test_a_file_bigger_than_one_read_is_read_whole(root):
    body = os.urandom(9 * MIB + 17)
    make(root, "clip.mp4", body)

    with source.open_source_file("clip.mp4") as opened:
        assert opened.read_at(0, len(body)) == body


def test_the_state_of_an_open_file_follows_the_file(root):
    path = make(root, "clip.mp4", b"x" * 100)

    with source.open_source_file("clip.mp4") as opened:
        before = opened.current_state()
        with open(path, "ab") as handle:
            handle.write(b"y" * 50)
        assert opened.current_state()[0] == 150
        assert opened.current_state() != before


@pytest.mark.parametrize("path,code,status", [
    ("in/missing.mp4", "not_found", 404),
    ("missing/clip.mp4", "not_found", 404),
    ("in", "not_a_file", 404),
    ("../clip.mp4", "invalid_path", 400),
    ("/etc/passwd", "invalid_path", 400),
    ("in/../in/clip.mp4", "invalid_path", 400),
    ("C:/clip.mp4", "invalid_path", 400),
    ("", "invalid_path", 400),
])
def test_a_file_that_cannot_be_opened_is_refused_in_words(root, path, code, status):
    make(root, "in/clip.mp4")

    error = refused(lambda: source.open_source_file(path), code, root)

    assert error.status_code == status


def test_a_link_to_a_file_is_refused(root, tmp_path):
    secret = make(tmp_path / "outside", "secret.mp4")
    (root / "in").mkdir()
    make_link(root / "in" / "clip.mp4", secret)

    refused(lambda: source.open_source_file("in/clip.mp4"), "link", root)


def test_a_file_in_a_linked_folder_is_refused(root, tmp_path):
    make(tmp_path / "outside", "secret.mp4")
    make_link(root / "shortcut", tmp_path / "outside", directory=True)

    refused(lambda: source.open_source_file("shortcut/secret.mp4"), "link", root)


def test_a_file_that_ends_up_somewhere_else_than_it_looked_is_refused(root, tmp_path, monkeypatch):
    make(root, "in/clip.mp4")
    make(tmp_path / "outside", "clip.mp4")
    lead_elsewhere(monkeypatch, "clip.mp4", tmp_path / "outside" / "clip.mp4")
    closed = []
    real_close = os.close
    monkeypatch.setattr(os, "close", lambda fd: (closed.append(fd), real_close(fd))[1])

    refused(lambda: source.open_source_file("in/clip.mp4"), "link", root)

    assert len(closed) == 1


@pytest.mark.parametrize("function", ["lstat", "open"])
@pytest.mark.parametrize("denial", DENIALS, ids=["denied", "io-error"])
def test_a_file_the_server_cannot_read_is_reported_in_words(root, monkeypatch, function, denial):
    make(root, "in/clip.mp4")
    deny(monkeypatch, function, "clip.mp4", denial)

    error = refused(lambda: source.open_source_file("in/clip.mp4"), "unreadable", root)

    assert error.status_code == 503


# ── Fingerprint ──────────────────────────────────────────────────────────────

def digest_of(root, name):
    with source.open_source_file(name) as opened:
        return source.fingerprint(opened, opened.size)


def test_the_fingerprint_follows_the_content_and_not_the_date(root):
    body = os.urandom(3000)
    make(root, "a.mp4", body)
    later = make(root, "b.mp4", body)
    os.utime(later, (1_000_000_000, 1_000_000_000))
    flipped = bytearray(body)
    flipped[1500] ^= 1
    make(root, "c.mp4", bytes(flipped))
    make(root, "d.mp4", body + b"\0")

    assert digest_of(root, "a.mp4") == digest_of(root, "b.mp4")
    assert len({digest_of(root, n) for n in ("a.mp4", "c.mp4", "d.mp4")}) == 3


def test_a_big_file_is_told_apart_where_it_is_sampled(root):
    size = 30 * MIB
    body = bytearray(os.urandom(size))
    make(root, "big.mp4", bytes(body))
    digests = {digest_of(root, "big.mp4")}
    for position in (0, size - 1, 4 * MIB + 10):
        changed = bytearray(body)
        changed[position] ^= 1
        make(root, "changed.mp4", bytes(changed))
        digests.add(digest_of(root, "changed.mp4"))

    assert len(digests) == 4


class CountingFile:
    """A file of `size` zero bytes that only keeps count of how it is read."""

    def __init__(self, size):
        self.size = size
        self.calls = []

    def read_at(self, offset, length):
        assert 0 <= offset and offset + length <= self.size
        self.calls.append((offset, length))
        return bytes(length)


def test_a_file_up_to_24_mib_is_read_whole_and_a_bigger_one_is_sampled():
    limit = 24 * MIB
    whole = CountingFile(limit)
    source.fingerprint(whole, limit)
    assert sum(length for _, length in whole.calls) == limit

    bigger = CountingFile(limit + 1)
    source.fingerprint(bigger, limit + 1)
    assert sum(length for _, length in bigger.calls) == limit
    assert len(bigger.calls) == 2 + 64
    assert bigger.calls[0] == (0, 4 * MIB)
    assert bigger.calls[1] == (limit + 1 - 4 * MIB, 4 * MIB)


def test_a_huge_file_costs_the_same_as_a_big_one():
    huge = CountingFile(300 * 1024 * MIB)

    source.fingerprint(huge, huge.size)

    assert sum(length for _, length in huge.calls) == 24 * MIB
    first_sample, last_sample = huge.calls[2], huge.calls[-1]
    assert first_sample[0] == 4 * MIB
    assert last_sample[0] + last_sample[1] == huge.size - 4 * MIB


# ── A mount that stops answering ─────────────────────────────────────────────

def test_a_bounded_call_gives_back_its_result_or_its_error():
    assert source.bounded(lambda a, b=0: a + b, 1, b=2) == 3
    with pytest.raises(ZeroDivisionError):
        source.bounded(lambda: 1 / 0)


def test_a_bounded_call_gives_up_on_a_mount_that_does_not_answer(monkeypatch):
    monkeypatch.setattr(source, "IO_TIMEOUT_SECONDS", 0.2)
    release = threading.Event()
    try:
        error = refused(lambda: source.bounded(release.wait, 10), "not_answering")
        assert error.status_code == 503
    finally:
        release.set()
    for _ in range(100):
        try:
            assert source.bounded(lambda: "ok") == "ok"
            break
        except source.MediaSourceError:
            time.sleep(0.05)
    else:
        pytest.fail("the slot of the call that was given up on was never given back")


def test_calls_waiting_on_the_mount_are_limited(monkeypatch):
    release = threading.Event()
    started = threading.Semaphore(0)

    def hold():
        started.release()
        release.wait(10)

    callers = [
        threading.Thread(target=lambda: source.bounded(hold)) for _ in range(source.IO_MAX_IN_FLIGHT)
    ]
    for caller in callers:
        caller.start()
    try:
        for _ in callers:
            assert started.acquire(timeout=5)
        error = refused(lambda: source.bounded(lambda: "never runs"), "not_answering")
        assert error.status_code == 503
    finally:
        release.set()
        for caller in callers:
            caller.join(5)
