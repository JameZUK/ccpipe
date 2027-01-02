"""Cleaning up scratch space (scratch_clean.py): what is refused, and that
what is moved can be brought back exactly."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time

import pytest

from ccpipe import archive, drafts, scratch, scratch_clean, session_meta, tmux, units
from ccpipe.paths import claude_project_dir

A = "29bf1932-18d1-472e-bec2-c3a4e853c23d"
B = "11111111-2222-4333-8444-555555555555"
GONE = "99999999-2222-4333-8444-555555555555"
OLD = time.time() - 20 * 86400

pytestmark = pytest.mark.skipif("GNU" not in os.popen("du --version 2>/dev/null").read(), reason="needs GNU du")


def _age(top, when=OLD):
    for d, dirs, files in os.walk(top, topdown=False):
        for n in files + dirs:
            os.utime(os.path.join(d, n), (when, when), follow_symlinks=False)
    os.utime(top, (when, when))


def _tree(path):
    """Everything in it: names, kinds, modes, contents."""
    out = {}
    for d, dirs, files in os.walk(path):
        for n in dirs + files:
            p = os.path.join(d, n)
            st = os.lstat(p)
            out[os.path.relpath(p, path)] = (st.st_mode, os.readlink(p) if os.path.islink(p) else
                                             open(p, "rb").read() if os.path.isfile(p) else None)
    return out


@pytest.fixture
def host(tmp_path, monkeypatch):
    home, tmp = tmp_path / "home", tmp_path / "tmp"
    (home / ".claude" / "sessions").mkdir(parents=True)
    tmp.mkdir(mode=0o755)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("TMPDIR", str(tmp))
    monkeypatch.setenv(session_meta.META_FILE_ENV, str(tmp_path / "meta.json"))
    monkeypatch.setattr(scratch, "_tmp_dirs", lambda: [str(tmp)])
    for k, v in (("_places", []), ("_loose", {}), ("_cwds", {}), ("_measured_at", None), ("_last", -1e9)):
        monkeypatch.setattr(scratch, k, v)
    monkeypatch.setattr(archive, "_look_around", lambda: archive._Snapshot([], [], [], 0.0))
    monkeypatch.setattr(units, "look", lambda: [])
    monkeypatch.setattr(scratch_clean, "_deleting", {})
    live: dict[str, list[tmux.ClaudeProc]] = {}

    async def procs():
        return live
    monkeypatch.setattr(tmux, "claude_procs", procs)
    base = tmp / f"claude-{os.getuid()}"
    base.mkdir(mode=0o700)

    class Host:
        pass
    h = Host()
    h.home, h.tmp, h.base, h.live = home, tmp, base, live

    def conversation(cwd, cid, text=""):
        d = claude_project_dir(cwd)
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{cid}.jsonl").write_text(json.dumps({"type": "user", "cwd": cwd, "t": text}) + "\n")
        folder = base / "s" / scratch.number_of(cid)
        (folder / "scratchpad" / "build").mkdir(parents=True)
        (folder / "scratchpad" / "build" / "x.bin").write_bytes(os.urandom(300_000))
        (folder / "scratchpad" / "run.sh").write_text("#!/bin/sh\n")
        (folder / "scratchpad" / "run.sh").chmod(0o750)
        (folder / "scratchpad" / "link").symlink_to("run.sh")
        _age(folder)
        return folder

    def running(cwd, cid, **more):
        me = os.getpid()
        (home / ".claude" / "sessions" / f"{me}.json").write_text(json.dumps(
            {"pid": me, "procStart": tmux._proc_start_time(me), "sessionId": cid, "cwd": cwd, "status": "idle", **more}))
    h.conversation, h.running = conversation, running
    return h


def _project(cwd):
    return claude_project_dir(cwd).name


def _one(cwd):
    return asyncio.run(scratch_clean.project(_project(cwd)))["items"]


def _clean(cwd, *paths, delete=False):
    async def go():
        out = await scratch_clean.clean(_project(cwd), [str(p) for p in paths], delete)
        await asyncio.gather(*scratch_clean._deleting.values())
        return out
    return asyncio.run(go())


def test_to_the_trash_and_back_exactly(host):
    folder = host.conversation("/p/a", A)
    before = _tree(folder)
    item, = _one("/p/a")
    assert item["path"] == str(folder) and item["blocked"] is None and item["notes"] == []
    assert _clean("/p/a", folder) == {"moved": 1, "bytes": item["bytes"], "failed": [], "deleted": False}
    assert not folder.exists()
    t, = scratch_clean.trash()
    assert t["label"] == "a" and t["bytes"] == item["bytes"] and not t["deleting"]
    assert t["until"] - t["at"] == 7 * 86400
    root = host.tmp / scratch.TRASH
    assert os.stat(root).st_mode & 0o777 == 0o700
    assert scratch.usage("/p/a") == 0 and scratch.overview()["loose"] == []           # not counted as loose files
    assert asyncio.run(scratch_clean.restore(t["id"])) == {"restored": 1, "left": []}
    assert _tree(folder) == before and scratch_clean.trash() == []


def test_what_is_new_at_the_old_place_is_not_overwritten(host):
    folder = host.conversation("/p/a", A)
    _clean("/p/a", folder)
    folder.mkdir()
    (folder / "new").write_text("new")
    t, = scratch_clean.trash()
    assert asyncio.run(scratch_clean.restore(t["id"])) == {"restored": 0, "left": [str(folder)]}
    assert (folder / "new").read_text() == "new" and len(scratch_clean.trash()) == 1


def test_deleting_takes_read_only_folders_and_nothing_outside(host):
    folder = host.conversation("/p/a", A)
    keep = host.home / "keep"
    keep.mkdir()
    (keep / "f").write_text("keep")
    (folder / "scratchpad" / "out").symlink_to(keep)
    (folder / "scratchpad" / "mod" / "deep").mkdir(parents=True)
    (folder / "scratchpad" / "mod" / "deep" / "go.sum").write_text("x")
    os.link(keep / "f", folder / "scratchpad" / "mod" / "hard")
    (keep / "f").chmod(0o400)
    for d in ("mod/deep", "mod"):
        (folder / "scratchpad" / d).chmod(0o555)
    _age(folder)
    _clean("/p/a", folder, delete=True)
    assert not folder.exists() and scratch_clean.trash() == [] and list((host.tmp / scratch.TRASH).iterdir()) == []
    assert (keep / "f").read_text() == "keep" and os.stat(keep / "f").st_mode & 0o777 == 0o400


def test_deleted_after_a_week_and_finished_after_a_restart(host):
    first, second, third = (host.conversation(f"/p/{n}", c) for n, c in (("a", A), ("b", B), ("c", GONE)))
    for cwd, f in (("/p/a", first), ("/p/b", second), ("/p/c", third)):
        _clean(cwd, f)
    entries = {r["label"]: (d, r) for d, r in scratch_clean._entries()}
    scratch_clean._write(entries["a"][0], {**entries["a"][1], "at": time.time() - 8 * 86400})
    scratch_clean._write(entries["b"][0], {**entries["b"][1], "deleting": True})
    with pytest.raises(scratch_clean.CleanError, match="being deleted"):
        asyncio.run(scratch_clean.restore(entries["b"][1]["id"]))

    async def go():
        await scratch_clean.tick()
        await asyncio.gather(*scratch_clean._deleting.values())
    asyncio.run(go())
    assert [t["label"] for t in scratch_clean.trash()] == ["c"]


# ─── what is refused ──────────────────────────────────────────────────────

def _refused(cwd, folder, match):
    with pytest.raises(scratch_clean.CleanError, match=match):
        _clean(cwd, folder)
    assert folder.exists()


def test_nothing_of_a_project_with_a_running_claude(host):
    """Not even an older conversation's: only that Claude knows."""
    old, now = host.conversation("/p/a", A), host.conversation("/p/a", B)
    host.running("/p/a", B)
    assert all("running" in i["blocked"] for i in _one("/p/a"))
    _refused("/p/a", old, "running")
    _refused("/p/a", now, "running")


