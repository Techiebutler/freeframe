"""The media folder an administrator mounts for watched folders, and how it is read safely.

Everything that reaches this folder on behalf of a user or of a database row goes through
here: the picker's listing, saving a watched folder, the worker's scan and the worker's opening
of a file. The same four rules apply each time:

1. A path is relative to MEDIA_SOURCE_ROOT, in POSIX form, and nothing else is accepted: no
   leading slash, drive letter or backslash, no `.` or `..` segment, no control character.
2. A path is walked one segment at a time with lstat. A segment that is a symbolic link, or a
   Windows reparse point, ends the walk with an error, so a link can neither lead out of the
   root nor into a folder another project is not allowed to see.
3. The path that was walked is compared with what the operating system resolves it to, which
   catches whatever the per-segment checks cannot see.
4. A file is opened with O_NOFOLLOW where the platform has it, and the open file is checked
   (a regular file, the same one the path named a moment ago) before any byte is read.

Only relative paths leave this module: an absolute path is never put in a message, a response
or a database row. The root itself may be a symlink or a bind mount, which is the
administrator's business; what is checked is everything below it.
"""
import errno
import hashlib
import logging
import os
import stat
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from typing import Callable, Optional, TypeVar

from ..config import settings

log = logging.getLogger(__name__)

T = TypeVar("T")

# Characters of a folder path. 1024 keeps every index on these paths well inside what
# PostgreSQL can index, in bytes as well as in characters.
MAX_PATH_CHARS = 1024
MAX_PATH_BYTES = 2000
# How deep a recursive watch looks. Far deeper than any real production tree.
MAX_DEPTH = 24

# NAS and operating-system housekeeping folders that never hold anything to import. Compared
# in lower case. Anything starting with a dot is hidden as well.
IGNORED_DIRECTORY_NAMES = frozenset({
    "@eadir", "#recycle", "#snapshot", "$recycle.bin", "system volume information",
    "lost+found", "__macosx",
})

# What FreeFrame accepts for video, by extension. The values are the types the upload API
# accepts (`ALLOWED_MIME_TYPES`), so an imported file is the same kind of video as an uploaded
# one.
VIDEO_MIME_BY_EXTENSION = {
    ".mp4": "video/mp4",
    ".m4v": "video/x-m4v",
    ".mov": "video/quicktime",
    ".avi": "video/x-msvideo",
    ".mkv": "video/x-matroska",
    ".webm": "video/webm",
    ".mpg": "video/mpeg",
    ".mpeg": "video/mpeg",
    ".wmv": "video/x-ms-wmv",
}

# A name with one of these before the video extension is a copy that is still going, however
# long it has been quiet: `clip.part.mp4`. The usual temporary names with the marker last
# (`clip.mp4.part`) already fail the extension test.
_TEMPORARY_MARKERS = (
    ".part", ".partial", ".tmp", ".temp", ".crdownload", ".download", ".filepart", ".!qb",
    ".uploading", ".lock", ".incomplete",
)

_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


class MediaSourceError(Exception):
    """A request for a path of the media root that cannot be honoured. `message` is written
    for the person who asked and never contains an absolute path."""

    def __init__(self, message: str, status_code: int = 400, code: str = "invalid_path"):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


def _not_mounted() -> MediaSourceError:
    return MediaSourceError(
        "No media folder is available on the server. Ask an administrator to mount one.",
        503, "not_mounted",
    )


def _not_found() -> MediaSourceError:
    return MediaSourceError("This folder does not exist on the server.", 404, "not_found")


def _unreadable() -> MediaSourceError:
    return MediaSourceError(
        "The server cannot read this folder. An administrator has to check the access rights "
        "of the mounted media folder.",
        503, "unreadable",
    )


def _link() -> MediaSourceError:
    return MediaSourceError(
        "This path goes through a link, and links are not followed.", 400, "link",
    )


def _invalid(reason: str) -> MediaSourceError:
    return MediaSourceError(f"Invalid folder path: {reason}.", 400, "invalid_path")


def _not_answering() -> MediaSourceError:
    return MediaSourceError(
        "The media folder is not answering. Try again in a moment, and ask an administrator "
        "to check the storage it is mounted from if this lasts.",
        503, "not_answering",
    )


