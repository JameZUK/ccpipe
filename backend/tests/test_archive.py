"""Archiving a project and bringing it back (archive.py): nothing local
goes until the copy is proven, and what comes back is what went."""
from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

import pytest

from ccpipe import archive
from ccpipe.paths import claude_project_dir


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A project with awkward contents, Claude transcripts for it, and an
    archive directory (on the same filesystem here, which tests allow)."""
    home = tmp_path / "home"
    proj = home / "Projects" / "demo app"
    store = tmp_path / "store"
    (proj / "src" / "deep" / "er").mkdir(parents=True)
    store.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv(archive.DIR_ENV, str(store))
    monkeypatch.setenv(archive.SAME_FS_ENV, "1")
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    monkeypatch.setattr(archive, "_jobs", {})
    (proj / "README.md").write_text("hello\n")
    (proj / "src" / "main.py").write_text("print('x')\n" * 2000)
    (proj / "src" / "run.sh").write_text("#!/bin/sh\n")
    os.chmod(proj / "src" / "run.sh", 0o750)
    (proj / "src" / "deep" / "er" / "naïve file\twith tab.txt").write_text("unicode\n")
    (proj / "empty").mkdir()
    os.symlink("src/main.py", proj / "link")
    os.symlink("/nonexistent/elsewhere", proj / "dangling")
    os.link(proj / "README.md", proj / "README.hard")
    with open(proj / "sparse.bin", "wb") as f:
        f.truncate(8 << 20)
        f.seek(4 << 20)
        f.write(b"data")
    os.utime(proj / "README.md", ns=(1_700_000_000_123_456_789, 1_700_000_000_123_456_789))
    os.chmod(proj / "empty", 0o700)
    conv = claude_project_dir(str(proj))
    (conv / "memory").mkdir(parents=True)
    (conv / "aaaa.jsonl").write_text(json.dumps({"cwd": str(proj), "type": "user"}) + "\n")
    (conv / "memory" / "MEMORY.md").write_text("- a memory\n")
    return proj, store, conv


def _archive(proj) -> archive.Job:
    job = archive.Job(path=str(proj), kind="archive")
    archive._do_archive(job)
    return job


def _restore(proj) -> archive.Job:
    job = archive.Job(path=str(proj), kind="restore")
    archive._do_restore(job)
    return job


def test_round_trip_brings_back_exactly_what_went(world):
    proj, store, conv = world
    before = archive.scan(str(proj))
    inode = os.stat(proj).st_ino
    _archive(proj)
    # Local: only the stub. The transcripts went with it.
    assert sorted(os.listdir(proj)) == sorted(archive.STUB)
    assert not conv.exists()
    m = archive.read_manifest(proj)
    assert m["state"] == "archived" and m["path"] == str(proj)
    assert m["content"]["files"] == before.files and m["content"]["bytes"] == before.bytes
    assert m["archive"]["conversations"]["dirs"] == [conv.name]
    dest = archive.remote_dir(str(proj))
    assert sorted(os.listdir(dest)) == ["conversations.tar.zst", "manifest.json", "project.tar.zst"]
    assert len(m["archive"]["project"]["sha256"]) == 64
    assert "sha256sum" in (proj / archive.NOTE).read_text()
    assert archive.info(str(proj))["state"] == "archived"

    _restore(proj)
    after = archive.scan(str(proj))
    assert after.digest == before.digest                 # names, sizes, modes, mtimes to the nanosecond
    assert os.stat(proj).st_ino == inode                 # the folder itself never went away
    assert not archive.is_archived(proj)
    assert os.readlink(proj / "link") == "src/main.py" and os.readlink(proj / "dangling") == "/nonexistent/elsewhere"
    assert os.stat(proj / "README.md").st_ino == os.stat(proj / "README.hard").st_ino
    assert os.stat(proj / "src" / "run.sh").st_mode & 0o777 == 0o750
    assert os.stat(proj / "README.md").st_mtime_ns == 1_700_000_000_123_456_789
    assert os.stat(proj / "sparse.bin").st_blocks * 512 < 2 << 20          # still sparse
    assert (conv / "memory" / "MEMORY.md").read_text() == "- a memory\n"
    # The copy stays as a spare, marked restored.
    assert json.loads((dest / "manifest.json").read_text())["state"] == "restored"


@pytest.mark.parametrize("spoil, word", [
    (lambda p: os.chmod(p / "README.md", 0o000), "has no permission on them"),
    (lambda p: (p / ".git" / "worktrees" / "other").mkdir(parents=True), "worktrees"),
    (lambda p: (p / "sub").mkdir() or (p / "sub" / ".git").write_text("gitdir: /somewhere/else/.git/worktrees/sub\n"),
     "worktree of another"),
    (lambda p: os.mkfifo(p / "pipe"), "device file or pipe"),
    (lambda p: os.chmod(p / "src" / "deep", 0o500), "has no permission on them"),      # can't remove what is in it
])
def test_what_cannot_come_back_faithfully_is_refused(world, spoil, word):
    proj, store, conv = world
    spoil(proj)
    with pytest.raises(archive.ArchiveError) as e:
        _archive(proj)
    assert word in str(e.value)
    assert (proj / "src" / "main.py").exists() and conv.exists() and not archive.is_archived(proj)
    if (proj / "README.md").exists():
        os.chmod(proj / "README.md", 0o644)
    os.chmod(proj / "src" / "deep", 0o755)


def test_a_submodule_style_git_file_inside_is_fine(world):
    proj, _, _ = world
    (proj / ".git" / "modules" / "lib").mkdir(parents=True)
    (proj / "lib").mkdir()
    (proj / "lib" / ".git").write_text("gitdir: ../.git/modules/lib\n")
    assert archive.scan(str(proj)).refusal() is None


def test_a_change_during_archiving_aborts_and_keeps_everything(world, monkeypatch):
    proj, store, conv = world
    real = archive._sha256

    def touch_then_hash(job, target):
        (proj / "src" / "new.txt").write_text("written while archiving\n")
        return real(job, target)

    monkeypatch.setattr(archive, "_sha256", touch_then_hash)
    with pytest.raises(archive.ArchiveError) as e:
        _archive(proj)
    assert "changed while" in str(e.value)
    assert (proj / "src" / "new.txt").exists() and conv.exists() and not archive.is_archived(proj)
    assert not archive.remote_dir(str(proj)).exists()                 # no half archive left


def test_a_file_edited_between_pack_and_compare_is_caught(world, monkeypatch):
    proj, _, _ = world
    real = archive._compare

    def edit_then_compare(job, parent, source, what, *rest):
        (proj / "README.md").write_text("edited\n")
        return real(job, parent, source, what, *rest)

    monkeypatch.setattr(archive, "_compare", edit_then_compare)
    with pytest.raises(archive.ArchiveError) as e:
        _archive(proj)
    assert "changed while" in str(e.value) and (proj / "README.md").read_text() == "edited\n"


def test_same_disk_archive_directory_is_refused_by_default(world, monkeypatch):
    proj, _, _ = world
    monkeypatch.delenv(archive.SAME_FS_ENV)
    with pytest.raises(archive.ArchiveError) as e:
        _archive(proj)
    assert "same disk" in str(e.value) and (proj / "README.md").exists()


def test_a_damaged_archive_is_not_restored_from(world):
    proj, _, _ = world
    _archive(proj)
    target = archive.remote_dir(str(proj)) / "project.tar.zst"
    data = bytearray(target.read_bytes())
    data[len(data) // 2] ^= 0xFF
    target.write_bytes(data)
    with pytest.raises(archive.ArchiveError) as e:
        _restore(proj)
    assert "hash" in str(e.value)
    assert sorted(os.listdir(proj)) == sorted(archive.STUB)           # the stub, untouched
    assert archive.read_manifest(proj)["state"] == "archived"


def test_restore_ignores_where_the_manifest_says_the_archive_is(world, tmp_path):
    proj, _, _ = world
    _archive(proj)
    m = archive.read_manifest(proj)
    m["archive"]["dir"] = str(tmp_path / "planted")                   # anything can write this file
    archive._write_json(proj / archive.MANIFEST, m)
    _restore(proj)
    assert (proj / "src" / "main.py").exists()


def test_files_made_while_archived_survive_a_restore(world):
    proj, _, conv = world
    _archive(proj)
    (proj / "README.md").write_text("written into the stub\n")
    (proj / "notes.txt").write_text("new\n")
    conv.mkdir(parents=True)
    (conv / "bbbb.jsonl").write_text("{}\n")
    _restore(proj)
    assert (proj / "README.md").read_text() == "hello\n" and (proj / "notes.txt").read_text() == "new\n"
    aside = [d for d in os.listdir(proj) if d.startswith(archive.CONFLICTS)]
    assert len(aside) == 1 and (proj / aside[0] / "README.md").read_text() == "written into the stub\n"
    assert (conv / "bbbb.jsonl").exists() and (conv / "aaaa.jsonl").exists()


def test_not_enough_room_to_restore_is_said_before_anything_is_unpacked(world, monkeypatch):
    proj, _, _ = world
    _archive(proj)
    monkeypatch.setattr(archive, "_free", lambda path: 1 << 20)
    with pytest.raises(archive.ArchiveError) as e:
        _restore(proj)
    assert "free disk space" in str(e.value) and sorted(os.listdir(proj)) == sorted(archive.STUB)


def test_reading_for_the_archive_does_not_count_as_use(world, monkeypatch):
    proj, _, _ = world
    old = int(time.time()) - 200 * 86400
    target = proj / "src" / "main.py"
    os.utime(target, (old, old))
    monkeypatch.setattr(archive, "_sha256", lambda job, t: (_ for _ in ()).throw(archive.ArchiveError("stop here")))
    with pytest.raises(archive.ArchiveError):
        _archive(proj)                                               # packed and compared, then failed
    assert int(os.stat(target).st_atime) == old


def test_files_set_aside_by_a_restore_are_archived_with_the_rest(world):
    proj, _, _ = world
    _archive(proj)
    (proj / "README.md").write_text("made while archived\n")
    _restore(proj)
    aside = [d for d in os.listdir(proj) if d.startswith(archive.CONFLICTS)][0]
    _archive(proj)
    _restore(proj)
    assert (proj / aside / "README.md").read_text() == "made while archived\n"


def test_a_restore_cut_short_while_moving_is_finished_not_repeated(world):
    proj, _, _ = world
    _archive(proj)
    m = archive.read_manifest(proj)
    tmp = proj / (archive.RESTORE_TMP + "abcd")
    tmp.mkdir()
    (tmp / "src").mkdir()
    (tmp / "src" / "late.py").write_text("still to move\n")
    (proj / "README.md").write_text("already moved\n")
    m.update(state="finishing", restore_tmp=tmp.name)
    archive._write_json(proj / archive.MANIFEST, m)
    _restore(proj)
    assert (proj / "src" / "late.py").exists() and (proj / "README.md").read_text() == "already moved\n"
    assert not archive.is_archived(proj) and not any(d.startswith(".ccpipe-") for d in os.listdir(proj))


def test_recover_tidies_a_restore_that_died(world):
    proj, _, _ = world
    _archive(proj)
    m = archive.read_manifest(proj)
    m["state"] = "restoring"
    archive._write_json(proj / archive.MANIFEST, m)
    (proj / (archive.RESTORE_TMP + "dead") / "half").mkdir(parents=True)
    archive.recover([str(proj), "/nonexistent"])
    assert archive.read_manifest(proj)["state"] == "archived"
    assert sorted(os.listdir(proj)) == sorted(archive.STUB)
    _restore(proj)
    assert (proj / "README.md").read_text() == "hello\n"


def test_spare_copies_are_removed_after_the_keep_time(world, monkeypatch):
    proj, _, _ = world
    _archive(proj)
    _restore(proj)
    dest = archive.remote_dir(str(proj))
    archive.cleanup()
    assert dest.exists()                                              # restored just now: kept
    m = json.loads((dest / "manifest.json").read_text())
    m["restored_at"] = int(time.time()) - 40 * 86400
    (dest / "manifest.json").write_text(json.dumps(m))
    archive.cleanup()
    assert not dest.exists()


def test_archived_again_replaces_the_spare(world):
    proj, _, _ = world
    _archive(proj)
    _restore(proj)
    (proj / "README.md").write_text("second version\n")
    _archive(proj)
    _restore(proj)
    assert (proj / "README.md").read_text() == "second version\n"


# ── small parts ─────────────────────────────────────────────────────────

def test_slot_separates_same_named_projects():
    a, b = archive.slot("/home/u/Projects/app"), archive.slot("/home/u/work/app")
    assert a != b and a.startswith("app.") and "/" not in archive.slot("/x/we ird/na:me")


def test_tokens_stay_out_of_recorded_remotes():
    assert archive._clean_url("https://user:ghp_secret@github.com/a/b.git") == "https://github.com/a/b.git"
    assert archive._clean_url("git@github.com:a/b.git") == "git@github.com:a/b.git"


def test_home_and_ccpipes_own_places_are_never_archived(world):
    proj, store, _ = world
    home = Path(os.environ["HOME"])
    assert archive.forbidden(str(home)) and archive.forbidden("/") and archive.forbidden(str(home.parent))
    assert archive.forbidden(str(home / ".claude" / "projects"))
    assert archive.forbidden(str(store)) and archive.forbidden(str(store / "x"))
    assert archive.forbidden(str(proj)) is None


def test_only_transcripts_recorded_under_the_project_go_with_it(world):
    proj, _, conv = world
    inside = claude_project_dir(str(proj / "src"))
    inside.mkdir()
    (inside / "c.jsonl").write_text(json.dumps({"type": "x"}) + "\n" + json.dumps({"cwd": str(proj / "src")}) + "\n")
    # "demo app-two" encodes to a name that starts like the project's own.
    sibling = claude_project_dir(str(proj) + "-two")
    sibling.mkdir()
    (sibling / "d.jsonl").write_text(json.dumps({"cwd": str(proj) + "-two"}) + "\n")
    assert archive.conversation_dirs(str(proj)) == sorted([conv.name, inside.name])


def test_in_use_names_the_running_session(world, monkeypatch):
    proj, _, _ = world
    from ccpipe import session_meta, tmux

    async def sessions():
        return [tmux.TmuxSession(name="demo", windows=1, attached=False, created=1, activity=1)], True

    monkeypatch.setattr(tmux, "list_sessions_checked", sessions)
    monkeypatch.setattr(session_meta, "load", lambda: {"demo": {"cwd": str(proj / "src")},
                                                        "old": {"cwd": str(proj), "stopped": 1}})
    really_look = archive._look_around
    monkeypatch.setattr(archive, "_look_around", lambda: archive._Snapshot([], [], [], 0.0))
    why = asyncio.run(archive.in_use(str(proj)))
    assert why.text == "Session demo is running inside it." and why.detail == "In src/." and why.fix
    monkeypatch.setattr(session_meta, "load", lambda: {"old": {"cwd": str(proj), "stopped": 1}})
    assert asyncio.run(archive.in_use(str(proj))) is None
    monkeypatch.setattr(archive, "_look_around", really_look)
    monkeypatch.setattr(archive.shutil, "which", lambda name: None if name == "docker" else "/usr/bin/" + name)
    import subprocess
    child = subprocess.Popen(["sleep", "30"], cwd=proj / "src")
    try:
        time.sleep(0.2)
        why = asyncio.run(archive.in_use(str(proj)))
        assert why.text == "A process is running in it." and "`sleep 30`" in why.detail and "in src/" in why.detail
    finally:
        child.kill()
        child.wait()


# ── which folders, the nightly pass, and sessions (lifecycle) ───────────

@pytest.fixture
def estate(world, monkeypatch):
    """Sessions around the project: 'demo' in it (stopped 100 days ago), two
    more next to it, and a folder with no session."""
    proj, store, conv = world
    from ccpipe import config as app_config, session_meta, sticky, tmux
    root = proj.parent
    for n in ("other", "third", "loose"):
        (root / n).mkdir()
        (root / n / "f.txt").write_text("x\n")
    long_ago = int(time.time()) - 100 * 86400
    meta = {"demo": {"cwd": str(proj), "stopped": long_ago, "opened": long_ago, "created": long_ago},
            "other": {"cwd": str(root / "other"), "stopped": 1, "opened": int(time.time()) - 86400},
            "third": {"cwd": str(root / "third"), "opened": int(time.time())}}
    live = ["third"]

    async def sessions():
        return [tmux.TmuxSession(name=n, windows=1, attached=False, created=1, activity=1) for n in live], True

    cfg = app_config.AppConfig()
    monkeypatch.setattr(app_config, "load", lambda: cfg)
    monkeypatch.setattr(tmux, "list_sessions_checked", sessions)
    monkeypatch.setattr(session_meta, "load", lambda: meta)
    monkeypatch.setattr(sticky, "load", lambda: {})
    snap = archive._Snapshot([], [], [], 0.0)                 # nothing runs; tests add to it
    monkeypatch.setattr(archive, "_snap", snap)
    monkeypatch.setattr(archive, "_look_around", lambda: snap)
    monkeypatch.setattr(archive, "_one_at_a_time", None)
    monkeypatch.setattr(archive, "_checks", {})
    monkeypatch.setattr(archive, "_survey_task", None)
    monkeypatch.setenv("XDG_STATE_HOME", str(root.parent / "state"))
    return proj, root, cfg, meta, live


def _look(estate_root=None):
    async def go():
        items = await archive.overview(look=False)
        await archive.survey([i["path"] for i in items], force=True)
        return {i["name"]: i for i in await archive.overview(look=False)}
    return asyncio.run(go())


def _age(folder, days):
    old = time.time() - days * 86400
    for d, _dirs, files in os.walk(folder):
        for f in files:
            os.utime(os.path.join(d, f), (old, old), follow_symlinks=False)


def test_overview_says_what_is_due_and_why_not(estate):
    proj, root, cfg, _, _ = estate
    cfg.sessions.archive_other_days = 30
    _age(proj, 100)
    items = _look()
    assert set(items) == {"demo app", "other", "third", "loose"}
    demo = items["demo app"]
    assert demo["due"] and demo["sessions"] == ["demo"] and demo["checked"]
    assert demo["files"] == archive.scan(str(proj)).files and demo["size"] > 0 and not demo["problems"]
    assert not items["other"]["due"]                                  # used yesterday
    assert "Session third is running in it." == items["third"]["blocked"] and not items["third"]["due"]
    assert items["third"]["problems"][0]["fix"]                       # and what to do about it
    assert not items["loose"]["due"] and items["loose"]["auto_days"] == 0     # no session: not unless asked
    cfg.sessions.archive_folders = True
    assert not _look()["loose"]["due"]                                # asked, but its file is new
    _age(root / "loose", 100)
    assert _look()["loose"]["due"]
    cfg.sessions.archive_other_days = 0
    assert not any(i["due"] for i in _look().values())


def test_a_session_unused_for_long_is_not_due_while_its_files_are_fresh(estate):
    proj, root, cfg, _, _ = estate
    cfg.sessions.archive_other_days = 30                              # session last used 100 days ago…
    assert not _look()["demo app"]["due"]                             # …but the fixture's files are new


def test_nightly_archives_only_what_nobody_touched(estate):
    proj, root, cfg, _, _ = estate
    cfg.sessions.archive_other_days = 30
    cfg.sessions.archive_folders = True
    _age(proj, 100)
    # 'loose' has no session but its file was written a moment ago: left alone.
    assert asyncio.run(archive.nightly()) == 1
    assert archive.is_archived(proj) and archive.read_manifest(proj)["by"] == "auto"
    assert not archive.is_archived(root / "loose") and archive.job_of(str(root / "loose")) is None
    log = archive.recent()
    assert log[0]["ok"] and log[0]["kind"] == "archive" and log[0]["by"] == "auto" and log[0]["files"] > 0


def test_details_explain_a_folder_before_and_after(estate):
    proj, root, cfg, _, _ = estate
    (proj / "locked.txt").write_text("x")
    os.chmod(proj / "locked.txt", 0o000)
    d = asyncio.run(archive.details(str(proj)))
    assert d["sessions"][0]["name"] == "demo" and d["project"]["files"] > 0
    assert d["project"]["conversations"]["count"] == 1
    assert [p["code"] for p in d["project"]["problems"]] == ["locked"]
    assert d["project"]["problems"][0]["command"].startswith("chmod -R u+rwX ")
    assert d["project"]["problems"][0]["detail"] == "locked.txt"
    os.chmod(proj / "locked.txt", 0o644)
    _archive(proj)
    d = asyncio.run(archive.details(str(proj)))
    a = d["archived"]
    assert a["state"] == "archived" and len(a["sha256"]) == 64 and a["conversations"]["count"] == 1
    assert a["where"] == str(archive.remote_dir(str(proj))) and a["archive_bytes"] > 0 and a["restore_needs"] > 0


def test_a_missing_archive_directory_is_said_plainly_before_any_job(estate, monkeypatch, tmp_path):
    proj, *_ = estate
    monkeypatch.setenv(archive.DIR_ENV, str(tmp_path / "not" / "mounted"))
    monkeypatch.setenv(archive.HINT_ENV, "On this host: run the mount script.")
    where = archive.destination()
    assert not where["ok"] and where["state"] == "missing"
    with pytest.raises(archive.ArchiveError) as e:
        asyncio.run(archive.start_archive(str(proj)))
    assert "doesn't exist on this server" in str(e.value) and "run the mount script" in str(e.value)
    assert archive.job_of(str(proj)) is None                          # no job, nothing in the log
    monkeypatch.delenv(archive.SAME_FS_ENV)
    monkeypatch.setenv(archive.DIR_ENV, str(tmp_path))                # exists, but on the projects' own disk
    assert archive.destination(str(proj))["state"] == "not-mounted"


def test_every_reason_is_given_at_once_before_any_job(estate):
    proj, *_ = estate
    (proj / "locked.txt").write_text("x")
    os.chmod(proj / "locked.txt", 0o000)
    os.mkfifo(proj / "pipe")
    archive._snap.containers.append(("busy-app", "running", [(str(proj / "src"), True)]))
    with pytest.raises(archive.ArchiveError) as e:
        asyncio.run(archive.start_archive(str(proj)))
    os.chmod(proj / "locked.txt", 0o644)
    assert [p.code for p in e.value.problems] == ["container", "locked", "special"]
    c = e.value.problems[0]
    assert c.text == "The Docker container busy-app is running on it." and c.command == "docker rm -f busy-app"
    assert e.value.full().startswith("3 things need dealing with first: 1) The Docker container busy-app")
    assert archive.job_of(str(proj)) is None and archive.recent() == []


def test_a_cost_is_not_a_refusal_but_needs_a_yes(estate):
    """A stopped container that uses the folder doesn't block: it is a
    thing to know. By hand it needs the user's yes; the nightly pass
    leaves such a project alone."""
    proj, root, cfg, _, _ = estate
    archive._snap.containers.append(("old-app", "exited", [(str(proj / "src"), True)]))
    pre = asyncio.run(archive.preflight(str(proj)))
    assert pre["can"] and pre["blockers"] == [] and pre["files"] > 0 and pre["conversations"]["count"] == 1
    assert [n["code"] for n in pre["notes"]] == ["container"]
    assert pre["notes"][0]["text"] == "The stopped Docker container old-app uses its src/ folder."
    with pytest.raises(archive.NeedsOk) as e:
        asyncio.run(archive.start_archive(str(proj)))
    assert [n.code for n in e.value.notes] == ["container"] and archive.job_of(str(proj)) is None
    cfg.sessions.archive_other_days = 30
    _age(proj, 100)
    assert not _look()["demo app"]["due"] and _look()["demo app"]["notes"]      # not for the nightly pass

    async def go():
        job = await archive.start_archive(str(proj), accept_notes=True)
        while job.active:
            await asyncio.sleep(0.2)
        return job

    job = asyncio.run(go())
    assert job.error is None and archive.is_archived(proj)
    # What was accepted is on record with the archive.
    assert [n["code"] for n in archive.read_manifest(proj)["notes"]] == ["container"]


def test_a_failed_job_keeps_every_reason_with_its_fix(estate, monkeypatch):
    proj, *_ = estate
    (proj / "locked.txt").write_text("x")
    os.chmod(proj / "locked.txt", 0o000)
    os.mkfifo(proj / "pipe")

    async def go():
        job = archive._start(str(proj), "archive", "auto")          # as if they appeared after the look
        while job.active:
            await asyncio.sleep(0.2)
        return job

    job = asyncio.run(go())
    os.chmod(proj / "locked.txt", 0o644)
    assert [p["code"] for p in job.problems] == ["locked", "special"] and all(p["fix"] for p in job.problems)
    assert job.error.startswith("2 things need dealing with first: 1) ")
    assert archive.recent()[0]["ok"] is False and len(archive.recent()[0]["problems"]) == 2


def test_opening_an_archived_session_restores_then_resumes(estate, monkeypatch):
    proj, root, cfg, meta, live = estate
    from ccpipe import lifecycle, sticky, tmux
    from ccpipe.routes import fs as fs_routes
    monkeypatch.setattr(fs_routes, "_enforce_fs_jail", lambda p: None)
    made: list[str] = []

    async def exists(name):
        return name in live

    async def create(name, command="claude", cwd=None):
        made.append(name)

    async def cap():
        return False

    monkeypatch.setattr(tmux, "session_exists", exists)
    monkeypatch.setattr(tmux, "create_session", create)
    monkeypatch.setattr(tmux, "at_session_cap", cap)
    monkeypatch.setattr(lifecycle.session_meta, "mark_running", lambda name: None)
    monkeypatch.setattr(lifecycle, "resume_command", lambda *a: "sleep 600")

    async def go():
        job = await archive.start_archive(str(proj))
        while job.active:
            await asyncio.sleep(0.2)
        assert job.error is None and archive.is_archived(proj)
        with pytest.raises(lifecycle.LifecycleError) as e:
            await lifecycle.resume("demo")
        assert e.value.status == 202 and made == []                   # started, not waited for
        with pytest.raises(lifecycle.LifecycleError) as e:
            await lifecycle.resume("demo")                            # asking again joins the same job
        assert e.value.status == 202
        while archive.job_of(str(proj)).active:
            await asyncio.sleep(0.2)
        assert archive.job_of(str(proj)).error is None
        await lifecycle.resume("demo")
        assert made == ["demo"] and (proj / "README.md").read_text() == "hello\n"

    asyncio.run(go())


def test_a_session_opening_stops_an_archive_that_is_still_copying(estate):
    proj, *_ = estate

    async def go():
        job = await archive.start_archive(str(proj))
        assert archive.open_for_use(str(proj)) is True                # cancels: nothing removed yet
        while job.active:
            await asyncio.sleep(0.2)
        assert job.error == "cancelled" and (proj / "README.md").exists() and not archive.is_archived(proj)
        assert not archive.remote_dir(str(proj)).exists()

    asyncio.run(go())


def test_archived_sessions_are_not_started_at_boot(estate, monkeypatch):
    proj, root, cfg, meta, live = estate
    from ccpipe import lifecycle, sticky, tmux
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
    cfg.sessions.boot_other = 5
    asyncio.run(lifecycle.boot_restore())
    assert "demo" not in started and "other" in started


def test_a_project_kept_awake_is_not_archived_by_itself(estate):
    proj, root, cfg, meta, _ = estate
    cfg.sessions.archive_other_days = 30
    _age(proj, 100)
    assert _look()["demo app"]["due"]
    meta["demo"]["awake"] = True
    item = _look()["demo app"]
    assert not item["due"] and item["auto_days"] == 0 and not item["problems"]      # by hand it still can