def test_nor_with_an_unfinished_background_session(host):
    folder = host.conversation("/p/a", A)
    job = host.home / ".claude" / "jobs" / "b68c0aaf"
    (job / "tmp").mkdir(parents=True)
    (job / "tmp" / "f").write_bytes(b"x" * 9000)
    _age(job / "tmp")
    (job / "state.json").write_text(json.dumps({"cwd": "/p/a", "state": "blocked"}))
    _refused("/p/a", folder, "background session")
    (job / "state.json").write_text(json.dumps({"cwd": "/p/a", "state": "done"}))
    _refused("/p/a", job / "tmp", "still has this background session")
    _clean("/p/a", folder)


def test_a_conversation_resumed_elsewhere_is_in_use(host):
    folder = host.conversation("/p/a", A)
    host.running("/p/elsewhere", A)
    _refused("/p/a", folder, "running Claude is on this conversation")


def test_changed_today(host):
    folder = host.conversation("/p/a", A)
    os.utime(folder / "scratchpad" / "run.sh")
    _refused("/p/a", folder, "24 hours")


@pytest.mark.parametrize("how", ["cwd", "open", "argv", "env", "exe"])
def test_used_by_a_process(host, how):
    folder = host.conversation("/p/a", A)
    inside = folder / "scratchpad"
    argv, kw = ["sleep", "30"], {}
    if how == "cwd":
        kw["cwd"] = inside / "build"
    elif how == "open":
        kw["stdin"] = open(inside / "build" / "x.bin", "rb")
    elif how == "argv":
        argv = ["bash", "-c", "sleep 30; :", f"--config={inside}/run.sh"]
    elif how == "env":
        kw["env"] = {"PATH": "/usr/bin", "CACHE": f"/x:{inside}/build"}
    else:
        subprocess.run(["cp", "/usr/bin/sleep", str(inside / "mysleep")], check=True)
        _age(folder)
        argv = [str(inside / "mysleep"), "30"]
    p = subprocess.Popen(argv, **kw)
    try:
        time.sleep(0.1)
        _refused("/p/a", folder, f"In use by .*process {p.pid}")
    finally:
        p.kill()
        p.wait()
    _clean("/p/a", folder)