# ── Requests ─────────────────────────────────────────────────────────────────

# A network mount that stops answering blocks a file system call for as long as it likes, and
# an API request that made one is a thread (and a database connection) it never gives back.
# The API therefore makes its calls through `bounded`: few at a time, each with a deadline, so
# a stuck mount costs a handful of threads and an error message instead of the whole server.
# The importer runs in its own worker process and calls the module's functions directly.
IO_TIMEOUT_SECONDS = 10.0
IO_MAX_IN_FLIGHT = 4
_io_slots = threading.BoundedSemaphore(IO_MAX_IN_FLIGHT)
_io_pool = ThreadPoolExecutor(max_workers=IO_MAX_IN_FLIGHT, thread_name_prefix="media-source")


def bounded(call: Callable[..., T], *args, **kwargs) -> T:
    """`call(*args, **kwargs)` for a request: its result, its exception, or a 503
    MediaSourceError when the mount takes longer than IO_TIMEOUT_SECONDS or too many calls
    are already waiting on it."""
    if not _io_slots.acquire(blocking=False):
        raise _not_answering()

    def run() -> tuple[bool, object]:
        try:
            return True, call(*args, **kwargs)
        except BaseException as exc:  # noqa: BLE001 - handed back to the caller below
            return False, exc
        finally:
            _io_slots.release()

    try:
        future = _io_pool.submit(run)
    except BaseException:
        _io_slots.release()
        raise
    try:
        ok, value = future.result(timeout=IO_TIMEOUT_SECONDS)
    except FutureTimeout:
        raise _not_answering() from None
    if not ok:
        raise value  # type: ignore[misc]
    return value  # type: ignore[return-value]


# ── Paths ────────────────────────────────────────────────────────────────────

def _has_control_character(value: str) -> bool:
    return any(ord(c) < 32 or ord(c) == 127 for c in value)


def selectable_name(name: str) -> bool:
    """Whether a directory entry's name can be part of a path this module accepts.

    Names that cannot be (a backslash, a control character, bytes that are not valid text) are
    left out of listings and scans rather than offered and then refused.
    """
    if name in ("", ".", "..") or "/" in name or "\\" in name or _has_control_character(name):
        return False
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def normalize_relative_path(value: object, *, allow_root: bool = True) -> str:
    """The canonical form of a path relative to the media root, or MediaSourceError.

    "" is the root itself. One trailing slash is tolerated and dropped; nothing else is
    rewritten, so a name keeps the spelling it has on disk.
    """
    if not isinstance(value, str):
        raise _invalid("it must be text")
    if value == "":
        if not allow_root:
            raise _invalid("it is empty")
        return ""
    if _has_control_character(value):
        raise _invalid("it contains a control character")
    if "\\" in value:
        raise _invalid("it contains a backslash")
    if value.startswith("/"):
        raise _invalid("it must be relative to the media folder, not absolute")
    if len(value) >= 2 and value[1] == ":" and value[0].isalpha():
        raise _invalid("it must be relative to the media folder, not absolute")
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError:
        raise _invalid("it is not valid text") from None
    if len(value) > MAX_PATH_CHARS or size > MAX_PATH_BYTES:
        raise _invalid("it is too long")
    parts = value.split("/")
    if len(parts) > 1 and parts[-1] == "":
        parts.pop()
    for part in parts:
        if part in ("", ".", ".."):
            raise _invalid("it contains an empty, '.' or '..' segment")
    return "/".join(parts)


def join_path(parent: str, name: str) -> str:
    return f"{parent}/{name}" if parent else name


def parent_path(path: str) -> str:
    return path.rpartition("/")[0]


def base_name(path: str) -> str:
    return path.rpartition("/")[2]


def is_within(path: str, ancestor: str) -> bool:
    """`path` is `ancestor` or lies under it. The root ("") holds everything."""
    return ancestor == "" or path == ancestor or path.startswith(ancestor + "/")


def folders_overlap(path_a: str, recursive_a: bool, path_b: str, recursive_b: bool) -> bool:
    """Whether two watched folders of one project would cover a file in common.

    The same path always does, whatever the options. A folder that includes its subfolders
    covers every folder below it; one that does not covers only the files directly inside.
    """
    if path_a == path_b:
        return True
    if recursive_a and is_within(path_b, path_a):
        return True
    if recursive_b and is_within(path_a, path_b):
        return True
    return False


