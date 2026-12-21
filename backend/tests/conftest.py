"""Tests never touch the machine they run on.

Many of them start the whole app, and with it every background loop:
session recovery, the idle stop, update restarts, priorities, archive
recovery, settings patches. Until 2026-12-21 those ran against the real
home directory and the real tmux server of whoever ran the tests, next to
the live ccpipe. Everything below is set before anything of ccpipe is
imported: a home, a state directory and a tmux server of the tests' own,
and none of the caller's CCPIPE_* settings.

(Two are kept: tests/test_external_security.py is pointed at a running
server with them.)"""
from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import tempfile

import pytest

_KEEP = {"CCPIPE_TEST_PASSWORD", "CCPIPE_EXTERNAL_BASE"}
_home = tempfile.mkdtemp(prefix="ccpipe-test-home-")
# Short: a unix socket's path may be 108 characters.
_runtime = f"/run/user/{os.getuid()}"
_tmux = tempfile.mkdtemp(prefix="cct", dir=_runtime if os.access(_runtime, os.W_OK) else "/tmp")

for _k in [k for k in os.environ if (k.startswith("CCPIPE_") and k not in _KEEP)
           or k in ("TMUX", "TMUX_PANE", "XDG_STATE_HOME", "XDG_CONFIG_HOME", "CLAUDE_CONFIG_DIR")]:
    del os.environ[_k]
os.environ.update(HOME=_home, TMUX_TMPDIR=_tmux, CCPIPE_PATCH_SETTINGS="0")


def pytest_sessionfinish(session, exitstatus):
    if shutil.which("tmux"):
        subprocess.run(["tmux", "-S", f"{_tmux}/tmux-{os.getuid()}/default", "kill-server"],
                       capture_output=True, timeout=10)
    for d in (_home, _tmux):
        shutil.rmtree(d, ignore_errors=True)


@pytest.fixture(autouse=True, scope="session")
def _cheap_password_hash():
    """Same algorithm, least cost: at the real cost (argon2id, 64 MiB) each
    test that signs in took two seconds, and test_review_fixes.py minutes."""
    from argon2 import PasswordHasher

    from ccpipe import auth
    auth._password_hasher = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
    auth._DECOY_HASH = auth._password_hasher.hash("ccpipe-decoy")
    yield


@pytest.fixture(autouse=True)
def _nothing_remembered(monkeypatch):
    """What tmux.py knows for a few seconds (which Claude is in "work")
    must not be the last test's."""
    from ccpipe import tmux
    tmux._CLAUDE_PID_CACHE.clear()
    monkeypatch.setattr(tmux, "_bg_cache", None)
    tmux.invalidate_list_sessions_cache()


@pytest.fixture(autouse=True)
def _no_login_delay(monkeypatch):
    from ccpipe.routes import auth as routes_auth
    monkeypatch.setattr(routes_auth, "FAIL_DELAY_S", 0.0)


@pytest.fixture(autouse=True)
def _no_claude_started(monkeypatch):
    """The plan-usage loop starts a real `claude`; no app under test needs it."""
    from ccpipe import plan_usage

    async def idle() -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(plan_usage, "run", idle)
