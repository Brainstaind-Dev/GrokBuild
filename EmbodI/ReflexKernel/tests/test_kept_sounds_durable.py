"""Durable publish of mind-chosen kept sounds. Offline only, no sleeps."""
from __future__ import annotations

import errno
import os
import stat
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import reflexkernel.perception.ics43434_adapter as ics
from reflexkernel.perception import kept_sounds as ks
from reflexkernel.perception.live_auditory_path import LiveAuditoryPath
from SensoryCortex import heard
from SensoryCortex.integration import reset_auditory_recall

SR = 48000


def frames(hops, amp=0.4):
    t = np.arange(hops * 2400) / SR
    x = ics.pack_s32_24in32(amp * np.sin(2 * np.pi * 440 * t + 0.2)) | (1 << 8)
    return np.stack([x, x], axis=1)


@pytest.fixture
def ears():
    reset_auditory_recall()
    heard.reset_heard_state()
    path = LiveAuditoryPath(bus=ics.FakeI2SPCMBus(frames(40)))
    assert path.start().state == "listening"
    path._stop.set()
    path._thread.join(timeout=5)
    for _ in range(15):
        path.adapter.step()
    try:
        yield path
    finally:
        path.stop()
        heard.reset_heard_state()


def contents(d):
    return {p.name: p.read_bytes() for p in d.iterdir()}


def payload(d):
    return [
        (d / "sound.wav", b"wave data"),
        (d / "sound.wav.sha256", b"checksum data"),
        (d / "sound.json", b'{"id": "sound"}'),
    ]


class SimulatedPowerCut(BaseException):
    pass


class FileWrapper:
    def __init__(self, fp, on_write=None):
        self.fp = fp
        self.on_write = on_write

    def __enter__(self):
        self.fp.__enter__()
        return self

    def __exit__(self, *args):
        return self.fp.__exit__(*args)

    def __getattr__(self, name):
        return getattr(self.fp, name)

    def write(self, data):
        if self.on_write is not None:
            return self.on_write(self.fp, data)
        return self.fp.write(data)


def patch_publish(monkeypatch, hook):
    """Hook both the old and new way of publishing a file."""
    for name in ("replace", "link"):
        real = getattr(os, name)

        def wrapped(src, dst, *args, _real=real, **kwargs):
            hook(Path(src), Path(dst))
            return _real(src, dst, *args, **kwargs)

        monkeypatch.setattr(os, name, wrapped)


def test_crash_before_publish_leaves_no_empty_final(ears, tmp_path, monkeypatch):
    observed = []

    def crash(src, dst):
        observed.append(contents(tmp_path))
        raise SimulatedPowerCut("simulated power cut before publish")

    patch_publish(monkeypatch, crash)
    # A power cut runs no cleanup; leave the disk exactly as it was at the crash.
    monkeypatch.setattr(Path, "unlink", lambda self, missing_ok=False: None)
    with pytest.raises(SimulatedPowerCut):
        ks.keep_sound(keep_dir=tmp_path)
    monkeypatch.undo()

    assert observed
    finals = {name: data for name, data in contents(tmp_path).items() if not name.endswith(".tmp")}
    assert finals == {}, f"final names present before first publish: { {k: len(v) for k, v in finals.items()} }"


def test_every_visible_final_is_complete_during_publish(ears, tmp_path, monkeypatch):
    states = []

    def record():
        for p in tmp_path.iterdir():
            if not p.name.endswith(".tmp"):
                states.append((p.name, p.stat().st_size))

    real_open = open

    def tracking_open(file, mode="r", *args, **kwargs):
        record()
        fp = real_open(file, mode, *args, **kwargs)
        record()
        return fp

    monkeypatch.setattr("builtins.open", tracking_open)
    patch_publish(monkeypatch, lambda src, dst: record())
    res = ks.keep_sound(keep_dir=tmp_path)
    monkeypatch.undo()
    assert res["ok"] is True
    assert [s for s in states if s[1] == 0] == []


def test_non_oserror_mid_write_leaves_nothing_and_reraises(ears, tmp_path, monkeypatch):
    unrelated = tmp_path / "unrelated.txt"
    unrelated.write_bytes(b"keep me")
    real_open = open
    writes = []

    def interrupt(fp, data):
        writes.append(fp.name)
        if len(writes) == 2:
            fp.write(data[:1])
            fp.flush()
            raise KeyboardInterrupt("simulated interrupt mid-write")
        return fp.write(data)

    def wrapped_open(file, mode="r", *args, **kwargs):
        fp = real_open(file, mode, *args, **kwargs)
        if "w" in mode or "x" in mode:
            return FileWrapper(fp, interrupt)
        return fp

    monkeypatch.setattr("builtins.open", wrapped_open)
    with pytest.raises(KeyboardInterrupt, match="simulated interrupt mid-write"):
        ks.keep_sound(keep_dir=tmp_path)
    monkeypatch.undo()
    assert len(writes) == 2
    assert contents(tmp_path) == {"unrelated.txt": b"keep me"}
    assert not ks._KEEP_LOCK.locked()


def test_interrupt_after_partial_publish_removes_owned_files(tmp_path, monkeypatch):
    def interrupt(src, dst):
        if dst.name == "sound.json":
            raise KeyboardInterrupt("simulated interrupt after partial publish")

    patch_publish(monkeypatch, interrupt)
    with pytest.raises(KeyboardInterrupt):
        ks._write_kept_files(payload(tmp_path))
    monkeypatch.undo()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("existing_name", ["sound.wav", "sound.wav.sha256", "sound.json"])
def test_collision_never_overwrites(tmp_path, existing_name):
    existing = tmp_path / existing_name
    existing.write_bytes(b"original")
    with pytest.raises(FileExistsError):
        ks._write_kept_files(payload(tmp_path))
    assert contents(tmp_path) == {existing_name: b"original"}