def folder_covers_file(folder_path: str, recursive: bool, file_path: str) -> bool:
    """Whether a watched folder is one that imports `file_path`."""
    if parent_path(file_path) == folder_path:
        return True
    return recursive and is_within(file_path, folder_path)


def is_ignored_directory(name: str) -> bool:
    return name.startswith(".") or name.lower() in IGNORED_DIRECTORY_NAMES


def video_mime_type(name: str) -> Optional[str]:
    """The upload type of a file name that is a video FreeFrame takes, else None."""
    stem, ext = os.path.splitext(name)
    mime = VIDEO_MIME_BY_EXTENSION.get(ext.lower())
    if mime is None:
        return None
    if name.startswith((".", "~")):
        return None
    lowered = stem.lower()
    if any(lowered.endswith(marker) for marker in _TEMPORARY_MARKERS):
        return None
    return mime


# ── The root ─────────────────────────────────────────────────────────────────

def root_directory() -> str:
    """The real path of the mounted root, or MediaSourceError when nothing is mounted."""
    configured = (settings.media_source_root or "").strip()
    if not configured:
        raise _not_mounted()
    try:
        real = os.path.realpath(configured)
        if not stat.S_ISDIR(os.stat(real).st_mode):
            raise _not_mounted()
    except OSError:
        raise _not_mounted() from None
    return real


def root_available() -> bool:
    try:
        root_directory()
    except MediaSourceError:
        return False
    return True


def _is_link(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & _REPARSE_POINT)


def _same_path(a: str, b: str) -> bool:
    return os.path.normcase(a) == os.path.normcase(b)


def _has_entry(directory: str, name: str) -> bool:
    """Whether `directory` holds an entry spelled exactly `name`. A case-insensitive mount
    answers lstat for any capitalisation, and two spellings of a folder would defeat the
    overlap check."""
    with os.scandir(directory) as entries:
        return any(entry.name == name for entry in entries)


def resolve_directory(relative_path: str, *, exact_names: bool = False) -> str:
    """The absolute path of a folder of the media root, after every check of the module doc.

    `exact_names` also requires each segment to be spelled as it is on disk; it is what saving
    a folder asks for. Raises MediaSourceError, whose message is fit to show.
    """
    relative = normalize_relative_path(relative_path)
    current = root_directory()
    for part in relative.split("/") if relative else []:
        candidate = os.path.join(current, part)
        try:
            st = os.lstat(candidate)
        except (FileNotFoundError, NotADirectoryError):
            raise _not_found() from None
        except PermissionError:
            raise _unreadable() from None
        except OSError as exc:
            log.warning("media source: cannot stat a path segment: %s", exc)
            raise _unreadable() from None
        if _is_link(st):
            raise _link()
        if not stat.S_ISDIR(st.st_mode):
            raise MediaSourceError("This path is not a folder.", 404, "not_a_folder")
        if exact_names:
            try:
                spelled_so = _has_entry(current, part)
            except OSError:
                raise _unreadable() from None
            if not spelled_so:
                raise _not_found()
        current = candidate
    try:
        resolved = os.path.realpath(current)
    except OSError:
        raise _unreadable() from None
    if not _same_path(resolved, current):
        raise _link()
    return current


def folder_problem(relative_path: str) -> Optional[str]:
    """Why a saved folder cannot be read right now, in words for the person who owns it."""
    try:
        resolve_directory(relative_path)
    except MediaSourceError as exc:
        return exc.message
    return None


def list_subdirectories(relative_path: str, limit: int) -> tuple[list[str], bool]:
    """Names of the folders directly inside a folder, sorted, and whether `limit` cut them.

    Links, files and hidden or housekeeping folders are left out, and so is any name that
    could not be selected afterwards.
    """
    directory = resolve_directory(relative_path)
    names: list[str] = []
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                name = entry.name
                if is_ignored_directory(name) or not selectable_name(name):
                    continue
                if len(join_path(relative_path, name)) > MAX_PATH_CHARS:
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if _is_link(st) or not stat.S_ISDIR(st.st_mode):
                    continue
                names.append(name)
    except (FileNotFoundError, NotADirectoryError):
        raise _not_found() from None
    except PermissionError:
        raise _unreadable() from None
    except OSError as exc:
        log.warning("media source: cannot list a folder: %s", exc)
        raise _unreadable() from None
    names.sort(key=lambda n: (n.casefold(), n))
    return names[:limit], len(names) > limit


