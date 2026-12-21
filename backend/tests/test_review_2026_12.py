"""The review of 2026-12-21, outside archive.py: update restarts,
priorities, dropped connections, whose replies are spoken."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import time
from pathlib import Path

import pytest
from fastapi import WebSocketDisconnect

from ccpipe import attention, claude_update, lifecycle, priority, proctree, tmux
from ccpipe import ws as wsmod

from .test_claude_update import SID, _proc, ready, world  # noqa: F401
from .test_priority import cgroups  # noqa: F401

P = proctree.Proc


def _s(clients=0, activity=1):
    return tmux.TmuxSession(name="old", windows=1, attached=clients > 0, created=1, activity=activity, clients=clients)


def _why(r, s, manual, running=None, **life):
    return claude_update.blocked_reason(s, [_proc()], 1, {**r["life"], **life}, r["meta"], r["now"], manual, running)


# ── update restarts ─────────────────────────────────────────────────────

def test_an_open_terminal_does_not_hide_what_is_running():
    t = proctree.Table({10: P(10, 1, "bash", 0, 0), 11: P(11, 10, "claude", 0, 0), 12: P(12, 10, "node", 0, 0)},
                       {10: [11, 12]})
    now = time.time()
    got = lifecycle.busy_reasons(_s(clients=1, activity=int(now)), [10], t, None, now, 1.0, "idle")
    assert got == ["open in a terminal", "recent output", "running node"]
    assert lifecycle.busy_reason(_s(clients=1), [10], t, None, now, 1.0, "idle") == "open in a terminal"


def test_a_restart_asked_for_spares_a_dev_server(ready):
    opened = _s(clients=1)
    assert _why(ready, opened, True) is None
    # By the last idle check, or by a look right now:
    assert _why(ready, opened, True, busy="open in a terminal",
                reasons=["open in a terminal", "running node"]) == "running node"
    assert _why(ready, opened, True, running="running node") == "running node"
    assert "CPU" in _why(ready, opened, True, reasons=["recent output", "using CPU (40% of a core)"])


def test_an_automatic_restart_looks_again_at_what_the_idle_check_missed(ready):
    assert _why(ready, _s(), False) is None
    assert _why(ready, _s(clients=1), False) == "open in a terminal"            # opened since
    assert "10 minutes" in _why(ready, _s(activity=int(ready["now"]) - 30), False)
    assert _why(ready, _s(), False, running="running make") == "running make"


def test_the_survey_looks_at_the_processes_itself(world, monkeypatch):
    t = proctree.Table({10: P(10, 1, "bash", 0, 0), 11: P(11, 10, "make", 0, 0)}, {10: [11]})
    monkeypatch.setattr(claude_update.proctree, "snapshot", lambda: t)
    assert asyncio.run(claude_update.survey())["old"]["blocked"] == "running make"


def test_a_failed_look_forgets_nothing(world, monkeypatch):
    cfg, restarted, _ = world
    cfg.sessions.auto_update = True
    asyncio.run(claude_update._pass())
    assert restarted == ["old"]

    async def unknown(fresh=False):
        return None

    with monkeypatch.context() as mp:
        mp.setattr(claude_update, "installed_version", unknown)
        asyncio.run(claude_update._pass())
        with pytest.raises(lifecycle.LifecycleError) as e:
            asyncio.run(claude_update.restart("old", manual=True))
        assert e.value.status == 503
    asyncio.run(claude_update._pass())
    assert restarted == ["old"]                                # still remembered as tried


# ── priorities ──────────────────────────────────────────────────────────

@pytest.fixture
def sleeper():
    p = subprocess.Popen(["sleep", "30"])
    yield p.pid
    p.kill()
    p.wait()


def _adj(pid):
    return int(Path(f"/proc/{pid}/oom_score_adj").read_text())


def test_a_normal_sessions_claude_is_not_left_first_to_be_killed(sleeper, monkeypatch):
    base = _adj(os.getpid())
    if base >= priority.BG_OOM_ADJ:
        pytest.skip("this process is itself preferred for killing")
    Path(f"/proc/{sleeper}/oom_score_adj").write_text(str(priority.BG_OOM_ADJ))      # born under a background scope
    monkeypatch.setattr(proctree, "snapshot", lambda: proctree.Table({sleeper: P(sleeper, 1, "claude", 0, 0)}))
    priority._unmark({sleeper: "bg"}, {"bg"})
    assert _adj(sleeper) == priority.BG_OOM_ADJ                # its session is a background one
    priority._unmark({sleeper: "normal"}, {"bg"})
    assert _adj(sleeper) == base


def test_a_scope_whose_pane_is_gone_is_put_back(cgroups, sleeper, monkeypatch):
    add, _ = cgroups
    name = "tmux-spawn-11111111-aaaa-bbbb-cccc-00000000000{}.scope"
    kept = add(10, name.format(1), weight=priority.BG_WEIGHT)              # a background session's, in use
    gone = add(20, name.format(2), weight=priority.BG_WEIGHT)              # pane closed, a job runs on in it
    other = add(30, name.format(3), weight=priority.BG_WEIGHT)             # a pane of another tmux server
    plain = add(40, name.format(4), weight=100)
    (gone / "cgroup.procs").write_text(str(sleeper))
    (other / "cgroup.procs").write_text("1")
    monkeypatch.setattr(priority, "_child_of_tmux", lambda pid: pid == 1)
    background, restore, _ = priority._survey({"work": [10]}, {"work"}, set())
    assert background == {"work": [kept]} and restore == [gone]
    # One we changed counts even without the marker; one that is off limits never does.
    priority._ours.add(str(plain))
    never = {"/" + str(gone.relative_to(priority.CGROUP_ROOT))}
    assert priority._survey({"work": [10]}, {"work"}, never)[1] == [plain]


def test_child_of_tmux_is_about_the_parent(sleeper):
    assert priority._child_of_tmux(sleeper) is False and priority._child_of_tmux(2**22 + 1) is False


# ── a client that goes away ─────────────────────────────────────────────

@pytest.mark.parametrize("gone", wsmod._GONE)
def test_a_dropped_connection_is_not_an_error(monkeypatch, caplog, gone):
    h = wsmod.WsHandler.__new__(wsmod.WsHandler) if hasattr(wsmod, "WsHandler") else None
    if h is None:
        cls = next(c for c in vars(wsmod).values() if isinstance(c, type) and hasattr(c, "_pty_lifecycle"))
        h = cls.__new__(cls)

    class Gone:
        async def send_bytes(self, data):
            raise gone(1006)

        async def close(self, **k):
            raise RuntimeError("already closed")

    async def send_json(_m):
        raise WebSocketDisconnect(code=1006)

    h.ws, h.pty_proc, h.send_json = Gone(), None, send_json

    async def pump(_pty, _on):
        await h._send_pty(b"output")

    monkeypatch.setattr(wsmod, "pump", pump)

    async def go():
        h.send_lock = asyncio.Lock()
        h.counters = type("C", (), dict(bytes_read_pty=0, bytes_sent_ws=0, frames_forwarded=0,
                                        send_failures=0, bytes_lost=0))()
        h.forward_pty_to_ws = None
        await h._pty_lifecycle()

    with caplog.at_level(logging.INFO, logger="ccpipe.ws"):
        asyncio.run(go())
    assert caplog.records == [] and h.counters.send_failures == 1 and h.counters.bytes_lost == 6


# ── whose replies are spoken ────────────────────────────────────────────

def test_the_voice_follows_the_sessions_claude(monkeypatch, tmp_path):
    now = {"sid": None}

    async def sid(_s):
        return now["sid"]

    async def cwd(_s):
        return str(tmp_path)

    monkeypatch.setattr(tmux, "claude_session_id", sid)
    monkeypatch.setattr(tmux, "session_cwd", cwd)
    monkeypatch.setattr(wsmod, "TTS_SCOPE_EVERY_S", 0.01)

    def rec(s, d=tmp_path, ts="9999"):
        return {"sessionId": s, "cwd": str(d), "timestamp": ts}

    async def go():
        scope = await wsmod._build_tts_filter("s")
        # No Claude yet (just resumed): by directory.
        assert scope(rec("a")) and scope(rec("b", tmp_path / "sub")) and not scope(rec("a", "/elsewhere"))
        task = asyncio.create_task(scope.follow())
        now["sid"] = "a"
        await asyncio.sleep(0.1)
        assert scope(rec("a")) and not scope(rec("b"))
        now["sid"] = "b"                                       # /clear: a new conversation, same process
        await asyncio.sleep(0.1)
        assert scope(rec("b")) and not scope(rec("a")) and not scope(rec("b", ts="0001"))
        now["sid"] = None                                      # Claude quit: not back to "anyone in here"
        await asyncio.sleep(0.05)
        assert not scope(rec("c"))
        task.cancel()

    asyncio.run(go())


# ── what the frontend's build needs ─────────────────────────────────────

def test_the_installer_asks_for_the_node_the_build_needs():
    root = Path(__file__).resolve().parents[2]
    pkg = json.loads((root / "frontend" / "package.json").read_text())
    assert pkg["engines"]["node"] == "^20.19.0 || >=22.12.0"
    sh = (root / "scripts" / "install.sh").read_text()
    line = next(x for x in sh.splitlines() if x.startswith("node -e"))
    code = line.split("'")[1]
    for version, ok in (("18.20.0", False), ("20.11.1", False), ("20.19.0", True), ("21.7.0", False),
                        ("22.5.0", False), ("22.12.0", True), ("23.0.0", True), ("26.15.1", True)):
        js = code.replace("process.versions.node", json.dumps(version))
        assert (subprocess.run(["node", "-e", js]).returncode == 0) is ok, version
