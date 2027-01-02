"""A session's own start command (harness.py): saved with the session, used
whenever it starts, and understood by the idle check."""
from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
import signal
import subprocess
import tempfile
import time

import pytest
from fastapi.testclient import TestClient

from ccpipe import claude_update, config as app_config, harness, lifecycle, proctree, session_meta, tmux

SID = "29bf1932-18d1-472e-bec2-c3a4e853c23d"


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv(session_meta.META_FILE_ENV, str(tmp_path / "meta.json"))
    monkeypatch.setenv("CCPIPE_STICKY_FILE", str(tmp_path / "sticky.json"))
    monkeypatch.setenv(app_config.CONFIG_FILE_ENV, str(tmp_path / "config.json"))
    monkeypatch.setenv("SHELL", "/bin/bash")
    app_config.reset_cache()
    yield tmp_path
    app_config.reset_cache()


@pytest.mark.parametrize("text", [None, "", "  ", "claude", " claude "])
def test_nothing_or_claude_is_the_default(text):
    assert harness.clean(text) is None


@pytest.mark.parametrize("text", ["gemini-code", "qwen4", "claude --model opus", "FOO=bar qwen4 --fast",
                                  "~/bin/mine --name 'two words'"])
def test_one_command_with_arguments_is_kept_as_written(text):
    assert harness.clean(f" {text} ") == text


@pytest.mark.parametrize("text", ["a; rm -rf x", "a && b", "a | b", "a $(b)", "a `b`", "a > f", "a\nb", "a\x1b[2J",
                                  "'open", "-x", "FOO=bar", "x" * 201, 5, ["a"]])
def test_anything_but_one_command_is_refused(text):
    with pytest.raises(ValueError):
        harness.clean(text)


def test_the_line_runs_it_in_an_interactive_shell(state):
    words = shlex.split(harness.line("FOO='a b' qwen4 --name 'x y'", f"--resume {SID}"))
    assert words[:2] == ["/bin/bash", "-ic"]
    assert words[2] == f": ccpipe-harness; FOO='a b' qwen4 --name 'x y' --resume {SID}" + harness._STAY


def test_a_shell_without_that_syntax_gets_just_the_command(state, monkeypatch):
    monkeypatch.setenv("SHELL", "/usr/bin/fish")
    assert shlex.split(harness.line("qwen4", "--continue")) == [
        "/usr/bin/fish", "-ic", ": ccpipe-harness; qwen4 --continue"]


def test_claude_with_options_of_its_own_keeps_ccpipes_settings(state):
    words = shlex.split(harness.line("claude --model opus", "--continue"))
    assert words[0] == "claude" and words[-3:] == ["--model", "opus", "--continue"]
    assert "--settings" in words                    # the status-line recorder
    assert harness.line(None, "--continue").startswith("claude ")
    # Another command brings its own --settings (gemini-code does): no second one.
    assert "--settings" not in harness.line("qwen4", "--continue")


def test_what_a_session_is_resumed_with(state, monkeypatch):
    monkeypatch.setattr(lifecycle, "_transcript_exists", lambda cwd, cid: cid == SID)
    assert f"qwen4 --resume {SID}" in lifecycle.resume_command("/p", SID, command="qwen4")
    # The transcript is gone: the latest conversation there.
    assert "qwen4 --continue" in lifecycle.resume_command("/p", SID.replace("2", "3"), command="qwen4")
    # Never seen with a conversation: it may be no Claude at all.
    line = lifecycle.resume_command("/p", None, shell=True, command="aider")
    assert " aider;" in line and "--continue" not in line


def test_it_is_remembered_renamed_and_offered(state):
    session_meta.note_created("a", when=100, cwd="/p/a")
    session_meta.set_harness("a", "qwen4")
    harness.remember("gemini-code")
    harness.remember("gemini-code")
    session_meta.rename("a", "b")
    assert lifecycle.resumable("b").harness == "qwen4"
    assert harness.known() == [{"command": "gemini-code", "sessions": []}, {"command": "qwen4", "sessions": ["b"]}]
    session_meta.set_harness("b", None)
    assert lifecycle.resumable("b").harness is None


