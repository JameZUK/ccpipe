"""The promise tests/conftest.py makes, checked."""
from __future__ import annotations

import os
import pwd
from pathlib import Path

from ccpipe import session_meta, tmux
from ccpipe.paths import state_dir


def test_tests_have_a_home_and_a_tmux_server_of_their_own():
    real = pwd.getpwuid(os.getuid()).pw_dir
    for p in (Path.home(), state_dir(), session_meta.path()):
        assert not str(p).startswith(real + os.sep) and str(p) != real, p
    assert "TMUX" not in os.environ and os.environ["TMUX_TMPDIR"] not in ("", "/tmp")
    assert not os.path.exists(f"/tmp/tmux-{os.getuid()}/default") or not tmux.tmux_env().get("TMUX")
