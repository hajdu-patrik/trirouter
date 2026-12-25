"""platforms.append_line, the locked append behind every log: parallel writers never tear, overwrite or lose a line."""
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from trirouter import platforms as P

ROOT = Path(__file__).resolve().parents[1]

WRITER = """
import sys
sys.path.insert(0, sys.argv[1])
from trirouter import platforms
tag, path, max_bytes, platforms.APPEND_LOCK_WAIT_S = sys.argv[2], sys.argv[3], int(sys.argv[5]), float(sys.argv[6])
for i in range(int(sys.argv[4])):
    platforms.append_line(path, '{"w": "%s", "i": %d, "pad": "%s"}' % (tag, i, tag * 3000), max_bytes=max_bytes)
"""


def write_concurrently(path, writers, per_writer, max_bytes=0, wait=2.0):
    procs = [subprocess.Popen([sys.executable, "-c", WRITER, str(ROOT), str(w), str(path), str(per_writer),
                               str(max_bytes), str(wait)]) for w in range(writers)]
    assert all(p.wait(timeout=120) == 0 for p in procs)
    # Linux fstat can see an unlocked append half done, so the cut-line repair adds a blank line: harmless, readers skip it
    lines = [line for line in Path(path).read_bytes().decode("utf-8").split("\n")[:-1] if line]
    return [json.loads(line) for line in lines]  # torn: no parse


def check_lines(path, writers, per_writer):
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    rows = [json.loads(line) for line in lines]  # a torn or interleaved line would not parse
    assert len(rows) == writers * per_writer
    for w in range(writers):
        assert sorted(r["i"] for r in rows if r["w"] == str(w)) == list(range(per_writer))


def test_append_line_concurrent_processes(tmp_path):
    path = tmp_path / "logs" / "shared.jsonl"
    rows = write_concurrently(path, 4, 150)
    for w in range(4):
        assert sorted(r["i"] for r in rows if r["w"] == str(w)) == list(range(150))


def test_append_line_concurrent_processes_rotating_and_without_a_lock_wait_never_tear(tmp_path):
    """No wait: most writers miss the lock. A seek-then-write append (Windows) must drop such a line, not overwrite
    the line another writer put at the same offset."""
    rows = write_concurrently(tmp_path / "busy.jsonl", 6, 150, wait=0.0)
    assert 0 < len(rows) <= 900 and len({(r["w"], r["i"]) for r in rows}) == len(rows)
    rows = write_concurrently(tmp_path / "rotating.jsonl", 6, 150, max_bytes=60_000)
    assert rows and (tmp_path / "rotating.jsonl").stat().st_size <= 60_000


def test_append_line_after_a_cut_off_last_line_starts_a_new_line(tmp_path):
    path = tmp_path / "a.jsonl"
    path.write_bytes(b'{"i": 1}\n{"i": 2, "pa')  # a writer killed mid-line
    assert P.append_line(path, '{"i": 3}') is True
    assert path.read_bytes().split(b"\n") == [b'{"i": 1}', b'{"i": 2, "pa', b'{"i": 3}', b""]


@pytest.mark.parametrize("locked", [
    pytest.param(True, id="locked"),
    pytest.param(False, id="lock-not-obtained", marks=pytest.mark.skipif(
        P.IS_WINDOWS, reason="the CRT appends there with a seek and then a write: only the lock keeps writers apart")),
])
def test_append_line_concurrent_threads(tmp_path, monkeypatch, locked):
    """Without the lock (a holder kept it past the wait) the line is still appended whole: a seek to the end plus a
    write lets two writers overwrite each other, O_APPEND puts every write at the end the file has at that moment."""
    if not locked:
        monkeypatch.setattr(P, "_lock_file", lambda f, deadline: False)
    path = tmp_path / "shared.jsonl"

    def write(tag):
        for i in range(200):
            P.append_line(path, json.dumps({"w": tag, "i": i, "pad": tag * 3000}))
    threads = [threading.Thread(target=write, args=(str(w),)) for w in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    check_lines(path, 4, 200)


def test_append_line_keeps_a_line_with_half_an_emoji(tmp_path):
    assert P.append_line(tmp_path / "a.jsonl", '{"p": "\ud83d"}') is True
    assert json.loads((tmp_path / "a.jsonl").read_text(encoding="utf-8")) == {"p": "?"}


def test_append_line_never_raises(tmp_path):
    assert P.append_line(tmp_path, "x") is False  # a folder, not a file
    assert P.append_line(tmp_path / "ok.jsonl", "line\n") is True
    assert (tmp_path / "ok.jsonl").read_text(encoding="utf-8") == "line\n"


@pytest.mark.parametrize("atomic", [True, False])
def test_append_line_past_a_held_lock_writes_only_where_appends_are_atomic_and_never_rotates(tmp_path, monkeypatch,
                                                                                              atomic):
    """POSIX O_APPEND keeps an unlocked line whole, the Windows CRT's seek-then-write does not: there the line is
    dropped. Either way the file is not rewritten next to the lock holder."""
    monkeypatch.setattr(P, "APPEND_LOCK_WAIT_S", 0.05)
    monkeypatch.setattr(P, "UNLOCKED_APPEND_IS_ATOMIC", atomic)
    path = tmp_path / "a.jsonl"
    lines = [json.dumps({"i": i, "pad": "x" * 100}) for i in range(60)]
    with open(path, "w+b") as holder:
        assert P._lock_file(holder, time.monotonic() + 1)
        try:
            t0 = time.monotonic()
            assert all(P.append_line(path, line, max_bytes=2000) is atomic for line in lines)
            assert time.monotonic() - t0 < 30
        finally:
            P._unlock_file(holder)
    assert path.read_text(encoding="utf-8").splitlines() == (lines if atomic else [])  # nothing cut
    assert P.append_line(path, lines[0], max_bytes=2000) is True  # the lock is free again: this one rotates
    kept = path.read_text(encoding="utf-8").splitlines()
    assert path.stat().st_size <= 2000 and kept[-1] == lines[0] and all(json.loads(line) for line in kept)


def test_append_line_opens_the_log_for_appending(tmp_path, monkeypatch):
    """A log is always opened with O_APPEND (the lock-less thread test above cannot run on Windows)."""
    flags = []
    real_open = os.open
    monkeypatch.setattr(os, "open", lambda p, f, *a, **k: flags.append(f) or real_open(p, f, *a, **k))
    assert P.append_line(tmp_path / "a.jsonl", "x") is True
    assert flags and all(f & os.O_APPEND for f in flags)


def test_append_line_checks_the_end_of_a_file_that_someone_else_touched(tmp_path):
    path = tmp_path / "a.jsonl"
    assert P.append_line(path, "1") and P.append_line(path, "2")
    with path.open("ab") as f:
        f.write(b"cut o")  # another process, killed mid-line
    assert P.append_line(path, "3") and path.read_bytes() == b"1\n2\ncut o\n3\n"


def test_append_line_still_rotates_a_file_it_alone_writes(tmp_path):
    path = tmp_path / "a.jsonl"
    for i in range(200):
        assert P.append_line(path, f"line {i:03}", max_bytes=500)
    lines = path.read_text(encoding="utf-8").splitlines()
    assert path.stat().st_size <= 500 and lines[-1] == "line 199" and all(len(line) == 8 for line in lines)
