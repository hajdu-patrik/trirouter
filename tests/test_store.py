"""The lock file and the JSON map store behind the hook state: a hook never waits past LOCK_WAIT_S nor rewrites the
shared file without the lock, and never two holders have it."""
import errno
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from trirouter import queue_state, store


@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setattr(store, "LOCK_WAIT_S", 0.1)


def _age(path):
    old = time.time() - 3600
    os.utime(path, (old, old))


def test_a_lock_belongs_to_one_holder_until_it_is_released(tmp_path):
    path = tmp_path / "x.lock"
    first, second = store.FileLock(path), store.FileLock(path)
    assert first.acquire() and first.held and not second.acquire() and not second.held
    _age(path)
    assert not second.acquire()  # a holder that hangs or slept with the computer still holds it
    first.release()
    assert not first.held and second.acquire()
    first.release()  # released twice: the new holder keeps it
    assert not first.acquire()
    second.release()
    assert first.acquire()
    first.release()


def test_a_slow_holder_that_releases_never_lets_two_others_in(tmp_path):
    """Three holders (issue 23): A looks dead, B waits, A releases, C arrives in the middle of it."""
    path = tmp_path / "x.lock"
    a, b, c = (store.FileLock(path) for _ in range(3))
    assert a.acquire()
    _age(path)
    b.acquire()
    a.release()
    c.acquire()
    assert [b.held or b.acquire(), c.held].count(True) == 1


WORKER = """
import os, sys, time
from trirouter import store
path, inside, rounds = sys.argv[1], sys.argv[2], int(sys.argv[3])
lock = store.Store("x").lock(store.Path(path))
lock.wait_s = 60
clashes = 0
for _ in range(rounds):
    with lock:
        assert lock.held
        os.utime(path, (1, 1))  # every holder looks dead to the others
        try:
            os.close(os.open(inside, os.O_CREAT | os.O_EXCL))
        except FileExistsError:
            clashes += 1
            continue
        time.sleep(0.001)
        os.unlink(inside)
print(clashes)
"""