def test_a_command_edited_into_the_state_file_is_checked_too(state):
    (state / "meta.json").write_text(json.dumps({"a": {"cwd": "/p", "harness": "x; rm -rf /"}}))
    (state / "config.json").write_text(json.dumps({"sessions": {"harnesses": ["ok", "a | b", 7, "ok"]}}))
    assert "harness" not in session_meta.load()["a"]
    assert app_config.load().sessions.harnesses == ["ok"]


# ─── the idle check ───────────────────────────────────────────────────────

def _table(*procs):
    made = {}
    kids: dict[int, list[int]] = {}
    for pid, ppid, comm, argv in procs:
        p = proctree.Proc(pid=pid, ppid=ppid, comm=comm, start=1.0, cpu=0.0)
        p.__dict__["argv"] = argv
        made[pid] = p
        kids.setdefault(ppid, []).append(pid)
    return proctree.Table(made, kids)


SHELL = (10, 1, "bash", ["bash", "-c", "…"])
MARKED = (11, 10, "bash", ["/bin/bash", "-ic", ": ccpipe-harness; gemini-code --continue"])
BRIDGE = (12, 11, "gateway", ["python3", "/x/gateway", "code"])
CLAUDE = (13, 12, "claude", ["claude", "--model", "neon"])


def test_what_the_command_puts_before_claude_is_not_something_running():
    assert lifecycle.running_in([10], _table(SHELL, MARKED, BRIDGE, CLAUDE))[0] is None


def test_a_task_of_that_claude_still_counts():
    task = (14, 13, "bash", ["bash", "-c", "source /h/.claude/shell-snapshots/s.sh && eval 'make'"])
    assert lifecycle.running_in([10], _table(SHELL, MARKED, BRIDGE, CLAUDE, task))[0] == "running a command"


def test_a_server_next_to_it_still_counts():
    server = (15, 10, "node", ["node", "server.js"])
    assert lifecycle.running_in([10], _table(SHELL, MARKED, BRIDGE, CLAUDE, server))[0] == "running node"


def test_without_a_claude_it_is_running_something():
    # Still loading its model, or not a Claude at all: nothing says it is idle.
    loading = (12, 11, "ssh", ["ssh", "gpu"])
    assert lifecycle.running_in([10], _table(SHELL, MARKED, loading))[0] == "running ssh"
    assert lifecycle.running_in([10], _table(SHELL, MARKED))[0] == "running its start command"


def test_the_same_program_started_by_hand_is_left_running():
    typed = (12, 10, "gateway", ["python3", "/x/gateway", "code"])
    assert lifecycle.running_in([10], _table(SHELL, typed, CLAUDE))[0] == "running gateway"


# ─── on another model, with no start command saved ────────────────────────

def _env(monkeypatch, url):
    monkeypatch.setattr(tmux, "_read_env", lambda pid, name: url if name == "ANTHROPIC_BASE_URL" else "")


@pytest.mark.parametrize("url, host", [
    ("http://127.0.0.1:37373", "127.0.0.1"), ("http://llm.lan:8080/v1", "llm.lan"),
    ("", None), ("https://api.anthropic.com", None), ("https://anthropic.com.evil.example", "anthropic.com.evil.example")])
def test_other_service(monkeypatch, url, host):
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    _env(monkeypatch, url)
    assert tmux.other_service(5) == host


