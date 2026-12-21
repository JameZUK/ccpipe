"""The defects the review of 2026-12-21 found in archive.py, each first
reproduced, now the other way round."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from ccpipe import archive, lifecycle, tmux
from ccpipe.paths import claude_project_dir
from ccpipe.routes import fs as fs_routes

from .test_archive import _age, _archive, _restore, estate, world  # noqa: F401


async def _done(job, every=0.05):
    while job.active:
        await asyncio.sleep(every)
    return job


# ── an archive that is still needed is never overwritten or cleaned up ──

def test_a_new_project_under_an_old_name_gets_its_own_place(world):
    proj, _, _ = world
    before = archive.scan(str(proj)).digest
    _archive(proj)
    old = proj.with_name("demo app old")
    os.rename(proj, old)
    proj.mkdir()
    (proj / "new.txt").write_text("a different project\n")
    _archive(proj)
    a, b = (archive.place_of(archive.read_manifest(p)) for p in (old, proj))
    assert a != b and a.name == archive.slot(str(proj)) and b.name.startswith(a.name + "-")
    _restore(old)
    _restore(proj)
    assert archive.scan(str(old)).digest == before and (proj / "new.txt").read_text() == "a different project\n"


def test_an_occupied_place_nobody_known_points_at_is_left_alone_too(world):
    proj, _, _ = world
    _archive(proj)
    elsewhere = proj.parent.parent / "somewhere else"          # not next to any session's folder
    shutil.move(proj, elsewhere)
    proj.mkdir()
    (proj / "new.txt").write_text("x\n")
    _archive(proj)
    _restore(elsewhere)
    assert (elsewhere / "README.md").read_text() == "hello\n"


def test_restoring_a_copy_of_the_stub_keeps_the_archive_for_the_original(world, monkeypatch):
    proj, _, _ = world
    monkeypatch.setattr(archive, "known_paths", lambda: [str(proj)])
    _archive(proj)
    place = archive.place_of(archive.read_manifest(proj))
    copy = proj.with_name("demo copy")
    shutil.copytree(proj, copy)
    _restore(copy)
    assert (copy / "README.md").exists()
    assert json.loads((place / "manifest.json").read_text())["state"] == "archived"
    # Even if it says restored, long ago: an archived folder still points at it.
    m = json.loads((place / "manifest.json").read_text())
    m.update(state="restored", restored_at=int(time.time()) - 400 * 86400)
    (place / "manifest.json").write_text(json.dumps(m))
    archive.cleanup()
    assert place.exists()
    _restore(proj)                                             # the last one that needed it
    assert (proj / "README.md").exists()
    m = json.loads((place / "manifest.json").read_text())
    assert m["state"] == "restored"
    m["restored_at"] -= 400 * 86400
    (place / "manifest.json").write_text(json.dumps(m))
    archive.cleanup()
    assert not place.exists()


@pytest.mark.parametrize("claim", ["finishing", "archived"])
def test_a_planted_manifest_does_nothing_to_another_projects_archive(world, claim):
    proj, _, _ = world
    _archive(proj)
    real = archive.read_manifest(proj)
    evil = proj.with_name("cloned")
    evil.mkdir()
    m = {**real, "state": claim, "restore_tmp": "../" + archive.RESTORE_TMP + "x"}
    m["archive"] = {**real["archive"], "project": {**real["archive"]["project"], "sha256": "0" * 64}}
    (evil / archive.MANIFEST).write_text(json.dumps(m))
    outside = proj.parent / (archive.RESTORE_TMP + "x")
    outside.mkdir()
    (outside / "keep").write_text("x")
    try:
        archive._do_restore(archive.Job(path=str(evil), kind="restore"))
    except archive.ArchiveError as exc:
        assert "hash" in str(exc)
    assert (outside / "keep").exists()
    there = json.loads((archive.place_of(real) / "manifest.json").read_text())
    assert there["state"] == "archived"
    # And one that isn't a manifest at all is no manifest.
    (evil / archive.MANIFEST).write_text(json.dumps({"format": 1, "state": "archived", "archive": {}, "content": {}}))
    assert archive.read_manifest(evil) is None


# ── conversations ───────────────────────────────────────────────────────

def test_a_transcript_folder_shared_with_another_project_stays(world):
    proj, _, _ = world
    a, b = proj.with_name("my-app"), proj.with_name("my_app")
    for p in (a, b):
        p.mkdir()
        (p / "f").write_text("x")
    d = claude_project_dir(str(b))
    assert claude_project_dir(str(a)) == d
    d.mkdir(parents=True)
    (d / "a.jsonl").write_text(json.dumps({"cwd": str(a)}) + "\n")
    assert archive.conversations_shared_with(str(a)) == [str(b)]     # it is simply there
    shutil.rmtree(b)
    assert archive.conversations_shared_with(str(a)) == []
    (d / "b.jsonl").write_text(json.dumps({"cwd": str(b)}) + "\n")
    assert archive.conversations_shared_with(str(a)) == [str(b)]     # or its transcripts are
    _archive(a)
    assert sorted(f.name for f in d.iterdir()) == ["a.jsonl", "b.jsonl"]
    assert archive.read_manifest(a)["archive"]["conversations"] is None


def test_a_conversation_that_grows_during_the_archive_aborts_it(world, monkeypatch):
    proj, _, conv = world
    real = archive._sha256

    def write_then_hash(job, target):
        with open(conv / "aaaa.jsonl", "a") as f:
            f.write("{}\n")
        return real(job, target)

    monkeypatch.setattr(archive, "_sha256", write_then_hash)
    with pytest.raises(archive.ArchiveError) as e:
        _archive(proj)
    assert "conversations" in str(e.value) and conv.exists() and (proj / "README.md").exists()


def test_merging_conversations_back_drops_nothing(world):
    proj, _, conv = world
    (conv / "same.jsonl").write_text("{}\n")
    _archive(proj)
    (conv / "memory").mkdir(parents=True)
    (conv / "memory" / "MEMORY.md").write_text("- written meanwhile\n")
    (conv / "memory" / "other.md").write_text("x\n")
    (conv / "same.jsonl").write_text("{}\n")
    _restore(proj)
    assert (conv / "memory" / "MEMORY.md").read_text() == "- written meanwhile\n"
    assert (conv / "memory" / "MEMORY.md.from-archive").read_text() == "- a memory\n"
    assert (conv / "memory" / "other.md").exists() and not (conv / "same.jsonl.from-archive").exists()


# ── the last look, and what "proven" means ──────────────────────────────

@pytest.mark.parametrize("what", ["container", "session"])
def test_something_that_starts_using_it_during_the_copy_stops_the_removal(estate, monkeypatch, what):
    proj, _, _, _, live = estate
    real = archive._compare

    def late(job, *a, **k):
        if what == "container":
            archive._snap.containers.append(("web", "running", [(str(proj / "src"), False)]))
        else:
            live.append("demo")
        return real(job, *a, **k)

    monkeypatch.setattr(archive, "_compare", late)

    async def go():
        return await _done(await archive.start_archive(str(proj)))

    job = asyncio.run(go())
    assert job.problems[0]["code"] == what and "While it was being archived" in job.error
    assert "Nothing was removed" in job.error and (proj / "README.md").exists()
    assert not archive.is_archived(proj) and not archive.remote_dir(str(proj)).exists()


def test_the_copy_is_read_back_from_the_archive_disk(world, monkeypatch):
    """This machine's cached pages are dropped before the check."""
    proj, _, _ = world
    calls: list[str] = []
    real_c, real_f = archive._compare, os.posix_fadvise

    def fadvise(fd, off, n, how):
        calls.append(("drop", os.path.basename(os.readlink(f"/proc/self/fd/{fd}")).split(".tmp")[0], how))
        return real_f(fd, off, n, how)

    def compare(job, parent, source, *a, **k):
        calls.append(("compare", source.name.split(".tmp")[0], None))
        return real_c(job, parent, source, *a, **k)

    monkeypatch.setattr(archive.os, "posix_fadvise", fadvise)
    monkeypatch.setattr(archive, "_compare", compare)
    _archive(proj)
    for name in ("project.tar.zst", "conversations.tar.zst"):
        assert calls.index(("drop", name, os.POSIX_FADV_DONTNEED)) < calls.index(("compare", name, None))