def test_three_processes_are_never_inside_at_the_same_time(tmp_path):
    argv = [sys.executable, "-c", WORKER, str(tmp_path / "x.lock"), str(tmp_path / "inside"), "100"]
    workers = [subprocess.Popen(argv, cwd=store.P.REPO, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(3)]
    results = [w.communicate(timeout=120) for w in workers]
    assert [(out.strip(), err) for out, err in results] == [("0", "")] * 3


def test_the_lock_of_a_killed_process_is_free_at_once(tmp_path):
    path = tmp_path / "x.lock"
    code = ("import sys, time; from trirouter import store; lock = store.FileLock(sys.argv[1]); "
            "print(lock.acquire(), flush=True); time.sleep(60)")
    holder = subprocess.Popen([sys.executable, "-c", code, str(path)], cwd=store.P.REPO, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "True" and not store.FileLock(path).acquire()
    finally:
        holder.kill()
        holder.communicate()
    lock = store.FileLock(path)
    assert lock.acquire(wait_s=5)
    lock.release()


@pytest.mark.skipif(store.P.IS_WINDOWS, reason="a file system without locks is a POSIX matter")
def test_a_file_system_without_locks_keeps_the_state_and_is_not_waited_for(tmp_path, monkeypatch):
    import fcntl

    def unsupported(*_args):
        raise OSError(errno.ENOLCK, "no locks available")
    monkeypatch.setattr(fcntl, "flock", unsupported)
    t0 = time.monotonic()
    notes = store.Store("notes")
    notes.put(tmp_path, "a", {"n": 1})
    assert notes.get(tmp_path, "a")["n"] == 1 and time.monotonic() - t0 < 1


def test_a_file_that_cannot_be_read_now_is_not_overwritten(tmp_path, monkeypatch):
    """A virus scanner can hold the file for a moment: the other sessions' entries must survive it."""
    notes = store.Store("notes")
    notes.put(tmp_path, "a", {"n": 1})
    real = Path.read_text

    def held(path, *a, **k):
        if path.name == "notes.json":
            raise PermissionError(13, "in use")
        return real(path, *a, **k)
    monkeypatch.setattr(Path, "read_text", held)
    monkeypatch.setattr(store.P, "IS_WINDOWS", False)  # never answered from this process's own last write
    notes.put(tmp_path, "b", {"n": 2})
    notes.pop(tmp_path, "a")
    assert notes.get(tmp_path, "a") is None and notes.update(tmp_path, "c", lambda e: "ran", missing={})[0] == "ran"
    monkeypatch.setattr(Path, "read_text", real)
    assert notes.get(tmp_path, "a")["n"] == 1


def test_a_folder_that_cannot_be_written_is_no_lock_and_no_error(tmp_path):
    (tmp_path / "file").write_text("x", encoding="utf-8")
    with store.FileLock(tmp_path / "file" / "x.lock", wait_s=5) as lock:
        assert not lock.held


def test_the_context_manager_proceeds_without_the_lock_and_says_so(tmp_path, quick):
    path = tmp_path / "x.lock"
    holder = store.FileLock(path)
    assert holder.acquire()
    t0 = time.monotonic()
    with store.FileLock(path, wait_s=store.LOCK_WAIT_S) as lock:
        assert not lock.held and time.monotonic() - t0 < 2
    assert not store.FileLock(path).acquire()  # leaving without the lock did not release the holder's
    holder.release()
    with store.FileLock(path, wait_s=store.LOCK_WAIT_S) as lock:
        assert lock.held
    assert not lock.held


def test_without_the_lock_the_store_file_is_never_rewritten(tmp_path, quick):
    s = store.Store("s", ttl=60)
    s.put(tmp_path, "a", {"n": 1})
    before = s.path(tmp_path).read_text(encoding="utf-8")
    holder = s.lock(s.path(tmp_path))
    assert holder.acquire()
    s.put(tmp_path, "b", {"n": 2})
    s.pop(tmp_path, "a")
    assert s.update(tmp_path, "a", lambda e: e.update(n=e["n"] + 1) or e["n"]) == (2, {**json.loads(before)["a"], "n": 2})
    assert s.update(tmp_path, "c", lambda e: e["n"], missing={"n": 9}) == (9, {"n": 9, "ts": pytest.approx(time.time(), abs=5)})
    assert s.path(tmp_path).read_text(encoding="utf-8") == before  # the read-only fallback changed nothing on disk
    inflight = queue_state.INFLIGHT.lock(queue_state.INFLIGHT.path(tmp_path))
    assert inflight.acquire()
    info = queue_state.on_submit(tmp_path, "claude", "sid", str(tmp_path), "work")
    assert info == {"ahead": [], "others": []} and not queue_state.INFLIGHT.path(tmp_path).exists()
    inflight.release()
    holder.release()
    s.put(tmp_path, "b", {"n": 2})
    assert s.get(tmp_path, "b")["n"] == 2  # with the lock free the next write lands


def test_update_creates_a_missing_entry_in_the_same_locked_step(tmp_path):
    s = store.Store("counter", ttl=60)
    assert s.update(tmp_path, "k", lambda e: e["n"]) == (None, None)
    assert s.update(tmp_path, "k", lambda e: e.update(n=e["n"] + 1) or e["n"], missing={"n": 0})[0] == 1
    assert s.update(tmp_path, "k", lambda e: e.update(n=e["n"] + 1) or e["n"], missing={"n": 0})[0] == 2
    assert s.get(tmp_path, "k")["n"] == 2
    data = json.loads(s.path(tmp_path).read_text(encoding="utf-8"))
    data["k"]["ts"] -= 120  # expired: starts over from `missing`
    s.path(tmp_path).write_text(json.dumps(data), encoding="utf-8")
    assert s.update(tmp_path, "k", lambda e: e["n"], missing={"n": 0}) == (0, {"n": 0, "ts": pytest.approx(time.time(), abs=5)})


def test_concurrent_updates_are_all_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "LOCK_WAIT_S", 30.0)
    s = store.Store("counter")

    def bump():
        for _ in range(5):
            s.update(tmp_path, "k", lambda e: e.update(n=e["n"] + 1), missing={"n": 0})
    threads = [threading.Thread(target=bump) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert s.get(tmp_path, "k")["n"] == 40


def test_load_skips_its_own_last_write_but_sees_every_foreign_one(tmp_path, monkeypatch):
    """The daemon serves all sessions while command hooks of other processes write the same file."""
    monkeypatch.setattr(store.P, "IS_WINDOWS", True)
    monkeypatch.setattr(store, "SAME_TICK_S", -60)
    path, reads, real = tmp_path / "s.json", [], Path.read_text
    monkeypatch.setattr(Path, "read_text", lambda *a, **k: reads.append(1) or real(*a, **k))
    store.save(path, {"n": [1]})
    mine = store.load(path)
    assert mine == {"n": [1]} and not reads
    mine["n"].append("a caller's own change")
    assert store.load(path) == {"n": [1]}
    store.P.atomic_write(path, '{"n": [2]}')  # as another process does it: a new file under the same name, same size
    assert store.load(path) == {"n": [2]} and reads
    path.unlink()
    assert store.load(path) == {}


def test_load_reads_a_file_that_was_written_a_moment_ago(tmp_path):
    """A write in place, as long as the one before it and in the same clock tick, leaves the same identity."""
    path = tmp_path / "s.json"
    store.save(path, {"n": 1})
    st = path.stat()
    path.write_text('{"n": 2}', encoding="utf-8")
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert store.load(path) == {"n": 2}