@pytest.mark.parametrize("what", ["container", "mount", "timer"])
def test_used_by_something_that_is_no_process(host, monkeypatch, what):
    folder = host.conversation("/p/a", A)
    inside = str(folder / "scratchpad")
    snap = archive._Snapshot([], [], [], 0.0)
    if what == "container":
        snap.containers.append(("db", "exited", [(inside, True)]))
    elif what == "mount":
        snap.mounts.append(inside)
    else:
        monkeypatch.setattr(units, "look", lambda: [units.Unit("x.service", "user", {inside + "/run.sh"}, enabled=True)])
    monkeypatch.setattr(archive, "_look_around", lambda: snap)
    _refused("/p/a", folder, {"container": "container db", "mount": "mounted", "timer": "x.service"}[what])


def test_only_folders_on_the_list(host, tmp_path):
    folder = host.conversation("/p/a", A)
    other = host.conversation("/p/b", B)
    mine = tmp_path / "home" / "documents"
    mine.mkdir()
    for path in (mine, other, folder / "scratchpad", folder / ".." / scratch.number_of(B), host.base):
        _refused("/p/a", path, "changed since you looked")
    with pytest.raises(scratch_clean.CleanError):            # one that can't go stops the others
        _clean("/p/a", folder, other)
    assert folder.exists() and other.exists()


def test_claudes_own_folders_are_never_offered(host):
    (host.base / "bundled-skills" / "x").mkdir(parents=True)
    (host.base / "bundled-skills" / "x" / "f").write_bytes(b"x" * 9000)
    _age(host.base / "bundled-skills")
    gone = host.conversation("/p/a", GONE)
    (claude_project_dir("/p/a") / f"{GONE}.jsonl").unlink()
    d = asyncio.run(scratch_clean.project(scratch.OTHER))
    assert [i["path"] for i in d["items"]] == [str(gone)] and "isn't here" in d["items"][0]["notes"][0]
    with pytest.raises(scratch_clean.CleanError, match="Claude Code's own"):
        asyncio.run(scratch_clean.clean(scratch.OTHER, [str(host.base / "bundled-skills")]))