def test_a_service_ccpipe_itself_is_set_to_is_not_another_one(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://gateway.lan")
    _env(monkeypatch, "http://gateway.lan")
    assert tmux.other_service(5) is None


@pytest.mark.parametrize("saved, stops", [(None, False), ("qwen4", True)])
def test_it_is_idle_stopped_only_once_it_has_a_start_command(state, monkeypatch, saved, stops):
    """Stopped without one it would come back as plain claude, on your plan."""
    old = time.time() - 50 * 3600
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    monkeypatch.setattr(lifecycle, "_started", 0.0)
    for d in (lifecycle._busy_at, lifecycle._cpu_prev, lifecycle._status):
        d.clear()
    _env(monkeypatch, "http://llm.lan:8080")
    session_meta.note_created("s", when=int(old), cwd="/p/s")
    session_meta.set_harness("s", saved)
    stopped: list[str] = []

    async def sessions():
        return [tmux.TmuxSession(name="s", windows=1, attached=False, created=int(old), activity=int(old), clients=0)], True

    async def roots():
        return {"s": [10]}

    async def panes():
        return {"s": ("/p/s", "✳ x")}

    async def states():
        return {"s": ("idle", 0)}

    async def procs():
        return {"s": [tmux.ClaudeProc(13, "idle", "2.1.316", SID)]}

    async def nothing(*_a, **_k):
        return None

    async def jobs(_n):
        return []

    async def sid(_n):
        return SID, "/p/s"

    async def stop(name, reason="stopped"):
        stopped.append(name)

    for mod, name, fn in ((tmux, "list_sessions_checked", sessions), (tmux, "session_roots", roots),
                          (tmux, "active_panes", panes), (tmux, "claude_states", states), (tmux, "claude_procs", procs),
                          (tmux, "capture_screen", nothing), (tmux, "attached_jobs", jobs),
                          (tmux, "claude_sid_and_cwd", sid), (lifecycle, "stop", stop)):
        monkeypatch.setattr(mod, name, fn)
    monkeypatch.setattr(lifecycle.attention, "claude_states", states)
    monkeypatch.setattr(proctree, "snapshot", lambda: _table((10, 1, "bash", ["bash"]), (13, 10, "claude", ["claude"])))
    asyncio.run(lifecycle.tick())
    st = lifecycle.status()["s"]
    assert (stopped == ["s"]) is stops
    assert st["elsewhere"] == (None if saved else "llm.lan")
    if not saved:
        assert st["stops_at"] is None


def test_nor_restarted_for_an_update_without_one(monkeypatch):
    s = tmux.TmuxSession(name="s", windows=1, attached=False, created=1, activity=1, clients=0)
    life = {"busy": None, "reasons": [], "idle_since": 1, "elsewhere": "llm.lan"}
    for manual in (False, True):
        why = claude_update.blocked_reason(s, [tmux.ClaudeProc(13, "idle", "2.1.316", SID)], 1, life,
                                           {"cwd": "/p"}, time.time(), manual)
        assert "llm.lan" in why and "start command" in why


# ─── for real ─────────────────────────────────────────────────────────────

needs_tmux = pytest.mark.skipif(not (shutil.which("tmux") and os.path.exists("/bin/bash")), reason="needs tmux and bash")


@pytest.fixture
def shell(state, monkeypatch):
    """A home whose shell has a function that starts (a stand-in) claude."""
    home = state / "home"
    (home / "bin").mkdir(parents=True)
    (home / "work").mkdir()
    (home / "bin" / "claude").write_text(
        f'#!/bin/bash\nprintf "%s|%s\\n" "$MODEL_FROM" "$*" >> {home}/started\nwhile :; do sleep 0.2; done\n')
    (home / "bin" / "claude").chmod(0o755)
    (home / ".bashrc").write_text(
        f'[[ $- != *i* ]] && return\nPATH={home}/bin:$PATH\nfakecode() {{ MODEL_FROM=fake claude --model fake "$@"; }}\n')
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CCPIPE_FS_ROOT", str(home))
    # A tmux server of this home's own: its panes get the server's HOME.
    d = tempfile.mkdtemp(prefix="ccl", dir="/tmp")
    monkeypatch.setenv("TMUX_TMPDIR", d)
    monkeypatch.delenv("TMUX", raising=False)
    env = {**os.environ}
    subprocess.run(["tmux", "-f", "/dev/null", "new-session", "-d", "-s", "keep", "sleep 600"], check=True, env=env)
    tmux.invalidate_list_sessions_cache()
    yield home
    tmux.invalidate_list_sessions_cache()
    subprocess.run(["tmux", "kill-server"], env=env, capture_output=True)
    shutil.rmtree(d, ignore_errors=True)


def _wait(cond, seconds=15):
    end = time.time() + seconds
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.1)
    return False


