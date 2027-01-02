"""Scratch space per project (scratch.py)."""
from __future__ import annotations

import asyncio
import json
import os
import shutil

import pytest

from ccpipe import scratch, session_meta
from ccpipe.paths import claude_project_dir

A = "29bf1932-18d1-472e-bec2-c3a4e853c23d"
B = "11111111-2222-4333-8444-555555555555"
GONE = "99999999-2222-4333-8444-555555555555"

pytestmark = pytest.mark.skipif("GNU" not in os.popen("du --version 2>/dev/null").read(), reason="needs GNU du")


def _file(path, kib):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(os.urandom(kib * 1024))


@pytest.fixture
def host(tmp_path, monkeypatch):
    home, tmp = tmp_path / "home", tmp_path / "tmp"
    (home / ".claude" / "sessions").mkdir(parents=True)
    tmp.mkdir(mode=0o755)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TMPDIR", str(tmp))
    monkeypatch.delenv("CLAUDE_CODE_TMPDIR", raising=False)
    monkeypatch.setenv(session_meta.META_FILE_ENV, str(tmp_path / "meta.json"))
    # Only this test's temp directory: the machine's own /tmp has a Claude's too.
    monkeypatch.setattr(scratch, "_tmp_dirs", lambda: [str(tmp)])
    for k, v in (("_places", []), ("_loose", {}), ("_cwds", {}), ("_measured_at", None), ("_last", -1e9)):
        monkeypatch.setattr(scratch, k, v)
    base = tmp / f"claude-{os.getuid()}"
    base.mkdir(mode=0o700)

    def conversation(cwd, cid):
        d = claude_project_dir(cwd)
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{cid}.jsonl").write_text(json.dumps({"type": "user", "cwd": cwd}) + "\n")

    return home, tmp, base, conversation


def test_the_number_claude_gives_a_conversation():
    # Checked against Claude Code 2.1.358's own folder, 2027-01-02.
    assert scratch.number_of(A) == "368396287320"


def test_every_kind_of_folder_is_counted_for_its_project(host):
    home, tmp, base, conversation = host
    conversation("/p/my.app", A)
    conversation("/p/other", B)
    session_meta.note_created("app", when=1, cwd="/p/my.app")
    _file(base / "-p-my-app" / A / "scratchpad" / "a", 100)            # by project and conversation
    _file(base / "s" / scratch.number_of(A) / "scratchpad" / "b", 200)  # by number
    _file(home / ".claude" / "jobs" / "b68c0aaf" / "tmp" / "c", 400)     # a background session's
    (home / ".claude" / "jobs" / "b68c0aaf" / "state.json").write_text(json.dumps({"cwd": "/p/my.app"}))
    _file(base / "s" / scratch.number_of(B) / "scratchpad" / "d", 50)
    _file(base / "s" / scratch.number_of(GONE) / "scratchpad" / "e", 30)
    _file(tmp / "pytest-of-me" / "f", 70)                              # some other program's
    assert scratch.usage("/p/my.app") is None                          # not measured yet
    asyncio.run(scratch.refresh())
    assert 700 * 1024 <= scratch.usage("/p/my.app") < 760 * 1024
    assert scratch.usage("/p/none") == 0 and scratch.usage(None) is None
    o = scratch.overview()
    assert [(p["name"], p["path"], p["sessions"]) for p in o["projects"]] == [
        ("my.app", "/p/my.app", ["app"]), ("other", "/p/other", []), (None, None, [])]
    assert [x["kind"] for x in o["projects"][0]["places"]] == ["job", "conversation", "conversation"]
    assert o["loose"][0]["path"] == str(tmp) and 70 * 1024 <= o["loose"][0]["bytes"] < 100 * 1024
    assert o["total"] == sum(p["bytes"] for p in o["projects"]) + o["loose"][0]["bytes"]


def test_it_is_measured_again_only_after_a_while(host):
    _, _, base, conversation = host
    conversation("/p/x", A)
    asyncio.run(scratch.refresh())
    _file(base / "-p-x" / A / "f", 100)
    asyncio.run(scratch.refresh())
    assert scratch.usage("/p/x") == 0
    asyncio.run(scratch.refresh(force=True))
    assert scratch.usage("/p/x") >= 100 * 1024


def test_a_folder_someone_else_put_there_is_not_looked_at(host, monkeypatch):
    """In a shared /tmp anyone can make claude-<uid> first, or a link."""
    _, tmp, base, conversation = host
    conversation("/p/x", A)
    _file(tmp / "elsewhere" / "-p-x" / A / "f", 100)
    shutil.rmtree(base)
    base.symlink_to(tmp / "elsewhere")
    asyncio.run(scratch.refresh())
    assert scratch.usage("/p/x") == 0
    base.unlink()
    shutil.move(tmp / "elsewhere", base)
    real = os.getuid()
    monkeypatch.setattr(scratch, "_own_dir", lambda p: os.lstat(p).st_uid == real + 1)
    asyncio.run(scratch.refresh(force=True))
    assert scratch.usage("/p/x") == 0


def test_a_shared_temp_directory_is_not_reported_as_scratch(host):
    _, tmp, base, _ = host
    _file(tmp / "someone" / "f", 100)
    os.chmod(tmp, 0o1777)
    asyncio.run(scratch.refresh())
    assert scratch.overview()["loose"] == []
