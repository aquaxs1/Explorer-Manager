"""The sorting itself: what gets moved, what is left alone."""

from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import errno
import threading

import pytest

import watcher


@pytest.fixture
def src(tmp_path):
    folder = tmp_path / "downloads"
    folder.mkdir()
    return folder


@pytest.fixture
def dest(tmp_path):
    return tmp_path / "invoices"


def rule(dest, **kwargs):
    base = {"filename": "Invoice", "filetype": ".pdf", "destination": str(dest), "enabled": True}
    base.update(kwargs)
    return base


def make(folder, name, content="x"):
    path = folder / name
    path.write_text(content, encoding="utf-8")
    return path


# ------------------------------------------------------------------ matching

@pytest.mark.parametrize("name, filename, filetype, expected", [
    ("Invoice_2026.pdf", "invoice", ".pdf", True),
    ("Invoice_2026.pdf", "INVOICE", ".PDF", True),
    ("Invoice_2026.pdf", "receipt", ".pdf", False),
    ("Invoice_2026.txt", "invoice", ".pdf", False),
    ("holiday.png", "", ".png", True),
    ("holiday.png", "", "not defined", True),
])
def test_matches_rule(name, filename, filetype, expected):
    match = watcher.matches_rule(Path(name), {"filename": filename, "filetype": filetype})
    assert match is expected


@pytest.mark.parametrize("name", [
    "movie.mkv.crdownload", "setup.exe.part", "notes.tmp", "~$report.docx",
])
def test_temporary_files_are_recognised(name):
    assert watcher.is_temporary(Path(name))


def test_a_normal_file_is_not_temporary():
    assert not watcher.is_temporary(Path("Invoice_2026.pdf"))


# -------------------------------------------------------------------- moving

def test_matching_file_is_moved(src, dest):
    f = make(src, "Invoice_2026.pdf")
    assert watcher.sort_file(f, [rule(dest)], wait=False)
    assert (dest / "Invoice_2026.pdf").exists()
    assert not f.exists()


def test_missing_destination_is_created(src, dest):
    watcher.sort_file(make(src, "Invoice_2026.pdf"), [rule(dest / "deep" / "deeper")], wait=False)
    assert (dest / "deep" / "deeper" / "Invoice_2026.pdf").exists()


def test_nothing_is_overwritten(src, dest):
    dest.mkdir()
    (dest / "Invoice_2026.pdf").write_text("old", encoding="utf-8")
    watcher.sort_file(make(src, "Invoice_2026.pdf", "new"), [rule(dest)], wait=False)
    assert (dest / "Invoice_2026.pdf").read_text(encoding="utf-8") == "old"
    assert (dest / "Invoice_2026_1.pdf").read_text(encoding="utf-8") == "new"