def test_check_again_sees_what_changed_since(estate, monkeypatch):
    proj, *_ = estate
    archive._snap.containers.append(("web", "running", [(str(proj), True)]))
    assert [b["code"] for b in asyncio.run(archive.preflight(str(proj)))["blockers"]] == ["container"]
    monkeypatch.setattr(archive, "_look_around", lambda: archive._Snapshot([], [], [], time.monotonic()))
    assert asyncio.run(archive.preflight(str(proj)))["can"]


def test_containers_that_see_everything_are_not_using_this(estate):
    proj, *_ = estate
    home = os.environ["HOME"]
    archive._snap.containers.extend([
        ("cadvisor", "running", [("/", False)]), ("agent", "running", [("/", True), (home, True)]),
        ("reader", "running", [(str(proj.parent), False)]), ("off", "exited", [(str(proj.parent), True)])])
    pre = asyncio.run(archive.preflight(str(proj)))
    assert pre["can"] and pre["notes"] == []
    archive._snap.containers.append(("dev", "running", [(str(proj.parent), True)]))
    pre = asyncio.run(archive.preflight(str(proj)))
    assert pre["can"] and "dev can use it: it mounts ~/Projects" in pre["notes"][0]["text"]


def test_only_the_costs_that_were_shown_are_accepted(estate):
    proj, *_ = estate
    archive._snap.containers.append(("old-app", "exited", [(str(proj / "src"), True)]))
    shown = [n["text"] for n in asyncio.run(archive.preflight(str(proj)))["notes"]]
    archive._snap.containers.append(("older-app", "exited", [(str(proj), True)]))     # turned up since
    with pytest.raises(archive.NeedsOk) as e:
        asyncio.run(archive.start_archive(str(proj), accept_notes=True, seen=shown))
    assert len(e.value.notes) == 2 and archive.job_of(str(proj)) is None

    async def go():
        return await _done(await archive.start_archive(str(proj), accept_notes=True,
                                                       seen=[n.text for n in e.value.notes]))

    assert asyncio.run(go()).error is None