# ── Scanning ─────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class FoundVideo:
    path: str
    size: int
    mtime_ns: int


@dataclass
class FolderScan:
    videos: list[FoundVideo] = field(default_factory=list)
    # False when the scan did not see everything: the file limit or the deadline stopped it, or
    # something in the folder could not be read. A file that is not listed is then not known to
    # be gone.
    complete: bool = True
    # A remark for the folder's owner: what the scan could not do.
    note: Optional[str] = None


def scan_folder(
    relative_path: str,
    *,
    recursive: bool,
    max_files: int,
    deadline: Optional[float] = None,
) -> FolderScan:
    """The videos a watched folder holds, in a stable order: the files of a folder, by path,
    before those of its subfolders, which are taken in name order. Raises MediaSourceError when
    the folder itself cannot be read; a subfolder that cannot is skipped and mentioned in `note`.

    Nothing is followed: links and special files are ignored, and so are hidden and
    housekeeping folders and the names `video_mime_type` refuses. `deadline` is a
    `time.monotonic()` value.
    """
    top = resolve_directory(relative_path)
    result = FolderScan()
    skipped = 0
    stack: list[tuple[str, str, int]] = [(relative_path, top, 0)]
    while stack:
        if deadline is not None and time.monotonic() > deadline:
            result.complete = False
            result.note = (
                "The scan took too long, so only part of this folder was seen. "
                "Choose a narrower folder."
            )
            break
        rel_dir, abs_dir, depth = stack.pop()
        files: list[FoundVideo] = []
        subdirs: list[str] = []
        try:
            with os.scandir(abs_dir) as entries:
                for entry in entries:
                    name = entry.name
                    if not selectable_name(name):
                        continue
                    try:
                        # An entry that cannot be a video nor, when descending, a folder is
                        # passed over without a stat call: on a network mount each is a round trip.
                        if not video_mime_type(name) and not (
                            recursive and entry.is_dir(follow_symlinks=False)
                        ):
                            continue
                        st = entry.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        # Gone since it was listed.
                        continue
                    except OSError:
                        skipped += 1
                        continue
                    if _is_link(st):
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        if recursive and depth < MAX_DEPTH and not is_ignored_directory(name):
                            subdirs.append(name)
                    elif stat.S_ISREG(st.st_mode) and video_mime_type(name):
                        path = join_path(rel_dir, name)
                        if len(path) <= MAX_PATH_CHARS and len(path.encode("utf-8")) <= MAX_PATH_BYTES:
                            files.append(FoundVideo(path, st.st_size, st.st_mtime_ns))
        except PermissionError:
            if rel_dir == relative_path:
                raise _unreadable() from None
            skipped += 1
            continue
        except (FileNotFoundError, NotADirectoryError):
            if rel_dir == relative_path:
                raise _not_found() from None
            continue
        except OSError as exc:
            if rel_dir == relative_path:
                log.warning("media source: cannot scan a folder: %s", exc)
                raise _unreadable() from None
            skipped += 1
            continue
        files.sort(key=lambda v: v.path)
        room = max_files - len(result.videos)
        result.videos.extend(files[:max(room, 0)])
        if len(files) > room:
            result.complete = False
            result.note = (
                f"More than {max_files} videos were found. Only the first ones are imported: "
                "choose a narrower folder."
            )
            break
        subdirs.sort()
        for name in reversed(subdirs):
            stack.append((join_path(rel_dir, name), os.path.join(abs_dir, name), depth + 1))
    if skipped:
        result.complete = False
        if result.note is None:
            result.note = "Some files or subfolders could not be read and were skipped."
    return result


# ── Reading a file ───────────────────────────────────────────────────────────

