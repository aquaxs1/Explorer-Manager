"""
watcher.py - the background half of Explorer Manager.

Watches folders and moves new files where the rules say they belong. Also used
for "Sort existing files", which applies the same rules to what is already
lying in a source folder.

Requires: pip install watchdog
"""

import ctypes
import errno
import logging
import os
import shutil
import tempfile
import time
from pathlib import Path

from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

from settings import active_rules

log = logging.getLogger(__name__)

# Half-finished downloads and the temp files editors leave behind. Moving one
# of these breaks the program that is still writing it.
IGNORED_SUFFIXES = {
    ".crdownload", ".part", ".partial", ".download", ".opdownload",
    ".tmp", ".temp", ".!ut", ".aria2",
}
IGNORED_PREFIXES = ("~$", ".~")

# How long to wait for a file to stop growing before giving up on it.
STABLE_TIMEOUT = 120.0
STABLE_INTERVAL = 0.5
STABLE_READINGS = 10  # five seconds at the default sampling interval


def is_temporary(filepath: Path) -> bool:
    """True for browser part-files and editor scratch files."""
    return (filepath.suffix.lower() in IGNORED_SUFFIXES
            or filepath.name.startswith(IGNORED_PREFIXES))


def _writer_is_closed(filepath: Path) -> bool:
    """Detect an open writer on Windows even during a long pause in writes.

    A read handle with no write sharing cannot be opened while another process
    has a write handle. On other platforms this is just a best-effort stat
    stability check: there is no portable way to detect every open writer.
    """
    if os.name != "nt":
        return True
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                            wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                            wintypes.HANDLE]
    create_file.restype = wintypes.HANDLE
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL
    handle = create_file(str(filepath), 0x80000000, 0x1 | 0x4, None, 3,
                         0x80, None)  # GENERIC_READ, share READ/DELETE, OPEN_EXISTING
    if handle == ctypes.c_void_p(-1).value:
        return False
    close_handle(handle)
    return True


def wait_until_complete(filepath: Path, timeout: float = STABLE_TIMEOUT,
                        interval: float = STABLE_INTERVAL) -> bool:
    """Wait until the file has stopped growing.

    A 12 GB download needs minutes, not the half second the old version waited,
    and moving it early leaves the browser writing into thin air. Returns False
    if the file disappeared or never settled within the timeout.
    """
    deadline = time.monotonic() + timeout
    last_signature = None
    stable = 0
    while time.monotonic() < deadline:
        try:
            info = filepath.stat()
            signature = (info.st_size, info.st_mtime_ns)
        except FileNotFoundError:
            return False
        except OSError:
            signature = None
        if signature is not None and signature == last_signature:
            stable += 1
            if stable >= STABLE_READINGS and _writer_is_closed(filepath):
                return True
        else:
            stable = 0
        last_signature = signature
        time.sleep(interval)
    log.warning("Gave up waiting for %s to finish writing", filepath.name)
    return False


def matches_rule(filepath: Path, rule: dict) -> bool:
    """Return True if the file matches the rule."""
    filename_filter = rule.get("filename", "").strip().lower()
    filetype_filter = rule.get("filetype", "not defined").strip().lower()

    # Filename filter (empty matches everything)
    if filename_filter and filename_filter not in filepath.name.lower():
        return False

    # File extension filter
    if filetype_filter != "not defined":
        if filepath.suffix.lower() != filetype_filter:
            return False

    return True


def unique_target(dest: Path, filepath: Path) -> Path:
    """Find a candidate; the actual move still checks collisions atomically."""
    target = dest / filepath.name
    counter = 1
    while target.exists() or target.is_symlink():
        target = dest / f"{filepath.stem}_{counter}{filepath.suffix}"
        counter += 1
    return target


def _publish_no_replace(source: Path, target: Path) -> None:
    """Publish a complete file at an unused path without overwriting a rival.

    Windows rename refuses an existing target. POSIX rename would replace it,
    so use an atomic hard link instead, then unlink the old name separately.
    """
    if os.name == "nt":
        os.rename(source, target)
    else:
        os.link(source, target, follow_symlinks=False)


def _copy_and_publish(filepath: Path, target: Path) -> None:
    """Stage a cross-filesystem copy so no incomplete file is published."""
    # The watcher ignores .tmp files, including its own staging files.
    fd, temp = tempfile.mkstemp(prefix=".explorer-", suffix=".tmp",
                                dir=target.parent)
    os.close(fd)
    stage = Path(temp)
    try:
        # Keep links as links (and never delete the file they point at).
        if filepath.is_symlink():
            stage.unlink()
            shutil.copy2(filepath, stage, follow_symlinks=False)
        else:
            shutil.copyfile(filepath, stage, follow_symlinks=False)
            # Windows requires a writable handle for flushing file buffers.
            with stage.open("r+b") as file:
                os.fsync(file.fileno())
            shutil.copystat(filepath, stage, follow_symlinks=False)
        _publish_no_replace(stage, target)
    finally:
        stage.unlink(missing_ok=True)
    filepath.unlink()