# ── stopping ────────────────────────────────────────────────────────────

def _big(proj):
    with open(proj / "big.bin", "wb") as f:
        for _ in range(60):
            f.write(os.urandom(1 << 20))


async def _copying(proj):
    job = await archive.start_archive(str(proj))
    while not (job.phase == "copying" and job.procs):
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    return job


def test_a_cancel_is_called_a_cancel(estate):
    proj, *_ = estate
    _big(proj)

    async def go():
        job = await _copying(proj)
        assert archive.cancel(str(proj))
        return await _done(job)

    assert asyncio.run(go()).error == "cancelled"
    assert archive.recent() == [] and (proj / "big.bin").exists() and not archive.remote_dir(str(proj)).exists()


def test_a_restart_stops_a_job_quickly_and_says_so(estate):
    proj, *_ = estate
    _big(proj)

    async def go():
        job = await _copying(proj)
        t = time.monotonic()
        await archive.shutdown()
        assert time.monotonic() - t < 5 and not job.active
        return job

    job = asyncio.run(go())
    assert "restarted" in job.error and archive.recent()[0]["ok"] is False
    assert (proj / "big.bin").exists() and not archive.is_archived(proj)


def test_a_job_cut_off_is_not_logged_as_done(estate, monkeypatch):
    proj, *_ = estate
    monkeypatch.setattr(archive, "_do_archive", lambda job, look: time.sleep(0.6))

    async def go():
        archive._start(str(proj), "archive", "auto")
        await asyncio.sleep(0.2)
        task = next(iter(archive._tasks))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert archive.recent()[0]["ok"] is False and "restarted" in archive.recent()[0]["error"]