def test_collision_before_publish_never_overwrites(ears, tmp_path, monkeypatch):
    foreign = {}

    def collide(src, dst):
        if dst.name.endswith(".json") and not foreign:
            # Another writer takes the name immediately before publication.
            if dst.exists():
                # The old publisher reserved this name with an empty placeholder.
                dst.unlink()
            with open(dst, "xb") as fp:
                fp.write(b"another writer's file")
            foreign[dst.name] = b"another writer's file"

    patch_publish(monkeypatch, collide)
    res = ks.keep_sound(note="new", keep_dir=tmp_path)
    monkeypatch.undo()
    assert foreign
    assert res["ok"] is False
    assert contents(tmp_path) == foreign


def test_unpaired_surrogate_note_is_refused_without_files(ears, tmp_path):
    target = tmp_path / "kept"
    res = ks.keep_sound(note="bad \ud800 note", keep_dir=target)
    assert res["ok"] is False
    assert "note" in res["error"]
    assert not target.exists()

    existing = ks.keep_sound(note="valid \U0001f426", keep_dir=target)
    assert existing["ok"] is True
    before = contents(target)
    res = ks.keep_sound(note="bad \udfff note", keep_dir=target)
    assert res["ok"] is False
    assert contents(target) == before


def test_files_are_synced_before_publish_and_directory_after(ears, tmp_path, monkeypatch):
    events = []
    links = []
    real_fsync = os.fsync
    real_link = os.link
    flushed = set()
    real_open = open

    class FlushTracking(FileWrapper):
        def flush(self):
            self.fp.flush()
            flushed.add(Path(self.fp.name))
            return None

    def tracking_open(file, mode="r", *args, **kwargs):
        fp = real_open(file, mode, *args, **kwargs)
        if "w" in mode or "x" in mode:
            return FlushTracking(fp)
        return fp

    def fsync(fd):
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode):
            assert os.path.samestat(st, tmp_path.stat())
            events.append(("sync-dir", sorted(p.name for p in tmp_path.iterdir())))
        else:
            paths = [p for p in tmp_path.iterdir() if os.path.samestat(st, p.stat())]
            assert len(paths) == 1
            p = paths[0]
            assert p in flushed
            assert p.stat().st_size > 0
            events.append(("sync-file", p, p.read_bytes()))
        return real_fsync(fd)

    def link(src, dst, *args, **kwargs):
        src, dst = Path(src), Path(dst)
        assert src.parent == dst.parent == tmp_path
        assert ("sync-file", src, src.read_bytes()) in events
        assert not dst.exists()
        events.append(("link", dst.name))
        links.append((src, dst, len(events) - 1))
        return real_link(src, dst, *args, **kwargs)

    monkeypatch.setattr("builtins.open", tracking_open)
    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "link", link)
    res = ks.keep_sound(keep_dir=tmp_path)
    monkeypatch.undo()

    assert res["ok"] is True
    wav = Path(res["kept"]["clip"]["path"])
    final_names = [wav.name, wav.name + ".sha256", wav.with_suffix(".json").name]
    assert [e[1] for e in events if e[0] == "link"] == final_names
    if os.name == "nt":
        for src, dst, link_index in links:
            assert ("sync-file", src, dst.read_bytes()) in events[:link_index]
        assert [e for e in events if e[0] == "sync-dir"] == []
        assert events[-1] == ("link", final_names[-1])
    else:
        assert events[-1] == ("sync-dir", sorted(final_names))
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(final_names)


def test_file_sync_failure_publishes_nothing_and_cleans_up(ears, tmp_path, monkeypatch):
    def fail(fd):
        raise OSError(errno.EIO, "simulated sync failure")

    monkeypatch.setattr(os, "fsync", fail)
    res = ks.keep_sound(keep_dir=tmp_path)
    monkeypatch.undo()
    assert res["ok"] is False
    assert "simulated sync failure" in res["error"]
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(os.name == "nt", reason="No directory fsync on nt (Windows)")
@pytest.mark.parametrize("code", sorted({errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP}))
def test_unsupported_directory_sync_does_not_fail_keep(ears, tmp_path, monkeypatch, code):
    real_fsync = os.fsync
    directory_fds = []

    def fsync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            directory_fds.append(fd)
            raise OSError(code, "directory sync unsupported")
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    res = ks.keep_sound(keep_dir=tmp_path)
    monkeypatch.undo()
    assert res["ok"] is True
    assert len(list(tmp_path.iterdir())) == 3
    assert directory_fds
    for fd in directory_fds:
        with pytest.raises(OSError):
            os.fstat(fd)


@pytest.mark.skipif(os.name != "nt", reason="Checks the Windows path, which skips directory fsync")
def test_windows_keep_succeeds_without_attempting_directory_sync(ears, tmp_path, monkeypatch):
    real_fsync = os.fsync
    real_open = os.open
    file_syncs = []
    directory_attempts = []

    def fsync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            directory_attempts.append(("fsync", fd))
        else:
            file_syncs.append(fd)
        return real_fsync(fd)

    def open_path(path, flags, *args, **kwargs):
        if not isinstance(path, int) and Path(path) == tmp_path:
            directory_attempts.append(("open", path))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "open", open_path)
    res = ks.keep_sound(keep_dir=tmp_path)
    monkeypatch.undo()

    assert res["ok"] is True
    assert directory_attempts == []
    assert len(file_syncs) == 3
    wav = Path(res["kept"]["clip"]["path"])
    final_names = [wav.name, wav.name + ".sha256", wav.with_suffix(".json").name]
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(final_names)
    assert all(p.stat().st_size > 0 for p in tmp_path.iterdir())