def test_a_trash_folder_someone_else_could_read_is_not_used(host):
    folder = host.conversation("/p/a", A)
    (host.tmp / scratch.TRASH).mkdir(mode=0o755)
    _refused("/p/a", folder, "private folder")


# ─── what it warns about ──────────────────────────────────────────────────

def test_a_running_claude_that_works_with_it_is_named(host):
    folder = host.conversation("/p/a", A)
    listed = host.conversation("/p/a", GONE)
    host.conversation("/p/b", B, f"sizes: {listed} 5 GB; ran {folder}/scratchpad/run.sh")
    host.running("/p/b", B)
    host.live["bee"] = [tmux.ClaudeProc(os.getpid(), "idle", "2.1", B)]
    session_meta.note_created("ay", when=1, cwd="/p/a")
    session_meta.note_details("ay", "/p/a", A)
    (folder / "scratchpad" / "repo" / ".git").mkdir(parents=True)
    (folder / "scratchpad" / "repo" / "f").write_text("x")
    _age(folder)
    notes = {i["path"]: " ".join(i["notes"]) for i in _one("/p/a")}
    assert "Claude in bee (running)" in notes[str(folder)] and "Session ay resumes" in notes[str(folder)]
    assert "git checkout (scratchpad/repo)" in notes[str(folder)]
    assert notes[str(listed)] == ""


# ─── other programs' files ────────────────────────────────────────────────

def _loose(host):
    return {g["key"]: g for g in asyncio.run(scratch_clean.loose(str(host.tmp)))["groups"]}


def _leave(host, name, kb=1200):
    (host.tmp / name).mkdir()
    (host.tmp / name / "f").write_bytes(os.urandom(kb * 1000))
    _age(host.tmp / name)


@pytest.mark.parametrize("name, made_as", [
    ("screens_e6d26e5w", "screens_"), ("proof_yngi_ypk", "proof_"), ("tmpvznsug2v", "tmp"), ("tmp.zZGyMyN46k", "tmp."),
    ("menu-1587436", "menu-"), ("px-test-1432975-ThreadId(2)", "px-test-"), ("pip-build-0", "pip-build-"),
    ("notes.txt", "notes.txt"), ("build", "build")])
def test_the_family_of_a_temporary_name(name, made_as):
    assert scratch_clean.family(name) == made_as


def test_loose_files_only_old_ones_not_in_use(host):
    for n in ("old-aaaaaaa1", "old-aaaaaaa2", "used-aaaaaaa1", "said-aaaaaaa1", ".hidden", "x.lock"):
        _leave(host, n)
    (host.tmp / "new-aaaaaaa1").mkdir()
    (host.tmp / "file").write_bytes(b"x" * 20_000)
    (host.tmp / "link").symlink_to("/etc")
    os.utime(host.tmp / "file", (OLD, OLD))
    convo = host.conversation("/p/a", A, f"wrote {host.tmp}/said-aaaaaaa1/f")
    host.running("/p/a", A)
    with subprocess.Popen(["sleep", "30"], cwd=host.tmp / "used-aaaaaaa1") as p:
        try:
            g = _loose(host)
            assert {k: (x["count"], x["blocked"]) for k, x in g.items()} == {"old-": (2, None), scratch_clean.REST: (1, None)}
            for bad in ([], ["used-"], ["old-", "nope"], ["old-aaaaaaa1"]):
                with pytest.raises(scratch_clean.CleanError, match="changed since"):
                    asyncio.run(scratch_clean.clean_loose(str(host.tmp), bad))
            assert asyncio.run(scratch_clean.clean_loose(str(host.tmp), ["old-"]))["moved"] == 2
        finally:
            p.kill()
    assert sorted(x.name for x in host.tmp.iterdir()) == sorted(
        [scratch.TRASH, f"claude-{os.getuid()}", "link", "new-aaaaaaa1", "used-aaaaaaa1", "said-aaaaaaa1", ".hidden", "x.lock", "file"])
    assert convo.exists()
    asyncio.run(scratch_clean.restore(scratch_clean.trash()[0]["id"]))
    assert (host.tmp / "old-aaaaaaa1" / "f").exists() and (host.tmp / "old-aaaaaaa2").exists()
    with pytest.raises(scratch_clean.CleanError, match="of yours"):
        asyncio.run(scratch_clean.loose("/usr"))