def test_an_unforeseen_error_says_what_state_the_files_are_in(estate, monkeypatch):
    proj, *_ = estate

    def full(*_a):
        raise OSError(28, "No space left on device")

    async def go():
        return await _done(await archive.start_archive(str(proj)))

    with monkeypatch.context() as mp:
        mp.setattr(archive, "_git_info", full)                 # before anything is removed
        job = asyncio.run(go())
        assert "Nothing was removed" in job.error and (proj / "README.md").exists()
    with monkeypatch.context() as mp:
        mp.setattr(archive, "_remove_local", full)             # in the middle of removing
        job = asyncio.run(go())
        assert "Nothing was removed" not in job.error and "nothing is lost" in job.error
    archive.recover([str(proj)])
    _restore(proj)
    assert (proj / "README.md").read_text() == "hello\n"


def test_a_note_that_cannot_be_written_does_not_fail_the_archive(world, monkeypatch):
    proj, _, _ = world

    def full(_m):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(archive, "_note_text", full)
    _archive(proj)
    assert archive.read_manifest(proj)["state"] == "archived"
    _restore(proj)


# ── opening sessions ────────────────────────────────────────────────────

@pytest.fixture
def opening(estate, monkeypatch):
    proj, root, cfg, meta, live = estate
    made: list[str] = []

    async def exists(name):
        return name in live

    async def create(name, command="claude", cwd=None):
        made.append(name)

    async def cap():
        return False

    monkeypatch.setattr(fs_routes, "_enforce_fs_jail", lambda p: None)
    monkeypatch.setattr(tmux, "session_exists", exists)
    monkeypatch.setattr(tmux, "create_session", create)
    monkeypatch.setattr(tmux, "at_session_cap", cap)
    monkeypatch.setattr(lifecycle.session_meta, "mark_running", lambda name: None)
    monkeypatch.setattr(lifecycle, "resume_command", lambda *a: "sleep 600")
    return proj, meta, live, made


async def _resume(name) -> int:
    try:
        await lifecycle.resume(name)
    except lifecycle.LifecycleError as exc:
        return exc.status
    return 200


def test_a_session_in_a_subfolder_brings_the_whole_project_back(opening):
    proj, meta, _, made = opening
    meta["sub"] = {"cwd": str(proj / "src"), "stopped": 1}
    _archive(proj)
    shown = archive.session_info(str(proj / "src"))
    assert shown["state"] == "archived" and shown["path"] == str(proj)
    assert archive.holder(str(proj.parent / "other")) is None

    async def go():
        assert await _resume("sub") == 202 and made == []
        await _done(archive.job_of(str(proj)))
        assert await _resume("sub") == 200 and made == ["sub"]

    asyncio.run(go())


def test_and_is_not_started_at_boot(opening, monkeypatch):
    proj, meta, live, _ = opening
    meta["sub"] = {"cwd": str(proj / "src"), "stopped": 1, "opened": int(time.time())}
    _archive(proj)
    live.clear()
    started: list[str] = []

    async def none():
        return []

    async def now():
        return int(time.time()) + 5

    async def resume(name, capped=True):
        started.append(name)

    monkeypatch.setattr(tmux, "list_sessions", none)
    monkeypatch.setattr(tmux, "server_started_at", now)
    monkeypatch.setattr(lifecycle, "resume", resume)
    from ccpipe import config as app_config
    app_config.load().sessions.boot_other = 9
    asyncio.run(lifecycle.boot_restore())
    assert "other" in started and not {"sub", "demo"} & set(started)


def test_opening_while_it_is_being_removed_restores_it_after(opening, monkeypatch):
    proj, _, _, made = opening
    real = archive._remove_local
    monkeypatch.setattr(archive, "_remove_local", lambda *a: (time.sleep(0.5), real(*a))[1])

    async def go():
        job = await archive.start_archive(str(proj))
        while job.phase != "removing":
            await asyncio.sleep(0.01)
        assert await _resume("demo") == 202
        back = archive.job_of(str(proj))
        assert back is not job and back.kind == "restore"
        assert await _resume("demo") == 202 and archive.job_of(str(proj)) is back      # joins it
        await _done(back)
        assert job.error is None and back.error is None
        assert await _resume("demo") == 200 and made == ["demo"] and (proj / "README.md").exists()

    asyncio.run(go())