def move_file(filepath: Path, dest: Path) -> bool:
    """Move one file without ever replacing an existing destination file."""
    try:
        dest.mkdir(parents=True, exist_ok=True)
        while True:
            target = unique_target(dest, filepath)
            try:
                try:
                    _publish_no_replace(filepath, target)
                except OSError as error:
                    if isinstance(error, FileExistsError):
                        raise
                    if (error.errno != errno.EXDEV
                            and getattr(error, "winerror", None) != 17):
                        raise
                    _copy_and_publish(filepath, target)
                else:
                    if os.name != "nt":
                        filepath.unlink()
            except FileExistsError:
                # A concurrent watcher (or another program) won this name.
                # Ask for the next unused name and retry the atomic operation.
                continue
            log.info("Moved: %s -> %s", filepath.name, target.parent)
            return True
    except (OSError, shutil.Error) as error:
        log.error("Could not move %s: %s", filepath.name, error)
        return False

def sort_file(filepath: Path, rules: list, wait: bool = True) -> bool:
    """Move a file to the destination of the first rule it matches.

    Returns True if the file was moved. Disabled and unfinished rules are
    ignored, so only rules the user actually switched on can claim a file.
    """
    filepath = Path(filepath)
    if is_temporary(filepath):
        log.debug("Ignoring temporary file: %s", filepath.name)
        return False

    usable = active_rules(rules)
    if not usable:
        return False

    for rule in usable:
        if not matches_rule(filepath, rule):
            continue
        dest = Path(rule["destination"])
        try:
            same_folder = dest.resolve() == filepath.parent.resolve()
        except OSError:
            same_folder = False
        if same_folder:
            return False  # first matching rule already satisfied

        if wait and not wait_until_complete(filepath):
            return False
        if not filepath.exists():
            return False  # already moved by something else
        return move_file(filepath, dest)  # first matching rule wins
    return False


def sort_existing(folder, rules: list, recursive: bool = False) -> int:
    """Apply the rules to the files already lying in a folder.

    The watcher only ever sees new arrivals; this is how the pile that was
    there before gets cleaned up. Returns the number of files moved.
    """
    folder = Path(folder)
    if not folder.exists():
        log.error("Source folder does not exist: %s", folder)
        return 0

    usable = active_rules(rules)
    if not usable:
        return 0

    paths = sorted(folder.rglob("*") if recursive else folder.glob("*"))
    moved = 0
    for path in paths:
        if path.is_dir():
            continue
        if sort_file(path, usable, wait=True):
            moved += 1
    log.info("Sorted %s existing file(s) in %s", moved, folder)
    return moved


class SorterHandler(FileSystemEventHandler):
    def __init__(self, rules: list):
        super().__init__()
        self.rules = rules

    def on_created(self, event):
        if event.is_directory:
            return
        filepath = Path(event.src_path)
        if is_temporary(filepath):
            return
        log.info("New file detected: %s", filepath.name)
        sort_file(filepath, self.rules)

    def on_moved(self, event):
        """Also react to drag & drop and renames, not just new files.

        A finished download is renamed from .crdownload to its real name, so
        this is where most browser downloads actually arrive.
        """
        if event.is_directory:
            return
        filepath = Path(event.dest_path)
        if is_temporary(filepath):
            return
        log.info("File moved in: %s", filepath.name)
        sort_file(filepath, self.rules)


def start_watcher(watch_folder: str, rules: list, stop_event, recursive: bool = False):
    """Start watching a folder. Runs until stop_event is set."""
    folder = Path(watch_folder)
    if not folder.exists():
        log.error("Watched folder does not exist: %s", folder)
        return

    handler = SorterHandler(rules)
    observer = Observer()
    observer.schedule(handler, str(folder), recursive=recursive)
    observer.start()
    log.info("Watching: %s%s", folder, " (with subfolders)" if recursive else "")

    try:
        while not stop_event.is_set():
            time.sleep(0.5)
    finally:
        observer.stop()
        observer.join()
        log.info("Stopped watching: %s", folder)


def stop_watcher(stop_event):
    """Stop the running watcher."""
    stop_event.set()