class SourceFile:
    """A video of the media root, opened for reading by `open_source_file`."""

    def __init__(self, fd: int, relative_path: str, st: os.stat_result):
        self._fd: Optional[int] = fd
        self.relative_path = relative_path
        self.size = st.st_size
        self.mtime_ns = st.st_mtime_ns

    def __enter__(self) -> "SourceFile":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def close(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def current_state(self) -> tuple[int, int]:
        """Size and modification time of the file as it is now, from the open file itself."""
        st = os.fstat(self._fd)
        return st.st_size, st.st_mtime_ns

    def fileno(self) -> int:
        """The descriptor of the checked file, for a child process that must read that very
        file and not a path that could be swapped meanwhile (pass it in `pass_fds`)."""
        if self._fd is None:
            raise ValueError("This file is closed.")
        return self._fd

    def read_at(self, offset: int, length: int) -> bytes:
        """Up to `length` bytes from `offset`; fewer only at the end of the file."""
        chunks: list[bytes] = []
        remaining = length
        while remaining > 0:
            if hasattr(os, "pread"):
                chunk = os.pread(self._fd, min(remaining, 8 * 1024 * 1024), offset)
            else:
                os.lseek(self._fd, offset, os.SEEK_SET)
                chunk = os.read(self._fd, min(remaining, 8 * 1024 * 1024))
            if not chunk:
                break
            chunks.append(chunk)
            offset += len(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)


def open_source_file(relative_path: str) -> SourceFile:
    """Open a file of the media root for reading, with every check of the module doc.

    Raises MediaSourceError: 404 when the file is gone, 400 for a link or an invalid path.
    """
    relative = normalize_relative_path(relative_path, allow_root=False)
    parent = resolve_directory(parent_path(relative))
    path = os.path.join(parent, base_name(relative))
    try:
        before = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        raise MediaSourceError("This file does not exist on the server.", 404, "not_found") from None
    except PermissionError:
        raise _unreadable() from None
    except OSError:
        raise _unreadable() from None
    if _is_link(before):
        raise _link()
    if not stat.S_ISREG(before.st_mode):
        raise MediaSourceError("This path is not a file.", 404, "not_a_file")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        raise MediaSourceError("This file does not exist on the server.", 404, "not_found") from None
    except PermissionError:
        raise _unreadable() from None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise _link() from None
        raise _unreadable() from None
    try:
        after = os.fstat(fd)
        same_file = (
            (not after.st_ino or not before.st_ino or after.st_ino == before.st_ino)
            and (not after.st_dev or not before.st_dev or after.st_dev == before.st_dev)
        )
        if not stat.S_ISREG(after.st_mode) or not same_file:
            raise _link()
        if not _same_path(os.path.realpath(path), path):
            raise _link()
    except BaseException:
        os.close(fd)
        raise
    return SourceFile(fd, relative, after)


# ── Fingerprint ──────────────────────────────────────────────────────────────

_EDGE_BYTES = 4 * 1024 * 1024
_SAMPLE_COUNT = 64
_SAMPLE_BYTES = 256 * 1024
_FULL_READ_LIMIT = 2 * _EDGE_BYTES + _SAMPLE_COUNT * _SAMPLE_BYTES
_READ_BLOCK = 1024 * 1024


def fingerprint(source: SourceFile, size: int) -> str:
    """A SHA-256 that tells two files of `size` bytes apart without reading all of a big one.

    A small file is hashed whole. A large one contributes its first and last 4 MiB and 64
    samples of 256 KiB spread across it, plus its size: enough that a different video, or the
    same one re-exported, does not collide, and cheap enough to take twice on a file of
    hundreds of gigabytes over a network mount.
    """
    digest = hashlib.sha256()
    digest.update(f"size={size};".encode())
    if size <= _FULL_READ_LIMIT:
        offset = 0
        while offset < size:
            block = source.read_at(offset, min(_READ_BLOCK, size - offset))
            if not block:
                break
            digest.update(block)
            offset += len(block)
        return digest.hexdigest()
    digest.update(source.read_at(0, _EDGE_BYTES))
    digest.update(source.read_at(size - _EDGE_BYTES, _EDGE_BYTES))
    span = size - 2 * _EDGE_BYTES - _SAMPLE_BYTES
    for index in range(_SAMPLE_COUNT):
        offset = _EDGE_BYTES + span * index // (_SAMPLE_COUNT - 1)
        digest.update(source.read_at(offset, _SAMPLE_BYTES))
    return digest.hexdigest()