# ── an archived folder is always listed; looking is not using ───────────

def test_an_archived_folder_outlives_its_sessions_in_the_list(opening):
    proj, meta, _, _ = opening

    async def go():
        assert (await _done(await archive.start_archive(str(proj)))).error is None

    asyncio.run(go())
    for n in list(meta):
        meta.pop(n)                                            # every session forgotten
    items = asyncio.run(archive.overview(look=False))
    assert [i["path"] for i in items] == [str(proj)] and items[0]["archive"]["state"] == "archived"
    _restore(proj)
    assert asyncio.run(archive.overview(look=False)) == []


def test_looking_at_details_is_not_using_the_project(estate):
    proj, *_ = estate
    (proj / ".gitignore").write_text("*.o\n")
    _age(proj, 101)
    subprocess.run("git init -q . && git add -A && git -c user.name=t -c user.email=t@t commit -qm x",
                   shell=True, cwd=proj, check=True)
    _age(proj / ".git", 100)                                   # (newer than the files: a settled index)
    for f in ("README.md", "README.hard", "sparse.bin", "src/main.py", "src/run.sh"):
        st = (proj / f).stat()                                 # `git add` read them just now: undo that
        os.utime(proj / f, ns=(st.st_mtime_ns, st.st_mtime_ns))
    for f in (proj / "src" / "deep" / "er").iterdir():
        os.utime(f, ns=(f.stat().st_mtime_ns, f.stat().st_mtime_ns))
    assert time.time() - archive.scan(str(proj)).newest > 99 * 86400
    index = (proj / ".git" / "index").stat().st_mtime_ns
    d = asyncio.run(archive.details(str(proj)))
    assert d["project"]["git"]["uncommitted"] is False
    assert time.time() - archive.scan(str(proj)).newest > 99 * 86400
    assert (proj / ".git" / "index").stat().st_mtime_ns == index


# ── two ccpipes, one disk ───────────────────────────────────────────────

def test_recovery_leaves_a_job_of_a_running_ccpipe_alone(world):
    proj, _, _ = world
    _archive(proj)
    m = archive.read_manifest(proj)
    tmp = proj / (archive.RESTORE_TMP + "live")
    tmp.mkdir()
    m.update(state="restoring", owner=archive._me())
    archive._write_json(proj / archive.MANIFEST, m)
    archive.recover([str(proj)])
    assert tmp.exists() and archive.read_manifest(proj)["state"] == "restoring"
    m["owner"]["start"] = "1"                                  # that one is gone
    archive._write_json(proj / archive.MANIFEST, m)
    archive.recover([str(proj)])
    assert not tmp.exists() and archive.read_manifest(proj)["state"] == "archived"


def test_btrfs_subvolumes_of_one_partition_are_one_disk(tmp_path, monkeypatch):
    a, b = tmp_path / "root", tmp_path / "home"
    a.mkdir()
    b.mkdir()
    real = os.stat
    dev = {str(a): 31, str(b): 56}

    class St:
        def __init__(self, d):
            self.st_dev = d

    monkeypatch.setattr(archive.os, "stat", lambda p, *x, **k: St(dev[str(p)]) if str(p) in dev else real(p, *x, **k))
    table = [("/", "ext4", "/dev/sdz9"), (str(a), "btrfs", "/dev/sda2"), (str(b), "btrfs", "/dev/sda2")]
    monkeypatch.setattr(archive, "_mount_table", lambda: table)
    assert archive._same_disk(str(a), str(b))
    table[1] = (str(a), "nfs", "nas:/x")
    assert not archive._same_disk(str(a), str(b))
    table[1:] = [(str(a), "zfs", "tank/a"), (str(b), "zfs", "tank/b")]
    assert archive._same_disk(str(a), str(b))
    assert Path(a).exists()
