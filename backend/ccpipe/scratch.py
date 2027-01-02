"""Scratch space: how much disk Claude's temporary files take, per project.

Claude Code gives every conversation a scratch folder and never empties
it. They are spread over places that don't say which project they belong
to, so nothing shows that a project with 200 MB of source has 60 GB of
build copies next to it (measured 2027-01-02: 135 GB in all, 62 GB of it
one background session's).

Where they are (Claude Code 2.1, looked up and checked 2027-01-02), with
``<tmp>`` the ``TMPDIR`` Claude was started with, else ``/tmp``:

  <tmp>/claude-<uid>/<project>/<conversation>/   <project> as in
        ~/.claude/projects (paths.claude_project_dir)
  <tmp>/claude-<uid>/s/<number>/                 <number>: the first 16 hex
        digits of SHA-256(conversation id), modulo 10^12. Only matched
        against conversations that are still here: it can't be reversed
  ~/.claude/jobs/<job>/tmp/                      a background session's

What is left in a ``<tmp>`` that is the user's own folder (not /tmp) is
other programs' temporary files: shown as one figure, tied to no project.

Sizes come from one ``du`` at idle CPU and disk priority, at most every
REFRESH_S and only while someone is looking (sysstats.py calls
``refresh``). This module only reads; scratch_clean.py cleans up.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import proctree, session_meta, tmux
from .paths import claude_project_dir

log = logging.getLogger(__name__)

REFRESH_S = 15 * 60
TIMEOUT_S = 300
BATCH = 400                          # folders per du: the argument list has a limit
_NUMBER = re.compile(r"^\d{12}$")
_CWD_RE = re.compile(rb'"cwd":\s*"((?:[^"\\]|\\.)*)"')
# Shared by everyone on the machine: what is in them isn't Claude's.
_SHARED_TMP = ("/tmp", "/var/tmp", "/private/tmp", "/dev/shm")
TRASH = f".ccpipe-trash-{os.getuid()}"     # in a temp directory: scratch_clean.py
OTHER = ""                           # the group of folders whose conversation is gone


@dataclass
class Place:
    """One scratch folder."""
    path: str
    project: str                     # the project's folder name under ~/.claude/projects, or OTHER
    kind: str                        # "conversation" | "job" | "other"
    owner: str | None = None         # the conversation's or the job's id
    bytes: int | None = None
    newest: int | None = None        # when anything in it last changed


_places: list[Place] = []
_loose: dict[str, int] = {}          # <tmp> → bytes of everything else in it
_cwds: dict[str, str] = {}           # project folder name → the project's directory
_measured_at: float | None = None    # unix
_last = -1e9                         # monotonic, of the last attempt


def number_of(conversation: str) -> str:
    """The name Claude Code gives a conversation's folder under ``s/``."""
    return str(int(hashlib.sha256(conversation.encode()).hexdigest()[:16], 16) % 10**12).zfill(12)


def _own_dir(path: str) -> bool:
    """A real directory of this user's. In a shared /tmp anyone can have
    made ``claude-<uid>`` first, or a link to somewhere else."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid()


def _tmp_dirs() -> list[str]:
    """Every temp directory a Claude here may be using: ccpipe's own, and
    those the running ones were started with."""
    found = [os.environ.get("CLAUDE_CODE_TMPDIR"), os.environ.get("TMPDIR"), "/tmp"]
    for f in (Path.home() / ".claude" / "sessions").glob("*.json"):
        if f.stem.isdigit():
            found += [tmux._read_env(int(f.stem), "CLAUDE_CODE_TMPDIR"), tmux._read_env(int(f.stem), "TMPDIR")]
    out: list[str] = []
    for t in found:
        if t and t.startswith("/"):
            real = os.path.realpath(t)
            if real not in out:
                out.append(real)
    return out


def _subdirs(path: str | Path) -> list[os.DirEntry[str]]:
    try:
        with os.scandir(path) as it:
            return [e for e in it if e.is_dir(follow_symlinks=False)]
    except OSError:
        return []


def _conversations() -> dict[str, str]:
    """conversation id → its project's folder name, for all that are here."""
    out: dict[str, str] = {}
    for d in _subdirs(Path.home() / ".claude" / "projects"):
        try:
            with os.scandir(d.path) as it:
                names = [e.name for e in it]
        except OSError:
            continue
        for n in names:
            cid = n.removesuffix(".jsonl")
            if session_meta.UUID_RE.match(cid):
                out[cid] = d.name
    return out


def _directory_of(project: str) -> str | None:
    """The directory a project folder name stands for, from one of its
    conversations (the name itself can't be reversed: "-" may have been
    any character)."""
    folder = Path.home() / ".claude" / "projects" / project
    try:
        files = sorted((f for f in folder.glob("*.jsonl")), key=lambda f: f.stat().st_mtime, reverse=True)[:3]
    except OSError:
        return None
    for f in files:
        try:
            with open(f, "rb") as fh:
                head = fh.read(256 * 1024)
        except OSError:
            continue
        for m in _CWD_RE.finditer(head):
            try:
                cwd = json.loads(b'"' + m.group(1) + b'"')
            except ValueError:
                continue
            if claude_project_dir(cwd).name == project:
                return cwd
    return None


