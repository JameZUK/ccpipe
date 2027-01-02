"""What needs looking after on this machine (host.py)."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time

import pytest

from ccpipe import archive, host, notify, scratch, scratch_clean, units

GB = host.GB


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    for k, v in (("_units", []), ("_units_at", -1e9), ("_measuring", None),
                 ("_measured", {"at": None, "reclaim": [], "repos": []})):
        monkeypatch.setattr(host, k, v)
    monkeypatch.setattr(host, "_failed_units", lambda: [])
    monkeypatch.setattr(host, "reboot", lambda: None)
    monkeypatch.setattr(host, "disks", lambda: [])
    return tmp_path


@pytest.mark.parametrize("free, total, level", [
    (50, 200, "ok"), (19, 200, "warn"), (9, 200, "bad"),
    (100, 4000, "ok"), (19, 4000, "warn"), (9, 4000, "bad"),          # a big disk isn't low at 10%
    (4, 32, "ok"), (3, 32, "warn"), (1, 32, "bad")])
def test_when_a_disk_is_low(free, total, level):
    assert host._level(free * GB, total * GB) == level


def test_each_disk_once_and_no_ram_disk(monkeypatch):
    table = [("/", "btrfs", "/dev/sda2"), ("/home", "btrfs", "/dev/sda2"), ("/tmp", "tmpfs", "tmpfs"),
             ("/data", "ext4", "/dev/sdb1")]
    monkeypatch.setattr(archive, "_mount_table", lambda: table)
    monkeypatch.setattr(scratch, "_tmp_dirs", lambda: ["/tmp", "/data/tmp"])
    monkeypatch.setattr(host.Path, "home", classmethod(lambda cls: cls("/home/me")))
    monkeypatch.setattr(host, "state_dir", lambda: host.Path("/home/me/.local"))
    real = os.statvfs
    monkeypatch.setattr(os, "statvfs", lambda p: real("/"))
    assert [d["path"] for d in host.disks()] == ["/", "/data/tmp"]


def test_what_grew_is_measured_against_about_a_day_before():
    now = time.time()
    at = lambda h, **parts: {"at": now - h * 3600, "parts": {k: v * GB for k, v in parts.items()}}
    samples = [at(72, a=0, b=0), at(25, a=10, b=5, c=3), at(6, a=29, b=5, c=3), at(0, a=30, b=5, c=1, new=2)]
    g = host.grew(samples)
    assert abs(g["since"] - (now - 25 * 3600)) < 2
    assert [(p["what"], p["bytes"] // GB) for p in g["parts"]] == [("a", 20), ("new", 2)]
    assert host.grew(samples[-1:]) is None and host.grew([at(0.1, a=1), at(0, a=9)]) is None


def test_it_tells_once_per_step_down_and_again_after_it_was_better(state, monkeypatch):
    told, free = [], [50]

    async def push(title, body, *, urgent=False):
        told.append((title, urgent, body))

    async def measure():
        now = time.time()
        samples = [{"at": now - 86400, "parts": {"x (scratch)": 0}}, {"at": now, "parts": {"x (scratch)": 3 * GB}}]
        host._update(lambda d: d.update(samples=samples))
    monkeypatch.setattr(notify, "host", push)
    monkeypatch.setattr(host, "measure", measure)
    monkeypatch.setattr(host, "disks", lambda: [
        {"path": "/", "total": 200 * GB, "free": int(free[0] * GB), "level": host._level(int(free[0] * GB), 200 * GB)}])

    def at(n):
        free[0] = n
        asyncio.run(host._check_disks())
        out, told[:] = [t[:2] for t in told], []
        return out
    assert at(50) == []
    free[0] = 19
    asyncio.run(host._check_disks())
    assert told == [("Disk space is low", False, "19.0 GB free of 200.0 GB. Grew most: x (scratch) +3.0 GB.")]
    told.clear()
    assert at(18) == [] and at(20.5) == [] and at(19) == []          # around the line: not again
    assert at(9) == [("Disk nearly full", True)]
    assert at(10.5) == [] and at(9) == []
    assert at(40) == []                                              # much better …
    assert at(19) == [("Disk space is low", False)]                  # … so it is news again
    assert json.loads((state / "state" / "ccpipe" / "host.json").read_text())["told"] == {"/": "warn"}


def test_a_failed_unit_says_why_and_that_its_project_is_archived(monkeypatch, tmp_path):
    f = tmp_path / "gc.service"
    f.write_text("[Service]\nExecStart=/p/lyra/tools/gc.sh\n")
    listed = {"user": [{"unit": "gc.service"}], "system": [{"unit": "web.service"}]}
    monkeypatch.setattr(units, "_systemctl", lambda scope, *a: json.dumps(listed[scope]))
    monkeypatch.setattr(units, "show", lambda scope, names, *p: {
        "user": {"gc.service": {"Description": "Clean-up", "Result": "exit-code", "ExecMainStatus": "203",
                                "TriggeredBy": "gc.timer", "FragmentPath": str(f)}},
        "system": {"web.service": {"Description": "web.service", "Result": "oom-kill", "ExecMainStatus": "9"}}}[scope])
    monkeypatch.setattr(archive, "holder", lambda p: "/p/lyra" if p.startswith("/p/lyra") else None)
    gc, web = host._failed_units()
    assert gc["detail"] == "Clean-up. Its program could not be started" and "lyra, which is archived" in gc["fix"]
    assert gc["command"] == "systemctl --user disable --now gc.timer"
    assert web["detail"] == "It was ended because memory ran out" and web["command"] == "journalctl -u web.service -n 30"


def test_reboot_needed_only_where_there_are_kernels(monkeypatch, tmp_path):
    kernel = os.uname().release
    real = os.path.isdir
    base = tmp_path / "modules"
    monkeypatch.setattr(os.path, "exists", lambda p: p != "/run/reboot-required" and os.access(p, os.F_OK))
    monkeypatch.setattr(os.path, "isdir", lambda p: real(str(p).replace("/usr/lib/modules", str(base))))
    scandir = os.scandir
    monkeypatch.setattr(os, "scandir", lambda p: scandir(str(p).replace("/usr/lib/modules", str(base))))
    monkeypatch.setattr(os.path, "join", lambda a, *b, j=os.path.join: j(a, *b))
    base.mkdir()
    assert host.reboot() is None                                     # a container: no kernels at all
    (base / "9.9.9-new").mkdir()
    (base / "9.9.9-new" / "modules.dep").write_text("")
    assert "9.9.9-new" in host.reboot()["detail"]
    (base / kernel).mkdir()
    assert host.reboot() is None


def test_ignoring_an_alert(state, monkeypatch):
    alert = {"key": "unit:user:x.service", "level": "warn", "text": "x.service failed"}
    monkeypatch.setattr(host, "_failed_units", lambda: [alert])
    monkeypatch.setattr(host, "disks", lambda: [{"path": "/", "total": 200 * GB, "free": GB, "level": "bad"}])
    s = asyncio.run(host.snapshot())
    assert s["level"] == "bad" and [a["key"] for a in s["alerts"]] == ["disk:/", "unit:user:x.service"]
    asyncio.run(host.ignore("unit:user:x.service", True))
    s = asyncio.run(host.snapshot())
    assert [a["key"] for a in s["alerts"]] == ["disk:/"]
    assert s["ignored"] == [{"key": "unit:user:x.service", "text": "x.service failed"}]
    for key in ("disk:/", "nothing"):                                # a full disk can't be waved away
        with pytest.raises(KeyError):
            asyncio.run(host.ignore(key, True))
    asyncio.run(host.ignore("unit:user:x.service", False))
    assert len(asyncio.run(host.snapshot())["alerts"]) == 2


def test_docker_sizes():
    assert [host._docker_bytes(x) for x in ("8.604GB (27%)", "143.7MB (4%)", "0B", "12kB", "", "x")] == [
        8604000000, 143700000, 0, 12000, 0, 0]


def test_work_that_exists_only_here(tmp_path):
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@b",
           "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@b"}

    def git(where, *args):
        subprocess.run(["git", *args], cwd=where, env=env, check=True, capture_output=True)

    def commit(where, name):
        (where / name).write_text(name)
        git(where, "add", "-A")
        git(where, "commit", "-qm", name)
    bare = tmp_path / "bare"
    bare.mkdir()
    git(bare, "init", "-q", "--bare")
    made = {}
    for n in ("clean", "ahead", "dirty", "alone"):
        made[n] = tmp_path / n
        made[n].mkdir()
        git(made[n], "init", "-q")
        commit(made[n], "one")
        if n != "alone":
            git(made[n], "remote", "add", "origin", str(bare))
            git(made[n], "push", "-q", "origin", f"HEAD:{n}")
            git(made[n], "fetch", "-q")
    commit(made["ahead"], "two")
    (made["dirty"] / "new").write_text("x")
    git(made["clean"], "worktree", "add", "-q", str(tmp_path / "tree"))
    (tmp_path / "plain").mkdir()
    got = asyncio.run(host._repos([str(p) for p in (*made.values(), tmp_path / "tree", tmp_path / "plain")]))
    assert {r["name"]: (r["changed"], r["unpushed"], r["remote"]) for r in got} == {
        "alone": (0, 0, False), "ahead": (0, 1, True), "dirty": (1, 0, True)}


def test_push_goes_to_the_devices_that_want_it(state, monkeypatch):
    sent = []

    async def send(_vapid, _subject, sub, payload, **kw):
        sent.append((sub["id"], payload, kw))
        return notify.webpush.Result(201)
    subs = [{"id": "a"}, {"id": "b", "prefs": {"host": False}}, {"id": "c", "prefs": {"ask": False}}]
    monkeypatch.setattr(notify, "_load", lambda: {"subs": subs})
    monkeypatch.setattr(notify, "vapid", lambda: None)
    monkeypatch.setattr(notify, "_record", lambda *a: None)
    monkeypatch.setattr(notify.webpush, "send", send)
    asyncio.run(notify.host("Disk nearly full", "1 GB", urgent=True))
    assert [s[0] for s in sent] == ["a", "c"] and sent[0][2]["urgency"] == "high"
    assert sent[0][1]["level"] == "host" and sent[0][1]["session"] == ""


def test_the_api(state, monkeypatch):
    from fastapi.testclient import TestClient
    from ccpipe import auth
    from ccpipe.main import app

    async def measure():
        host._measured["at"] = 5

    async def project(name):
        raise scratch_clean.CleanError(f"no {name}")
    monkeypatch.setattr(host, "measure", measure)
    monkeypatch.setattr(scratch_clean, "project", project)
    c = TestClient(app)
    for path in ("/api/host", "/api/scratch", "/api/scratch/project?project=x", "/api/scratch/loose?tmp=/tmp"):
        assert c.get(path).status_code == 401
    for path in ("/api/host/check", "/api/host/ignore", "/api/scratch/clean", "/api/scratch/clean-loose",
                 "/api/scratch/trash/0123456789ab/delete", "/api/scratch/trash/0123456789ab/restore",
                 "/api/sessions/x/scratch-ask"):
        assert c.post(path, json={}).status_code in (401, 403)
    for dep in (auth.require_auth, auth.require_csrf, auth.require_same_origin):
        app.dependency_overrides[dep] = lambda: None
    try:
        assert c.get("/api/host").json()["level"] == "ok"
        assert c.post("/api/host/check").json()["at"] == 5
        assert c.post("/api/host/ignore", json={"key": "x"}).status_code == 404
        r = c.get("/api/scratch/project?project=x")
        assert r.status_code == 409 and r.json()["detail"] == "no x"
        for bad in ("../../etc", "0123456789ab"):
            assert c.post(f"/api/scratch/trash/{bad}/restore").status_code in (404, 405, 409)
        assert c.get("/api/scratch").json()["trash"] == []
    finally:
        app.dependency_overrides.clear()