@needs_tmux
def test_a_shell_function_starts_it_and_leaves_a_prompt(shell):
    log = shell / "started"

    async def go():
        assert not await harness.missing("fakecode") and not await harness.missing("fakecode --x")
        assert await harness.missing("fakecod")
        session_meta.note_created("hx", cwd=str(shell / "work"))
        session_meta.set_harness("hx", "fakecode")
        try:
            await lifecycle.resume("hx")
            assert await asyncio.to_thread(_wait, log.exists)
            assert log.read_text() == "fake|--model fake\n"
            roots = (await tmux.session_roots())["hx"]
            table = proctree.snapshot()
            found, pids = lifecycle.running_in(roots, table)
            assert found is None and lifecycle.has_claude(roots, table, None), [table.procs[p].argv for p in pids]
            # Ctrl+Z, again and again: it is still there, running, in the foreground.
            claude = table.claudes_under(roots[0])[0]
            for how in ("key", "key", "stop", "key"):
                if how == "key":
                    subprocess.run(["tmux", "send-keys", "-t", "hx", "C-z"], check=True)
                else:                                  # a program that stops itself
                    os.kill(claude, signal.SIGSTOP)
                await asyncio.sleep(0.6)
                with open(f"/proc/{claude}/stat") as f:
                    state_, _ppid, pgrp, _sid, _tty, tpgid = f.read().rsplit(")", 1)[1].split()[:6]
                assert state_ != "T" and pgrp == tpgid
            # Claude ends: the pane is left at a shell, like any other session's.
            os.kill(claude, 15)
            assert await asyncio.to_thread(_wait, lambda: proctree.snapshot().procs[roots[0]].argv == ["/bin/bash", "-i"])
        finally:
            await tmux.kill_session("hx")

    asyncio.run(go())


@needs_tmux
def test_the_api_saves_it_and_refuses_what_cannot_work(shell):
    from ccpipe import auth
    from ccpipe.main import app
    for dep in (auth.require_auth, auth.require_csrf, auth.require_same_origin):
        app.dependency_overrides[dep] = lambda: None
    session_meta.note_created("s", when=100, cwd=str(shell / "work"))
    try:
        c = TestClient(app)
        r = c.post("/api/sessions/s/harness", json={"command": "fakecode"})
        assert r.status_code == 200 and r.json() == {"harness": "fakecode"}
        for bad, word in (("fakecod", "doesn't know"), ("a; b", "one command")):
            r = c.post("/api/sessions/s/harness", json={"command": bad})
            assert r.status_code == 400 and word in r.json()["detail"]
        assert session_meta.load()["s"]["harness"] == "fakecode"
        items = c.get("/api/harnesses").json()["items"]
        assert items == [{"command": "fakecode", "sessions": ["s"]}]
        assert c.post("/api/sessions/s/harness", json={"command": ""}).json() == {"harness": None}
        assert c.post("/api/sessions/none/harness", json={"command": ""}).status_code == 404
        assert c.post("/api/sessions/s/awake", json={"awake": True}).json() == {"awake": True}
        assert c.post("/api/sessions/none/awake", json={"awake": True}).status_code == 404
        stopped = c.get("/api/sessions/remembered").json()
        assert stopped[0]["awake"] is True and stopped[0]["harness"] is None
    finally:
        app.dependency_overrides.clear()