def find() -> tuple[list[Place], list[str], dict[str, str]]:
    """Every scratch folder; the temp directories of the user's own (for
    what else is in them); and the directories of the projects found."""
    places: list[Place] = []
    own_tmp: list[str] = []
    convos = _conversations()
    numbers = {number_of(c): c for c in convos}
    mine = f"claude-{os.getuid()}"
    for tmp in _tmp_dirs():
        if tmp not in _SHARED_TMP and _own_dir(tmp) and not os.stat(tmp).st_mode & stat.S_IWOTH:
            own_tmp.append(tmp)
        base = os.path.join(tmp, mine)
        if not _own_dir(base):
            continue
        for d in _subdirs(base):
            if d.name == "s":
                for n in _subdirs(d.path):
                    cid = numbers.get(n.name) if _NUMBER.match(n.name) else None
                    places.append(Place(n.path, convos[cid] if cid else OTHER,
                                        "conversation" if cid else "other", cid))
            elif d.name.startswith("-"):
                for n in _subdirs(d.path):
                    cid = n.name if session_meta.UUID_RE.match(n.name) else None
                    places.append(Place(n.path, d.name, "conversation" if cid else "other", cid))
            else:
                places.append(Place(d.path, OTHER, "other"))

    cwds: dict[str, str] = {}
    for j in _subdirs(Path.home() / ".claude" / "jobs"):
        tmpdir = os.path.join(j.path, "tmp")
        if not _own_dir(tmpdir):
            continue
        try:
            cwd = json.loads(Path(j.path, "state.json").read_text()).get("cwd")
        except (OSError, ValueError, AttributeError):
            cwd = None
        project = OTHER
        if isinstance(cwd, str) and cwd.startswith("/"):
            project = claude_project_dir(cwd).name
            cwds[project] = cwd
        places.append(Place(tmpdir, project, "job", j.name))

    for e in session_meta.load().values():
        if e.get("cwd"):
            cwds[claude_project_dir(e["cwd"]).name] = e["cwd"]
    for project in {p.project for p in places} - set(cwds) - {OTHER}:
        known = _cwds.get(project) or _directory_of(project)
        if known:
            cwds[project] = known
    return places, own_tmp, cwds


def _idle(argv: list[str]) -> list[str]:
    if shutil.which("nice"):
        argv = ["nice", "-n", "19", *argv]
    if shutil.which("ionice"):
        argv = ["ionice", "-c", "3", *argv]
    return argv


async def _du(paths: list[str], *opts: str) -> dict[str, tuple[int, int]]:
    """path → (bytes on disk, when anything in it last changed)."""
    out: dict[str, tuple[int, int]] = {}
    for i in range(0, len(paths), BATCH):
        # du exits 1 when an entry was unreadable or vanished, with the rest right.
        text = await proctree.run_argv(_idle(
            ["du", "-s", "-x", "-0", "-B1", "--time", "--time-style=+%s", *opts, "--", *paths[i:i + BATCH]]), TIMEOUT_S)
        for line in (text or "").split("\0"):
            size, _, rest = line.partition("\t")
            when, _, path = rest.partition("\t")
            if size.isdigit() and when.isdigit():
                out[path] = (int(size), int(when))
    return out


async def refresh(force: bool = False) -> None:
    """Measure again, unless that was done lately."""
    global _places, _loose, _cwds, _measured_at, _last
    if not force and time.monotonic() - _last < REFRESH_S:
        return
    _last = time.monotonic()
    places, own_tmp, cwds = await asyncio.to_thread(find)
    sizes = await _du([p.path for p in places])
    for p in places:
        p.bytes, p.newest = sizes.get(p.path, (None, None))
    loose = await _du(own_tmp, f"--exclude=claude-{os.getuid()}", f"--exclude={TRASH}")
    _places = places
    _loose = {path: size for path, (size, _when) in loose.items()}
    _cwds = cwds
    _measured_at = time.time()


def places() -> list[Place]:
    """As last measured."""
    return list(_places)


def loose() -> dict[str, int]:
    """temp directory → what other programs have in it, as last measured."""
    return dict(_loose)


def cwd_of(project: str) -> str | None:
    """The directory a project folder stands for, where that is known."""
    return _cwds.get(project)


def name_of(project: str) -> str | None:
    """What to call a project folder; None for the conversations that are gone."""
    cwd = _cwds.get(project)
    return os.path.basename(cwd) if cwd else project or None


def usage(cwd: str | None) -> int | None:
    """Bytes of scratch files of the project in *cwd*; None until measured."""
    if not cwd or _measured_at is None:
        return None
    project = claude_project_dir(cwd).name
    return sum(p.bytes or 0 for p in _places if p.project == project)


def overview() -> dict[str, Any]:
    """Everything measured, the biggest project first."""
    groups: dict[str, list[Place]] = {}
    for p in _places:
        groups.setdefault(p.project, []).append(p)
    sessions: dict[str, list[str]] = {}
    for name, e in session_meta.load().items():
        if e.get("cwd"):
            sessions.setdefault(claude_project_dir(e["cwd"]).name, []).append(name)
    projects = []
    for project, places in groups.items():
        size = sum(p.bytes or 0 for p in places)
        if not size:
            continue
        cwd = _cwds.get(project)
        projects.append({
            "project": project, "path": cwd,
            "name": name_of(project),
            "sessions": sorted(sessions.get(project, [])) if project else [],
            "bytes": size,
            "newest": max((p.newest or 0 for p in places if p.bytes), default=0) or None,
            "places": [{"path": p.path, "kind": p.kind, "owner": p.owner, "bytes": p.bytes, "newest": p.newest}
                       for p in sorted(places, key=lambda p: p.bytes or 0, reverse=True)[:5] if p.bytes],
        })
    projects.sort(key=lambda g: g["bytes"], reverse=True)
    loose = [{"path": path, "bytes": size} for path, size in sorted(_loose.items()) if size]
    return {"measured_at": int(_measured_at) if _measured_at else None,
            "total": sum(g["bytes"] for g in projects) + sum(x["bytes"] for x in loose),
            "projects": projects, "loose": loose}