@pytest.mark.parametrize("git", [True, False])
@pytest.mark.parametrize("how", ["claude", "job", "nobody"])
def test_what_a_projects_own_tools_leave_is_its_claudes_to_judge(host, git, how):
    """2027-01-02: 14 of 15 GB of "other programs' files" were two test
    tools' of a project whose Claude was at work."""
    proj, notes = host.home / "radio", host.home / "wiki"
    for d in (proj / "tools", notes):
        d.mkdir(parents=True)
        if git:
            subprocess.run(["git", "init", "-q", str(d.parent if d.name == "tools" else d)], check=True)
    (proj / "tools" / "check.py").write_text('import tempfile\nd = tempfile.mkdtemp(prefix="shots_")\n')
    (proj / "tools" / "run.sh").write_text("T=/tmp/bench-run.$$\nmkdir $T-screens_x\n")
    # Notes that mention it, in a project whose Claude is running too.
    (notes / "LOG.md").write_text("cleaned `/tmp/shots_*` up, and `/tmp/shots_*` again\n" * 9)
    (notes / "gc.sh").write_text("myshots_=1; echo shots_done\n")
    host.running(str(notes), B)
    if how == "claude":
        (host.home / ".claude" / "sessions" / f"{os.getppid()}.json").write_text(json.dumps(
            {"pid": os.getppid(), "procStart": tmux._proc_start_time(os.getppid()), "sessionId": A, "cwd": str(proj)}))
        host.live["radio"] = [tmux.ClaudeProc(os.getppid(), "idle", "2.1", A)]
    elif how == "job":
        (host.home / ".claude" / "jobs" / "b68c0aaf").mkdir(parents=True)
        (host.home / ".claude" / "jobs" / "b68c0aaf" / "state.json").write_text(json.dumps({"cwd": str(proj), "state": "working"}))
    session_meta.note_created("radio", when=1, cwd=str(proj))
    for n in ("shots_aaaaaaa1", "shots_aaaaaaa2", "shots_aaaa_aa3", "bench-run.4711", "other-aaaaaaa1"):
        _leave(host, n)
    g = _loose(host)
    assert g["other-"]["blocked"] is None and g["other-"]["notes"] == []
    if how == "nobody":
        assert g["shots_"]["blocked"] is None and g["shots_"]["notes"] == ["Made by tools/check.py in radio."]
        return
    assert "Made by tools/check.py in radio, where Claude is at work" in g["shots_"]["blocked"]
    assert g["shots_"]["count"] == 3 and g["shots_"]["ask"] == ("radio" if how == "claude" else None)
    assert "tools/run.sh" in g["bench-run."]["blocked"]
    with pytest.raises(scratch_clean.CleanError, match="at work"):
        asyncio.run(scratch_clean.clean_loose(str(host.tmp), ["other-", "shots_"]))
    assert (host.tmp / "shots_aaaaaaa1").exists() and (host.tmp / "other-aaaaaaa1").exists()
    if how == "claude":                      # and the request to that Claude names them
        drafts.reset()
        asyncio.run(scratch_clean.ask("radio"))
        text = drafts.get("radio")
        assert f"{host.tmp}/shots_*" in text and "left by tools/check.py" in text and "other-" not in text
        drafts.reset()


def test_when_a_busy_project_cant_be_searched_nothing_is_offered(host, monkeypatch):
    (host.home / "radio").mkdir()
    host.running(str(host.home / "radio"), A)
    _leave(host, "shots_aaaaaaa1")

    async def fails(*_a):
        return None
    monkeypatch.setattr(scratch_clean, "_makers", fails)
    assert "couldn't check whether radio" in _loose(host)["shots_"]["blocked"]


# ─── which project is which ───────────────────────────────────────────────