def test_first_matching_rule_wins(src, tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    rules = [rule(first, filename=""), rule(second)]
    watcher.sort_file(make(src, "Invoice_2026.pdf"), rules, wait=False)
    assert (first / "Invoice_2026.pdf").exists()
    assert not second.exists()


def test_disabled_rule_claims_nothing(src, dest):
    assert not watcher.sort_file(make(src, "Invoice_2026.pdf"), [rule(dest, enabled=False)], wait=False)
    assert not dest.exists()


def test_unfinished_rule_claims_nothing(src, dest):
    rules = [{"filename": "", "filetype": "not defined", "destination": "-- select destination --"},
             rule(dest)]
    assert watcher.sort_file(make(src, "Invoice_2026.pdf"), rules, wait=False)
    assert (dest / "Invoice_2026.pdf").exists()


def test_half_finished_download_is_left_alone(src, dest):
    f = make(src, "Invoice_2026.pdf.crdownload")
    assert not watcher.sort_file(f, [rule(dest, filetype="not defined")], wait=False)
    assert f.exists()


def test_non_matching_file_stays(src, dest):
    f = make(src, "holiday.png")
    assert not watcher.sort_file(f, [rule(dest)], wait=False)
    assert f.exists()


def test_a_file_already_in_its_destination_is_not_moved(src):
    f = make(src, "Invoice_2026.pdf")
    assert not watcher.sort_file(f, [rule(src)], wait=False)
    assert f.exists()


# ------------------------------------------------------- waiting for the file

def test_wait_until_complete_accepts_a_finished_file(src):
    assert watcher.wait_until_complete(make(src, "done.pdf"), timeout=5, interval=0.01)


def test_wait_until_complete_gives_up_on_a_missing_file(src):
    assert not watcher.wait_until_complete(src / "gone.pdf", timeout=5, interval=0.01)


def test_a_growing_file_is_not_moved_yet(src, dest, monkeypatch):
    """The old version slept half a second and moved whatever was there."""
    f = make(src, "Invoice_big.pdf")
    monkeypatch.setattr(watcher, "STABLE_INTERVAL", 0.01)
    monkeypatch.setattr(watcher.Path, "stat", lambda self, *args, **kwargs: _growing(self))
    assert not watcher.wait_until_complete(f, timeout=0.2, interval=0.01)
    assert f.exists()


_sizes = iter(range(1, 10_000))


def _growing(path):
    class Stat:
        st_size = next(_sizes)
        st_mtime_ns = st_size
    return Stat()


# ------------------------------------------------------------ sort existing

def test_sort_existing_cleans_up_the_pile(src, dest):
    make(src, "Invoice_1.pdf")
    make(src, "Invoice_2.pdf")
    make(src, "holiday.png")
    assert watcher.sort_existing(src, [rule(dest)]) == 2
    assert sorted(p.name for p in dest.iterdir()) == ["Invoice_1.pdf", "Invoice_2.pdf"]
    assert (src / "holiday.png").exists()


def test_sort_existing_can_include_subfolders(src, dest):
    sub = src / "old"
    sub.mkdir()
    make(sub, "Invoice_3.pdf")
    assert watcher.sort_existing(src, [rule(dest)], recursive=False) == 0
    assert watcher.sort_existing(src, [rule(dest)], recursive=True) == 1
    assert (dest / "Invoice_3.pdf").exists()


def test_sort_existing_on_a_missing_folder_is_harmless(tmp_path, dest):
    assert watcher.sort_existing(tmp_path / "nope", [rule(dest)]) == 0


# ---------------------------------------------------------- regressions

def test_concurrent_sources_never_overwrite(src, dest, tmp_path, monkeypatch):
    other = tmp_path / "other"
    other.mkdir()
    first = make(src, "Invoice_2026.pdf", "first")
    second = make(other, "Invoice_2026.pdf", "second")
    barrier = threading.Barrier(2)
    real_unique = watcher.unique_target

    def simultaneous_target(folder, path):
        target = real_unique(folder, path)
        if target.name == "Invoice_2026.pdf":
            barrier.wait(timeout=5)
        return target

    monkeypatch.setattr(watcher, "unique_target", simultaneous_target)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda p: watcher.move_file(p, dest), [first, second]))
    assert results == [True, True]
    assert not first.exists() and not second.exists()
    assert sorted(p.read_text() for p in dest.iterdir()) == ["first", "second"]


def test_cross_volume_move_keeps_both_files(src, dest, monkeypatch):
    first = make(src, "Invoice_2026.pdf", "first")
    dest.mkdir()
    make(dest, "Invoice_2026.pdf", "existing")
    real_publish = watcher._publish_no_replace

    def cross_device(source, target):
        if source == first:
            raise OSError(errno.EXDEV, "cross-device move")
        return real_publish(source, target)

    monkeypatch.setattr(watcher, "_publish_no_replace", cross_device)
    assert watcher.move_file(first, dest)
    assert not first.exists()
    assert sorted(p.read_text() for p in dest.iterdir()) == ["existing", "first"]
    assert not list(dest.glob("*.tmp"))


def test_first_rule_already_satisfied_stops_sort(src, dest):
    f = make(src, "Invoice_2026.pdf")
    assert not watcher.sort_file(f, [rule(src), rule(dest)], wait=False)
    assert f.exists() and not dest.exists()


def test_pause_in_writes_does_not_count_as_completion(src, monkeypatch):
    f = make(src, "slow.pdf")
    sizes = iter([1] * 5 + [2] * 5 + [3] * 30)
    observed = []

    def paused_stat(path, *args, **kwargs):
        class Stat:
            st_size = next(sizes)
            st_mtime_ns = st_size
        observed.append(Stat.st_size)
        return Stat()

    with monkeypatch.context() as m:
        m.setattr(watcher.Path, "stat", paused_stat)
        assert watcher.wait_until_complete(f, timeout=1, interval=.01)
    assert observed[-1] == 3


def test_wait_checks_open_writer_even_when_size_stable(src, monkeypatch):
    f = make(src, "locked.pdf")
    attempts = []

    def writer_check(path):
        attempts.append(path)
        return False

    monkeypatch.setattr(watcher, "_writer_is_closed", writer_check)
    assert not watcher.wait_until_complete(f, timeout=.25, interval=.01)
    assert len(attempts) >= 1
    assert f.exists()


def test_manual_sort_waits_for_incomplete_file(src, dest, monkeypatch):
    f = make(src, "Invoice_2026.pdf")
    observed = []

    def not_finished(path):
        observed.append(path)
        return False

    monkeypatch.setattr(watcher, "wait_until_complete", not_finished)
    assert watcher.sort_existing(src, [rule(dest)]) == 0
    assert observed == [f]
    assert f.exists() and not dest.exists()