def test_worktrees_and_subfolders_of_a_busy_project_are_refused_too(host):
    main = host.home / "radio"
    main.mkdir()
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null"}
    for args in (["init", "-q"], ["-c", "user.name=a", "-c", "user.email=a@b", "commit", "-q", "--allow-empty", "-m", "x"],
                 ["worktree", "add", "-q", str(host.home / "radio-fix")]):
        subprocess.run(["git", "-C", str(main), *args], env=env, check=True, capture_output=True)
    (main / "sub").mkdir()
    gone = main / ".claude" / "worktrees" / "agent-1"
    host.running(str(main), GONE)
    for cwd, cid in ((host.home / "radio-fix", A), (main / "sub", B), (gone, "22222222-2222-4333-8444-555555555555")):
        _refused(str(cwd), host.conversation(str(cwd), cid), "running in this project")
    other = host.home / "radio-two"
    other.mkdir()
    _clean(str(other), host.conversation(str(other), "33333333-2222-4333-8444-555555555555"))


def test_a_claude_with_its_own_config_folder_counts(host, tmp_path):
    folder = host.conversation("/p/a", A)
    conf = tmp_path / "other-claude"
    (conf / "sessions").mkdir(parents=True)
    with subprocess.Popen(["sleep", "30"], env={"PATH": "/usr/bin", "CLAUDE_CONFIG_DIR": str(conf)}) as p:
        try:
            (conf / "sessions" / f"{p.pid}.json").write_text(json.dumps(
                {"pid": p.pid, "procStart": tmux._proc_start_time(p.pid), "sessionId": A, "cwd": "/p/elsewhere"}))
            _refused("/p/a", folder, "running Claude is on this conversation")
        finally:
            p.kill()


def test_an_entry_is_only_taken_away_when_empty(host):
    folder = host.conversation("/p/a", A)
    _clean("/p/a", folder)
    (d, _rec), = scratch_clean._entries()
    scratch_clean._drop(d)
    assert len(scratch_clean.trash()) == 1 and os.path.isdir(os.path.join(d, "0"))


def test_not_deleted_while_being_restored(host, monkeypatch):
    folder = host.conversation("/p/a", A)
    _clean("/p/a", folder)
    t, = scratch_clean.trash()
    real = scratch_clean._restore

    def slow(entry):
        time.sleep(0.3)
        return real(entry)
    monkeypatch.setattr(scratch_clean, "_restore", slow)

    async def both():
        back = asyncio.create_task(scratch_clean.restore(t["id"]))
        await asyncio.sleep(0.1)
        await scratch_clean.delete(t["id"])
        with pytest.raises(scratch_clean.CleanError, match="already"):
            await scratch_clean.restore(t["id"])
        return await back
    assert asyncio.run(both())["restored"] == 1 and folder.exists() and scratch_clean._deleting == {}


# ─── asking a running Claude ──────────────────────────────────────────────

def test_the_request_goes_in_an_empty_prompt_box_only(host):
    folder = host.conversation("/p/a", A)
    session_meta.note_created("a", when=1, cwd="/p/a")
    drafts.reset()
    with pytest.raises(scratch_clean.CleanError, match="No Claude"):
        asyncio.run(scratch_clean.ask("a"))
    host.live["a"] = [tmux.ClaudeProc(1, "idle", "2.1", A)]
    drafts.put("a", "half a thought")
    with pytest.raises(scratch_clean.CleanError, match="prompt box already"):
        asyncio.run(scratch_clean.ask("a"))
    assert drafts.get("a") == "half a thought"
    drafts.put("a", "")
    asyncio.run(scratch_clean.ask("a"))
    text = drafts.get("a")
    assert str(folder) in text and "wait for my OK" in text and "Delete nothing before that" in text
    assert folder.exists()
    second = host.conversation("/p/a", B)              # asked again before it was sent: brought up to date …
    asyncio.run(scratch.refresh(force=True))
    asyncio.run(scratch_clean.ask("a"))
    assert str(second) in drafts.get("a")
    drafts.put("a", drafts.get("a") + " and be quick")  # … unless you changed it
    with pytest.raises(scratch_clean.CleanError, match="prompt box already"):
        asyncio.run(scratch_clean.ask("a"))
    assert drafts.get("a").endswith("and be quick")
    drafts.reset()
