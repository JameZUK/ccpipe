"""Archiving a cold project off the local disk, and bringing it back.

A project folder nobody has used for a while is packed (``tar`` + ``zstd``)
into the archive directory (``CCPIPE_ARCHIVE_DIR``: another disk, or a
mounted share), checked there, and removed locally. What stays in the
folder is a manifest, ``.ccpipe-archive.json``, and a note for whoever
wanders in. Opening its session restores it first.

    <archive dir>/<host>/<name>.<id>[-<n>]/project.tar.zst
                                     conversations.tar.zst   Claude's transcripts for it
                                     manifest.json           a copy of the local manifest

Why off the disk and not "the best compression": measured 2026-12-01 on
the machine this was written for (btrfs, already compress=zstd:3), a
2.7 GB project took 1.5 GB on disk; zstd -19 made it 1.1 GB in 6.5 minutes
and xz -9 (what 7z uses) 2.5 % less than that. On the same disk an archive
saves a quarter; moved away it saves all of it, at any level, so the level
here is a fast one (-10: 1.24 GB in 22 s). tar and not 7z because 7z keeps
no owners, links or sparse files.

**Nothing local is removed until the copy is proven**, in this order:
the tree is scanned (and refused, with the reason, if it can't be restored
faithfully: see ``scan``); packed; the archive is flushed to the archive
disk, unpacked again and compared with the tree byte for byte
(``tar --compare``); hashed; the tree is scanned again and must be exactly
as before (so nothing changed meanwhile). "Unpacked again" reads the
archive disk: this machine's cached copy of what it just wrote is dropped
first (measured on NFS 2026-12-21: without that, 0 of 48 MB came from the
server). Then a last look at everything that could be using the folder,
and only then the local files go.

**An archive that a stub still points at is never overwritten or
cleaned up** (``_referenced``): folders get renamed and copied, and the
stub goes with them.

A project is refused while anything uses it (``in_use``): a running
session or process in it, a container that mounts it, another git
checkout that depends on it.

The archive directory is only ever touched inside a job, by child
processes that can be killed: a share that is down must not hang the
session list. Whether a folder is archived is read from its local
manifest.

One job at a time. States in the manifest: ``removing`` → ``archived`` →
``restoring`` → ``finishing`` → (manifest gone). A restore unpacks into a
temporary folder inside the project and moves the entries up, so a failed
one leaves the stub as it was. ``recover()`` tidies what a crash left.

Needs GNU tar and zstd; ``available()`` is False without them or without
an archive directory.
"""
from __future__ import annotations

import asyncio
import contextlib
import filecmp
import hashlib
import json
import logging
import os
import re
import secrets
import shlex
import shutil
import socket
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import session_meta, sticky, tmux, units
from .paths import claude_project_dir, state_dir

log = logging.getLogger(__name__)

MANIFEST = ".ccpipe-archive.json"
NOTE = "ARCHIVED-BY-CCPIPE.md"
RESTORE_TMP = ".ccpipe-restore-"
CONFLICTS = ".ccpipe-conflicts-"
FORMAT = 1
STUB = (MANIFEST, NOTE)
DIR_ENV = "CCPIPE_ARCHIVE_DIR"
LEVEL_ENV = "CCPIPE_ARCHIVE_ZSTD_LEVEL"
KEEP_ENV = "CCPIPE_ARCHIVE_KEEP_DAYS"
SAME_FS_ENV = "CCPIPE_ARCHIVE_SAME_FS"
DEFAULT_LEVEL = 10
DEFAULT_KEEP_DAYS = 30
MAX_PROBLEM_EXAMPLES = 3


@dataclass
class Problem:
    """One thing in the way of an archive, or one thing to know about it.

    Kept in parts so a screen can show it properly: ``text`` is one short
    sentence; ``detail`` the evidence (which files, which process);
    ``fix`` what to do in a few words; ``command`` the exact command when
    there is one. ``level``: "block" (it can't be archived until this is
    dealt with) or "note" (it can, and this is what that costs)."""
    code: str
    text: str
    fix: str = ""
    detail: str = ""
    command: str = ""
    level: str = "block"

    def public(self) -> dict[str, str]:
        return {"code": self.code, "text": self.text, "fix": self.fix, "detail": self.detail,
                "command": self.command, "level": self.level}

    def __str__(self) -> str:
        return " ".join(x for x in (self.text, self.detail, self.fix, self.command) if x)


def _problem(d: dict[str, str]) -> Problem:
    return Problem(d.get("code", "error"), d.get("text", ""), d.get("fix", ""), d.get("detail", ""),
                   d.get("command", ""), d.get("level", "block"))


class ArchiveError(Exception):
    """Why it can't be done, in words for the user. ``problems`` holds
    every reason with its fix; ``str()`` is the first one in full."""

    def __init__(self, problems: "Problem | list[Problem] | str", fix: str = "") -> None:
        if isinstance(problems, str):
            problems = [Problem("error", problems, fix)]
        elif isinstance(problems, Problem):
            problems = [problems]
        self.problems: list[Problem] = problems
        more = len(problems) - 1
        super().__init__(str(problems[0])
                         + (f" (and {more} more problem{'s' if more > 1 else ''})" if more > 0 else ""))

    def full(self) -> str:
        """All the reasons, numbered when there are several."""
        return _all_of(self.problems)


class NeedsOk(ArchiveError):
    """Nothing is in the way, but archiving costs something (``notes``)
    that only the user can accept: another user's files come back as
    theirs, a stopped container would find its folder empty."""

    def __init__(self, notes: list[Problem]) -> None:
        super().__init__(notes)
        self.notes = notes


def _all_of(problems: "list[Problem] | list[dict[str, str]]") -> str:
    """The short of it, for a log line or a one-line message: one problem
    in full, several by their first sentence. The parts are for a screen
    that can lay them out."""
    items = [x if isinstance(x, Problem) else _problem(x) for x in problems]
    if not items:
        return ""
    if len(items) == 1:
        return str(items[0])
    return f"{len(items)} things need dealing with first: " + " ".join(f"{i}) {x.text}" for i, x in enumerate(items, 1))


def _size(n: float | int | None) -> str:
    if n is None:
        return "an unknown amount"
    for unit, div in (("GB", 2**30), ("MB", 2**20), ("KB", 2**10)):
        if n >= div:
            v = n / div
            return f"{v:.0f} {unit}" if v >= 100 else f"{v:.1f} {unit}"
    return f"{int(n)} bytes"


def _plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


def _examples(items: list[str], limit: int = 3) -> str:
    more = len(items) - limit
    return ", ".join(items[:limit]) + (f" and {more} more" if more > 0 else "")


def _short(path: str) -> str:
    """A path as people write it: ``~/Projects/x`` for one under the home."""
    home = str(Path.home())
    return "~" + path[len(home):] if path == home or path.startswith(home + os.sep) else path


def _where(paths: list[str], limit: int = 3) -> str:
    """Where a lot of entries are, by the folders they are in: "fuzz/target/
    (1,040), data/ (6)" says more than three of a thousand paths."""
    if len(paths) <= limit:
        return ", ".join(paths)
    count: dict[str, int] = {}
    for p in paths:
        parts = p.split(os.sep)
        key = os.sep.join(parts[:2]) + os.sep if len(parts) > 2 else (parts[0] + os.sep if len(parts) > 1 else p)
        count[key] = count.get(key, 0) + 1
    top = sorted(count.items(), key=lambda kv: -kv[1])
    more = len(top) - limit
    return ("in " + ", ".join(f"{k} ({n:,})" for k, n in top[:limit])
            + (f" and {_plural(more, 'other place')}" if more > 0 else ""))


def _user_name(uid: int) -> str:
    try:
        import pwd
        return pwd.getpwuid(uid).pw_name
    except (KeyError, ImportError):
        return f"uid {uid}"


# ─── configuration ────────────────────────────────────────────────────────

def archive_dir() -> Path | None:
    raw = os.environ.get(DIR_ENV, "").strip()
    return Path(raw) if raw.startswith("/") else None


def _level() -> int:
    try:
        return max(1, min(19, int(os.environ.get(LEVEL_ENV, DEFAULT_LEVEL))))
    except ValueError:
        return DEFAULT_LEVEL


def keep_days() -> int:
    try:
        return max(0, int(os.environ.get(KEEP_ENV, DEFAULT_KEEP_DAYS)))
    except ValueError:
        return DEFAULT_KEEP_DAYS


_tools: dict[str, Any] | None = None


def _probe_tools() -> dict[str, Any]:
    """Versions of tar and zstd, and whether tar can keep xattrs / ACLs."""
    global _tools
    if _tools is not None:
        return _tools
    out: dict[str, Any] = {"ok": False}
    tar, zstd = shutil.which("tar"), shutil.which("zstd")
    if tar and zstd:
        try:
            v = subprocess.run([tar, "--version"], capture_output=True, text=True, timeout=10).stdout
            z = subprocess.run([zstd, "--version"], capture_output=True, text=True, timeout=10).stdout
            extra = subprocess.run([tar, "--xattrs", "--acls", "--version"], capture_output=True, timeout=10)
            m = re.search(r"\(GNU tar\) (\S+)", v)
            zm = re.search(r"v(\d+\.\d+\.\d+)", z)
            out = {"ok": bool(m), "tar": m.group(1) if m else None, "zstd": zm.group(1) if zm else None,
                   "meta": extra.returncode == 0}
        except (OSError, subprocess.SubprocessError):
            pass
    _tools = out
    return out


def available() -> bool:
    """An archive directory is configured and the tools are here."""
    return archive_dir() is not None and bool(_probe_tools().get("ok"))


HINT_ENV = "CCPIPE_ARCHIVE_SETUP_HINT"
_REMOTE_FS = ("nfs", "nfs4", "cifs", "smb3", "ceph", "9p", "glusterfs", "autofs")


def _setup_hint() -> str:
    """This host's own words on how its archive directory gets mounted."""
    return os.environ.get(HINT_ENV, "").strip()


def _mount_table() -> list[tuple[str, str, str]]:
    """(mount point, filesystem type, source) of every mount, from the
    kernel's table: reading it never touches a filesystem."""
    out: list[tuple[str, str, str]] = []
    try:
        with open("/proc/self/mountinfo") as f:
            for line in f:
                left, _, right = line.partition(" - ")
                lp, rp = left.split(), right.split()
                if len(lp) > 4 and len(rp) >= 2:
                    mp = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), lp[4])
                    out.append((mp, rp[0], rp[1]))
    except OSError:
        pass
    return out


def _device_of(path: str, table: list[tuple[str, str, str]]) -> str | None:
    """What the filesystem holding *path* sits on, from the mount table."""
    best: tuple[str, str, str] | None = None
    for m in table:
        if _under(path, m[0]) and (best is None or len(m[0]) >= len(best[0])):
            best = m                                  # the later of two mounts at one place is on top
    if best is None:
        return None
    # Every dataset of a ZFS pool is its own "device"; the pool is the disk.
    return best[2].split("/")[0] if best[1] == "zfs" else best[2]


def _same_disk(a: str, b: str) -> bool:
    """Do these two folders share a disk? Not just ``st_dev``: each btrfs
    subvolume has its own (/ and /home on one partition differ), so an
    unmounted share under / would pass for another disk."""
    try:
        if os.stat(a).st_dev == os.stat(b).st_dev:
            return True
    except OSError:
        return False
    table = _mount_table()
    da, db = _device_of(os.path.realpath(a), table), _device_of(os.path.realpath(b), table)
    return da is not None and da == db


def destination(project: str | None = None) -> dict[str, Any]:
    """Is there somewhere to archive to, in words? From the configuration
    and the kernel's mount table only: the directory itself is not touched
    (a share that is down would hang the caller) unless it is plainly on a
    local disk. ``ok`` False means an archive can't even be tried."""
    base = archive_dir()
    hint = _setup_hint()

    def no(state: str, text: str, fix: str) -> dict[str, Any]:
        return {"ok": False, "state": state, "dir": str(base) if base else None, "text": text,
                "fix": " ".join(x for x in (fix, hint) if x)}

    def yes(state: str, text: str) -> dict[str, Any]:
        return {"ok": True, "state": state, "dir": str(base), "text": text, "fix": ""}

    if base is None:
        return no("unset", "No archive directory is set on the server.",
                  f"Set {DIR_ENV} to a folder on another disk or a mounted share.")
    if not _probe_tools().get("ok"):
        return no("tools", "Archiving needs GNU tar and zstd on the server, and one of them is missing.",
                  "Install them and restart ccpipe.")
    table = _mount_table()
    here = [(t, src) for mp, t, src in table if mp == str(base)]
    real = [(t, src) for t, src in here if t != "autofs"]
    if real:
        return yes("mounted", f"{real[-1][1]} ({real[-1][0]}), mounted at {base}")
    if here:
        return yes("on-demand", f"a share at {base}, mounted when it is used")
    cover = max((m for m in table if _under(str(base), m[0])), key=lambda m: len(m[0]), default=None)
    if cover is not None and (cover[1] in _REMOTE_FS or cover[1].startswith("fuse")):
        return yes("mounted", f"{base}, on {cover[2]} ({cover[1]})")
    # On a local disk: looking at it can't hang.
    if not os.path.isdir(base):
        return no("missing", f"There is nowhere to archive to yet: {base} doesn't exist on this server.",
                  "Mount the archive share there.")
    if os.environ.get(SAME_FS_ENV) != "1":
        if _same_disk(str(base), project or str(Path.home())):
            return no("not-mounted", f"The archive share isn't mounted: {base} is an ordinary folder on "
                      "the same disk as the projects.", "Mount the share there.")
    return yes("local", f"{base}, on a local disk")


# ─── the local manifest ───────────────────────────────────────────────────

_STATES = ("removing", "archived", "restoring", "finishing")


def _valid(m: Any) -> bool:
    """Has every part the rest of this module reads. A folder can contain
    any file by this name (a cloned repository's, say)."""
    def part(p: Any) -> bool:
        return (isinstance(p, dict) and isinstance(p.get("bytes"), int)
                and isinstance(p.get("sha256"), str) and re.fullmatch(r"[0-9a-f]{64}", p["sha256"]) is not None)

    if not isinstance(m, dict) or m.get("format") != FORMAT or m.get("state") not in _STATES:
        return False
    a, c = m.get("archive"), m.get("content")
    return (isinstance(a, dict) and part(a.get("project")) and isinstance(a["project"].get("file"), str)
            and (not a.get("conversations") or part(a["conversations"]))
            and isinstance(c, dict) and isinstance(c.get("files"), int) and isinstance(c.get("bytes"), int)
            and isinstance(m.get("path", ""), str))


def read_manifest(path: str | Path) -> dict[str, Any] | None:
    """The folder's archive manifest, or None when it isn't archived."""
    try:
        data = json.loads((Path(path) / MANIFEST).read_text())
    except (OSError, ValueError):
        return None
    return data if _valid(data) else None


def is_archived(path: str | Path | None) -> bool:
    return bool(path) and read_manifest(path) is not None       # type: ignore[arg-type]


def _write_json(target: Path, data: dict[str, Any]) -> None:
    """Atomic, and without touching the folder's own permissions."""
    tmp = target.with_name(f".{target.name}.{secrets.token_hex(4)}.tmp")
    try:
        with open(tmp, "w") as f:
            json.dump(data, f, indent=2, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def slot(path: str) -> str:
    """The folder's place in the archive: its name plus a hash of its full
    path (two projects may share a name)."""
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", os.path.basename(path.rstrip("/"))).strip(".") or "project"
    return f"{name[:80]}.{hashlib.sha256(path.encode()).hexdigest()[:10]}"


def _host_name(name: str | None = None) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name or socket.gethostname()).strip(".") or "host"


def remote_dir(path: str) -> Path:
    """Where an archive of this folder goes when that place is free."""
    base = archive_dir()
    if base is None:
        raise ArchiveError("no archive directory is set up")
    return base / _host_name() / slot(path)


_SLOT_RE = re.compile(r"(?!\.)[A-Za-z0-9._-]{1,80}\.[0-9a-f]{10}(-[0-9a-f]{8})?")


def _slot_name(m: dict[str, Any]) -> str:
    """The name of the place its archive is in, as the manifest records it
    (only the last part of the recorded path, and only if it looks like
    one), else the one its folder would get."""
    name = os.path.basename(str(m["archive"].get("dir") or "").rstrip("/"))
    return name if _SLOT_RE.fullmatch(name) else slot(str(m.get("path") or ""))


def place_of(m: dict[str, Any]) -> Path:
    """Where this manifest's archive is. The archive directory comes from
    the configuration, never from the manifest, which sits in a folder
    anything can write to; and what is found there has to match the hash."""
    base = archive_dir()
    if base is None:
        raise ArchiveError("no archive directory is set up")
    return base / _host_name(m.get("host") if isinstance(m.get("host"), str) else None) / _slot_name(m)


# Folders that were archived, so one can't drop out of sight when its last
# session is forgotten: {"paths": [...]} in ccpipe's state directory.
def _registry_file() -> Path:
    return state_dir() / "archived.json"


_registry_lock = threading.Lock()


def _registry() -> list[str]:
    from . import statefile
    data = statefile.read_json(_registry_file())
    paths = data.get("paths") if isinstance(data, dict) else None
    return [p for p in paths if isinstance(p, str) and p.startswith("/")] if isinstance(paths, list) else []


def _register(add: list[str], remove: list[str] | None = None) -> None:
    from . import statefile
    with _registry_lock:
        have = set(_registry())
        want = (have | set(add)) - set(remove or [])
        if want == have:
            return
        try:
            statefile.write(_registry_file(), json.dumps({"paths": sorted(want)}, indent=1).encode() + b"\n")
        except OSError as exc:
            log.warning("could not save the list of archived folders: %s", exc)


def _referenced() -> set[str]:
    """The places that a stub in any known folder points at."""
    out: set[str] = set()
    for path in all_folders():
        m = read_manifest(path)
        if m is not None:
            out.add(_slot_name(m))
    return out


def _free_place(path: str) -> Path:
    """A place for a new archive of this folder. Its usual one, unless an
    archive that is still needed is in it: the folder it was made from may
    have been renamed or copied since, and this may be a new project under
    the old name."""
    first = remote_dir(path)
    if first.name in _referenced():
        return first.with_name(f"{first.name}-{secrets.token_hex(4)}")
    try:
        state = json.loads((first / "manifest.json").read_text()).get("state")
    except FileNotFoundError:
        return first                                  # never finished: nothing was removed for it
    except (OSError, ValueError, AttributeError):
        state = None                                  # something is there that can't be read: leave it
    return first if state == "restored" else first.with_name(f"{first.name}-{secrets.token_hex(4)}")


# ─── scanning a tree ──────────────────────────────────────────────────────

@dataclass
class Scan:
    files: int = 0
    dirs: int = 0
    symlinks: int = 0
    bytes: int = 0
    newest: float = 0.0           # newest read or change of any regular file
    digest: str = ""              # of every entry's path, type, size, mtime, mode
    problems: dict[str, list[str]] = field(default_factory=dict)     # kind → where
    owners: dict[int, int] = field(default_factory=dict)             # other users' entries: uid → how many
    locked_owners: dict[int, int] = field(default_factory=dict)      # of the "locked" ones: uid → how many
    worktree_of: str = ""         # the other checkout a .git file points into
    top: list[str] = field(default_factory=list)
    by_top: dict[str, int] = field(default_factory=dict)             # top-level entry → bytes under it

    def problem(self, kind: str, where: str) -> None:
        self.problems.setdefault(kind, []).append(where)

    def problem_list(self, root: str) -> list[Problem]:
        """What stands in the way of archiving this tree ("block") and
        what archiving it would cost ("note"), each with who or what
        exactly and the step that clears it."""
        me_uid = os.getuid()
        me = _user_name(me_uid)
        q = shlex.quote
        out: list[Problem] = []
        p = self.problems

        def owners(count: dict[int, int]) -> str:
            return ", ".join(_user_name(u) for u, _n in sorted(count.items(), key=lambda x: -x[1]))

        if "locked" in p:
            where = p["locked"]
            others = {u: n for u, n in self.locked_owners.items() if u != me_uid}
            tops = sorted({w.split(os.sep)[0] for w in where})
            if others:
                out.append(Problem(
                    "locked", f"Parts of it belong to {owners(others)}, and {me} can't read or remove them.",
                    "Make them yours, then archive again:", _where(where),
                    "sudo chown -R " + q(f"{me}:") + " " + " ".join(q(os.path.join(root, t)) for t in tops[:4])))
            else:
                out.append(Problem(
                    "locked", f"Parts of it can't be read or removed: {me} has no permission on them.",
                    "Give yourself permission, then archive again:", _where(where),
                    f"chmod -R u+rwX {q(root)}"))
        elif "foreign" in p:
            where = p["foreign"]
            out.append(Problem(
                "foreign", f"{len(where):,} of its files belong to another user ({owners(self.owners)}).",
                f"They will come back as {me}'s.", _where(where), level="note"))
        if "mount" in p:
            out.append(Problem("mount", "Another filesystem is mounted inside it.", "Unmount it first.",
                               f"At {_examples(p['mount'])}."))
        if "worktrees" in p:
            where = p["worktrees"]
            out.append(Problem(
                "git-worktrees",
                f"{_plural(len(where), 'other git checkout depends', 'other git checkouts depend')} on it "
                "(git worktrees).",
                "Remove them first, or leave this project where it is.",
                _examples([_short(w) for w in where]),
                f"git -C {q(root)} worktree remove {q(where[0])}" if len(where) == 1 and root else ""))
        if "worktree-of" in p:
            where = p["worktree-of"]
            nested = [os.path.dirname(w) for w in where if w != ".git"]
            out.append(Problem(
                "git-worktree",
                ("It is" if not nested else f"{_examples(nested)} inside it is") + " a git worktree of another checkout.",
                "Its history lives in that repository: archive that instead, or remove this worktree.",
                _short(self.worktree_of) if self.worktree_of else ""))
        if "special" in p:
            where = p["special"]
            out.append(Problem("special", f"{_plural(len(where), 'device file or pipe', 'device files or pipes')} "
                               "in it can't be archived.",
                               "Remove them; they are usually left over from something that ran.",
                               _examples(where)))
        return out

    def refusal(self) -> str | None:
        """Why this tree can't be archived faithfully, in one string, or None."""
        probs = [x for x in self.problem_list("") if x.level == "block"]
        return "; ".join(x.text for x in probs) if probs else None


def _main_checkout(git_file: str) -> str:
    """The repository a worktree's ``.git`` file points into."""
    try:
        with open(git_file) as f:
            line = f.readline().strip()
    except OSError:
        return ""
    target = line[7:].strip() if line.startswith("gitdir:") else ""
    return target.split("/.git/")[0] if "/.git/" in target else ""


def _live_worktrees(git_dir: str) -> list[str]:
    """Folders that are worktrees of this repository and still exist (a
    worktree that was deleted without ``git worktree prune`` leaves an
    entry behind: nothing depends on that)."""
    out: list[str] = []
    try:
        entries = list(os.scandir(os.path.join(git_dir, "worktrees")))
    except OSError:
        return out
    for e in entries:
        try:
            with open(os.path.join(e.path, "gitdir")) as f:
                where = os.path.dirname(f.readline().strip())
        except OSError:
            out.append(e.name)             # can't tell: count it
            continue
        if os.path.isdir(where):
            out.append(where)
    return sorted(out)


def _gitdir_outside(git_file: str, root: str) -> bool:
    """A ``.git`` FILE names the real git directory. Outside the project it
    is another checkout's (a linked worktree): useless without it."""
    try:
        with open(git_file) as f:
            line = f.readline().strip()
    except OSError:
        return False
    if not line.startswith("gitdir:"):
        return False
    target = os.path.normpath(os.path.join(os.path.dirname(git_file), line[7:].strip()))
    return not (target == root or target.startswith(root + os.sep))


_GIT_READS = (".git", ".gitignore", ".gitattributes", ".gitmodules", ".mailmap")


def _lock(out: "Scan", d: str, root: str) -> None:
    rel = os.path.relpath(d, root)
    if rel in out.problems.get("locked", ()):
        return
    out.problem("locked", rel)
    with contextlib.suppress(OSError):
        uid = os.lstat(d).st_uid
        out.locked_owners[uid] = out.locked_owners.get(uid, 0) + 1


def scan(root: str, *, skip: tuple[str, ...] = ()) -> Scan:
    """Walk the tree once: totals, a digest of its exact state, and what
    an archive made by this user can't deal with or would change:

    * "locked": entries this user can't read, and folders it can't remove
      things from (another user's folders, as a rule). Nothing can be done
      with those without changing their owner or permissions.
    * "foreign": another user's entries that CAN be read and removed.
      Archivable, but they come back owned by this user.
    * a mount point inside it;
    * git links to other checkouts, in either direction.

    ``skip``: top-level names to leave out (the stub files)."""
    out = Scan()
    me = os.getuid()
    h = hashlib.sha256()
    try:
        root_dev = os.lstat(root).st_dev
    except OSError as exc:
        raise ArchiveError(f"can't read {root}: {exc.strerror}")
    stack = [root]
    while stack:
        d = stack.pop()
        try:
            entries = sorted(os.scandir(d), key=lambda e: e.name)
        except OSError:
            _lock(out, d, root)                # can't even be listed
            continue
        if entries and d != root and not os.access(d, os.W_OK | os.X_OK):
            _lock(out, d, root)                # things in it, and they can't be removed from it
        for e in entries:
            rel = os.path.relpath(e.path, root)
            if d == root:
                if e.name in skip:
                    continue
                out.top.append(e.name)
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                out.problem("locked", rel)
                continue
            mode = st.st_mode
            if stat.S_ISSOCK(mode):
                continue                       # a runtime leftover; tar skips it too
            foreign = st.st_uid != me
            if foreign:
                out.owners[st.st_uid] = out.owners.get(st.st_uid, 0) + 1
            # A file has to be readable; a folder is judged when it is
            # opened (above): an empty one of somebody else's is no trouble.
            if stat.S_ISREG(mode) and not ((not foreign and mode & stat.S_IRUSR) or os.access(e.path, os.R_OK)):
                out.problem("locked", rel)
                out.locked_owners[st.st_uid] = out.locked_owners.get(st.st_uid, 0) + 1
            elif foreign:
                out.problem("foreign", rel)
            h.update(f"{rel}\0{mode}\0{st.st_size if stat.S_ISREG(mode) else 0}\0{st.st_mtime_ns}\n".encode(
                "utf-8", "surrogateescape"))
            if stat.S_ISDIR(mode):
                out.dirs += 1
                if st.st_dev != root_dev:
                    out.problem("mount", rel)
                    continue
                if e.name == ".git":
                    for w in _live_worktrees(e.path):
                        out.problem("worktrees", w)
                stack.append(e.path)
            elif stat.S_ISLNK(mode):
                out.symlinks += 1
                with contextlib.suppress(OSError):
                    h.update(os.readlink(e.path).encode("utf-8", "surrogateescape"))
            elif stat.S_ISREG(mode):
                out.files += 1
                out.bytes += st.st_size
                top = rel.split(os.sep, 1)[0]
                out.by_top[top] = out.by_top.get(top, 0) + st.st_size
                # Read counts as use, except where git itself reads (looking at
                # a project's details runs git in it, and would reset this).
                read = 0.0 if e.name in _GIT_READS or rel.startswith(".git" + os.sep) or f"{os.sep}.git{os.sep}" in rel \
                    else st.st_atime
                out.newest = max(out.newest, st.st_mtime, read)
                if e.name == ".git" and _gitdir_outside(e.path, root):
                    out.problem("worktree-of", rel)
                    out.worktree_of = out.worktree_of or _main_checkout(e.path)
            else:
                out.problem("special", rel)
    out.digest = h.hexdigest()
    out.top.sort()
    return out


# ─── is anything using it ─────────────────────────────────────────────────

def _me() -> dict[str, Any]:
    return {"pid": os.getpid(), "start": tmux._proc_start_time(os.getpid())}


def _owner_alive(m: dict[str, Any]) -> bool:
    """The ccpipe that is in the middle of this one still runs."""
    o = m.get("owner")
    return (isinstance(o, dict) and isinstance(o.get("pid"), int) and o.get("start") is not None
            and tmux._proc_start_time(o["pid"]) == o["start"])


def _under(child: str, parent: str) -> bool:
    return child == parent or child.startswith(parent.rstrip("/") + "/")


def _procs_in(path: str) -> str | None:
    """A process whose working directory is in the folder: what it is."""
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return None
    for pid in pids:
        try:
            cwd = os.readlink(f"/proc/{pid}/cwd")
        except OSError:
            continue
        if _under(cwd, path):
            return _describe_proc(int(pid), cwd, path)
    return None


def _describe_proc(pid: int, cwd: str, path: str) -> str:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            cmd = " ".join(a.decode("utf-8", "replace") for a in f.read().split(b"\0") if a)
    except OSError:
        cmd = ""
    if not cmd:
        with contextlib.suppress(OSError):
            with open(f"/proc/{pid}/comm") as f:
                cmd = f.read().strip()
    cmd = (cmd[:77] + "…") if len(cmd) > 78 else cmd
    rel = os.path.relpath(cwd, path)
    return f"`{cmd or 'a process'}` (pid {pid}" + (f", in {rel}/" if rel != "." else "") + ")"


@dataclass
class _Snapshot:
    """What is running right now, gathered once for many folders."""
    procs: list[tuple[int, str]]                     # pid, working directory
    # name, state, what it mounts from the host (path, may it write there)
    containers: list[tuple[str, str, list[tuple[str, bool]]]]
    mounts: list[str]
    at: float
    units: list[units.Unit] = field(default_factory=list)      # services, timers, cron jobs


_snap: _Snapshot | None = None
SNAPSHOT_TTL_S = 20.0


def _snapshot(fresh: bool = False) -> _Snapshot:
    """``fresh``: look now. For anything the user just acted on ("Check
    again") and for the decision to remove files; the cached one only
    spares a list of many folders the same look over and over."""
    global _snap
    if fresh or _snap is None or time.monotonic() - _snap.at >= SNAPSHOT_TTL_S:
        _snap = _look_around()
    return _snap


def _look_around() -> _Snapshot:
    procs: list[tuple[int, str]] = []
    with contextlib.suppress(OSError):
        for pid in os.listdir("/proc"):
            if pid.isdigit():
                with contextlib.suppress(OSError):
                    procs.append((int(pid), os.readlink(f"/proc/{pid}/cwd")))
    containers: list[tuple[str, str, list[tuple[str, bool]]]] = []
    exe = shutil.which("docker")
    if exe:
        try:
            ids = subprocess.run([exe, "ps", "-aq"], capture_output=True, text=True, timeout=15).stdout.split()
            if ids:
                raw = subprocess.run(
                    [exe, "inspect", "--format",
                     "{{.Name}}\t{{.State.Status}}\t{{range .Mounts}}{{.RW}} {{.Source}}\t{{end}}", *ids[:300]],
                    capture_output=True, text=True, timeout=30).stdout
                for line in raw.splitlines():
                    name, state, *sources = line.split("\t")
                    mounts = [x.partition(" ") for x in sources if x]
                    containers.append((name.lstrip("/"), state, [(src, rw == "true") for rw, _, src in mounts if src]))
        except (OSError, subprocess.SubprocessError, ValueError):
            pass                                      # Docker can't be asked: not a reason to refuse
    return _Snapshot(procs, containers, [mp for mp, _t, _src in _mount_table()], time.monotonic(), units.look())


def git_links(path: str) -> Problem | None:
    """A git reason the folder can't stand alone (cheap: no tree walk)."""
    git = os.path.join(path, ".git")
    if os.path.isfile(git) and _gitdir_outside(git, path):
        probe = Scan(worktree_of=_main_checkout(git))
        probe.problem("worktree-of", ".git")
        return probe.problem_list(path)[0]
    live = _live_worktrees(git)
    if live:
        probe = Scan()
        probe.problems["worktrees"] = live
        return probe.problem_list(path)[0]
    return None


def _busy_all(path: str, snap: _Snapshot) -> list[Problem]:
    """Everything outside ccpipe's sessions that is using the folder: all
    of it, so the user hears every thing to deal with at once and not one
    per attempt. A container that is running blocks; one that isn't is a
    note (it would find the folder empty if it were started meanwhile)."""
    out: list[Problem] = []
    me = os.getpid()
    procs = [(pid, cwd) for pid, cwd in snap.procs if pid != me and _under(cwd, path)]
    if procs:
        more = len(procs) - 1
        out.append(Problem(
            "process", "A process is running in it." if not more else f"{len(procs)} processes are running in it.",
            f"Stop {'them' if more else 'it'} first.",
            _describe_proc(procs[0][0], procs[0][1], path) + (f", and {_plural(more, 'other')}" if more else "")))
    mounted = [mp for mp in snap.mounts if mp != path and _under(mp, path)]
    if mounted:
        out.append(Problem("mount", "Something is mounted inside it.", "Unmount it first.",
                           f"At {_examples([os.path.relpath(m, path) for m in mounted])}."))
    home = os.path.realpath(str(Path.home()))
    for name, state, sources in snap.containers:
        inside = next((src for src, _rw in sources if _under(src, path)), None)
        if inside is not None:
            what = "the whole folder" if inside == path else f"its {os.path.relpath(inside, path)}/ folder"
            if state == "running":
                out.append(Problem("container", f"The Docker container {name} is running on it.",
                                   "Stop and remove it first:", f"It uses {what}.",
                                   f"docker rm -f {shlex.quote(name)}"))
            else:
                out.append(Problem("container", f"The stopped Docker container {name} uses {what}.",
                                   "If it is started while the project is archived, it will find that folder empty.",
                                   level="note"))
            continue
        # A container that mounts a folder this one is in may or may not
        # care about it. One that sees the whole disk or home (monitoring,
        # backups), or can only read, says nothing about this project.
        above = next((src for src, rw in sources if rw and _under(path, src) and not _under(home, src)), None)
        if above is not None and state == "running":
            out.append(Problem("container", f"The running Docker container {name} can use it: it mounts {_short(above)}.",
                               "If it works on this project, stop it first.", level="note"))
    out += [_unit_problem(u, used, path) for u in snap.units if (used := u.uses(path))]
    link = git_links(path)
    if link:
        out.append(link)
    return out


def _unit_problem(u: units.Unit, used: str, path: str) -> Problem:
    what = "the folder itself" if used == path else os.path.relpath(used, path)
    sc = "systemctl --user" if u.scope == "user" else "sudo systemctl"
    about = f"{u.description}. " if u.description and u.description != u.name else ""
    if u.scope == "cron":
        return Problem("timer", "A cron job uses it.", "While the project is archived it will fail each time. To take "
                       "it out first:", f"It uses {what}: {u.name[:200]}", "crontab -e", "note")
    if u.running:
        return Problem("service", f"The service {u.name} is running from it.", "Switch it off first:",
                       f"{about}It uses {what}.", f"{sc} disable --now {shlex.quote(u.name)}")
    starter = u.triggers[0] if u.triggers else u.name
    return Problem("timer", f"{starter} starts something in it.",
                   "While the project is archived that will fail each time. To switch it off first:",
                   f"{about}It uses {what}.", f"{sc} disable --now {shlex.quote(starter)}", "note")


def _busy(path: str, snap: _Snapshot) -> Problem | None:
    """The first thing that blocks (notes don't)."""
    return next((x for x in _busy_all(path, snap) if x.level == "block"), None)


async def in_use(path: str) -> Problem | None:
    """Why the folder can't be archived right now (something uses it), or
    None: as things are at this moment, nothing remembered. Everything here
    is quick; the file-by-file checks are ``scan``."""
    sessions, complete = await tmux.list_sessions_checked()
    if not complete:
        return Problem("tmux", "tmux didn't answer, so running sessions can't be ruled out.",
                       "Try again in a moment.")
    live = {s.name for s in sessions}
    meta = await asyncio.to_thread(session_meta.load)
    hit = _session_in(path, live, {n: e.get("cwd") for n, e in meta.items()})
    if hit:
        return hit
    return await asyncio.to_thread(lambda: _busy(path, _snapshot(fresh=True)))


def _session_in(path: str, live: set[str], cwds: dict[str, str | None]) -> Problem | None:
    for name in sorted(live):
        cwd = cwds.get(name)
        if not cwd:
            continue
        if cwd == path:
            return Problem("session", f"Session {name} is running in it.",
                           "Stop it first (its \u22ee menu \u2192 stop).")
        if _under(cwd, path):
            return Problem("session", f"Session {name} is running inside it.", "Stop that session first.",
                           f"In {os.path.relpath(cwd, path)}/.")
        if _under(path, cwd):
            return Problem("session", f"It is inside the folder of session {name}, which is running.",
                           "Stop that session first.")
    return None


def forbidden(path: str) -> Problem | None:
    """Folders that are never archived, whatever is in them."""
    home = os.path.realpath(str(Path.home()))
    p = os.path.realpath(path)
    if p in ("/", home) or _under(home, p):
        return Problem("never", "The home directory, and anything that contains it, is never archived.", "")
    own = os.path.realpath(os.path.join(os.path.dirname(__file__), "..", ".."))
    if _under(p, own) or _under(own, p):
        return Problem("never", "This is the folder ccpipe itself runs from.", "")
    never = [str(state_dir()), os.path.join(home, ".claude"), os.path.join(home, ".config"),
             os.path.join(home, ".local"), os.path.join(home, ".ssh")]
    base = archive_dir()
    if base is not None:
        never.append(str(base))
    for n in never:
        n = os.path.realpath(n)
        if _under(p, n) or _under(n, p):
            return Problem("never", f"It contains, or is inside, {n}, which holds ccpipe's or Claude's own "
                           "files and is never archived.", "")
    return None


# ─── jobs ─────────────────────────────────────────────────────────────────

@dataclass
class Job:
    path: str
    kind: str                     # "archive" | "restore"
    by: str = "manual"
    phase: str = "waiting"
    done: int = 0
    total: int = 0
    started: float = field(default_factory=time.time)
    finished: float | None = None
    error: str | None = None
    problems: list[dict[str, str]] = field(default_factory=list)     # each reason with its fix
    result: dict[str, Any] = field(default_factory=dict)             # what it achieved, for the log
    cancel: bool = False
    why_cancelled: str = "cancelled"          # or that ccpipe was being restarted
    # Local files have been removed (archive): what an error may say depends on it.
    removed: bool = False
    # The user has seen what archiving this one costs (the notes) and said yes.
    accept_notes: bool = False
    # A restore asked for while the folder was still being archived.
    queued_behind: "Job | None" = None
    # Those notes, as found by the look before the job (a stopped container
    # that uses the folder is not something the job's own scan sees).
    notes: list[dict[str, str]] = field(default_factory=list)
    # Auto jobs only: refuse unless no file was read or changed for this long.
    unused_days: int = 0
    procs: list[subprocess.Popen[bytes]] = field(default_factory=list)
    # Guards the step into "removing": a cancel either lands before it or not at all.
    lock: threading.Lock = field(default_factory=threading.Lock)

    def public(self) -> dict[str, Any]:
        pct = round(100 * self.done / self.total) if self.total else None
        return {"kind": self.kind, "phase": self.phase, "pct": None if pct is None else min(100, pct),
                "started": int(self.started), "finished": int(self.finished) if self.finished else None,
                "by": self.by, "error": self.error, "problems": self.problems, "result": self.result}

    @property
    def active(self) -> bool:
        return self.finished is None


LOG_MAX = 200
_checks: dict[str, dict[str, Any]] = {}      # folder → what the last look at it found (see survey)


def _log_file() -> Path:
    return state_dir() / "archive_log.json"


def _record(job: Job) -> None:
    """Add a finished job to the activity log (the nightly pass runs while
    nobody is looking: this is how to see what it did, and why not)."""
    from . import statefile
    target = _log_file()
    data = statefile.read_json(target)
    events = data if isinstance(data, list) else []
    events.append({"at": int(job.finished or time.time()), "path": job.path, "name": os.path.basename(job.path),
                   "kind": job.kind, "by": job.by, "ok": job.error is None, "error": job.error,
                   "problems": job.problems, "seconds": int((job.finished or time.time()) - job.started),
                   **job.result})
    statefile.write(target, json.dumps(events[-LOG_MAX:], indent=1).encode() + b"\n")


def recent(limit: int = 20, path: str | None = None) -> list[dict[str, Any]]:
    """The latest jobs, newest first (all, or one folder's)."""
    from . import statefile
    data = statefile.read_json(_log_file())
    events = [e for e in data if isinstance(e, dict)] if isinstance(data, list) else []
    if path:
        events = [e for e in events if e.get("path") == path]
    return events[::-1][:limit]


_jobs: dict[str, Job] = {}
_tasks: dict[asyncio.Task[None], Job] = {}
_one_at_a_time: asyncio.Lock | None = None


def job_of(path: str) -> Job | None:
    return _jobs.get(path)


def _niced(argv: list[str]) -> list[str]:
    """At idle CPU and disk priority: an archive is never urgent."""
    pre: list[str] = []
    if shutil.which("setpriv"):
        # If ccpipe goes (a restart mid-job), so do tar and zstd: a restore
        # left unpacking behind a restarted ccpipe would fight recover().
        pre += ["setpriv", "--pdeathsig", "KILL"]
    if shutil.which("nice"):
        pre += ["nice", "-n", "19"]
    if shutil.which("ionice"):
        pre += ["ionice", "-c", "3"]
    return pre + argv


def _read_chars(pid: int) -> int:
    try:
        with open(f"/proc/{pid}/io") as f:
            for line in f:
                if line.startswith("rchar:"):
                    return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return 0


def _run(job: Job, argvs: list[list[str]], *, cwd: str | None = None, meter: int = 0,
         ok: tuple[int, ...] = (0,), what: str = "") -> str:
    """Run one command, or a pipeline of them, to the end. ``job.done``
    follows how much process ``meter`` has read. Returns the last
    command's output (capped). ArchiveError when one fails or on cancel."""
    errs = [tempfile.TemporaryFile() for _ in argvs]
    out = tempfile.TemporaryFile()
    procs: list[subprocess.Popen[bytes]] = []
    try:
        prev = None
        for i, argv in enumerate(argvs):
            last = i == len(argvs) - 1
            p = subprocess.Popen(_niced(argv), cwd=cwd, stdin=prev, stdout=out if last else subprocess.PIPE,
                                 stderr=errs[i])
            if prev is not None:
                prev.close()
            prev = p.stdout
            procs.append(p)
        job.procs = procs
        base = job.done
        while any(p.poll() is None for p in procs):
            if job.cancel:
                raise ArchiveError(job.why_cancelled)
            job.done = base + _read_chars(procs[meter].pid)
            time.sleep(0.2)
        if job.cancel:                       # it killed them, which is not their failure
            raise ArchiveError(job.why_cancelled)
        for i, p in enumerate(procs):
            if p.returncode not in ok:
                errs[i].seek(0)
                tail = errs[i].read()[-600:].decode("utf-8", "replace").strip().splitlines()
                tool = next((os.path.basename(a) for a in argvs[i] if a in ("tar", "zstd", "sha256sum")),
                            os.path.basename(argvs[i][0]))
                said = " | ".join(t.strip() for t in tail[-3:]) or "it gave no message"
                raise ArchiveError(Problem(
                    "tool", f"{(what or 'a step').capitalize()} failed: {tool} stopped with an error "
                    f"(exit {p.returncode}): {said}.",
                    "Nothing was removed. If it keeps happening, the full output is in ccpipe's log."))
        out.seek(0)
        return out.read(65536).decode("utf-8", "replace")
    finally:
        for p in procs:
            if p.poll() is None:
                with contextlib.suppress(OSError):
                    p.kill()
            with contextlib.suppress(Exception):
                p.wait(timeout=10)
        job.procs = []
        for f in (*errs, out):
            f.close()


def _tar_meta() -> list[str]:
    return ["--xattrs", "--xattrs-include=user.*", "--acls"] if _probe_tools().get("meta") else []


def _pack(job: Job, parent: str, names: list[str], target: Path, what: str, keep_atime: bool = True) -> None:
    """tar the named entries of ``parent`` through zstd into ``target``.
    ``keep_atime`` off for a tree with another user's files in it: tar
    opens with O_NOATIME, which the kernel only allows a file's owner
    (measured: "Cannot open: Operation not permitted")."""
    threads = max(1, min(4, (os.cpu_count() or 2) // 2))
    _run(job, [
        ["tar", "--create", "--file=-", f"--directory={parent}", "--format=posix",
         "--pax-option=delete=atime,delete=ctime", "--sparse", "--numeric-owner",
         # Don't touch access times: a failed attempt must not make the
         # project look "read today" to the next nightly pass.
         *(["--atime-preserve=system"] if keep_atime else []),
         "--warning=no-file-ignored", *_tar_meta(), "--", *names],
        ["zstd", f"-{_level()}", "--long=27", f"-T{threads}", "-q", "-f", "-o", str(target)],
    ], what=f"packing {what}")
    fd = os.open(target, os.O_RDONLY)
    try:
        os.fsync(fd)                              # on the archive disk, not in a cache
        # And read from there: forget this machine's copy of it, or the
        # check that follows would compare the tree with that.
        with contextlib.suppress(OSError, AttributeError):
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
    finally:
        os.close(fd)


def _compare(job: Job, parent: str, source: Path, what: str, keep_atime: bool = True) -> None:
    """Unpack the archive again and compare it with the tree it came from."""
    diff = _run(job, [
        ["zstd", "-d", "--long=27", "-q", "-c", str(source)],
        ["tar", "--compare", "--file=-", f"--directory={parent}", "--numeric-owner",
         *(["--atime-preserve=system"] if keep_atime else [])],
    ], ok=(0, 1), what=f"checking {what}")
    lines = [line for line in diff.splitlines() if line.strip()]
    if lines:
        raise ArchiveError(Problem(
            "changed", f"{what.capitalize()} changed while it was being archived: "
            f"{_plural(len(lines), 'difference')} from the copy, the first being \u201c{lines[0][:160]}\u201d.",
            "Nothing was changed. Something is still writing to it; try again when it is quiet."))


def _sha256(job: Job, target: Path) -> str:
    out = _run(job, [["sha256sum", "--", str(target)]], what="hashing the archive")
    digest = out.split()[0] if out.split() else ""
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ArchiveError("could not hash the archive")
    return digest


def _clean_url(url: str) -> str:
    return re.sub(r"://[^@/\s]+@", "://", url)        # a token in a remote URL stays out


def _git_info(path: str) -> dict[str, Any] | None:
    if not os.path.isdir(os.path.join(path, ".git")) or not shutil.which("git"):
        return None

    def git(*args: str) -> str:
        try:
            # No optional locks: `git status` would rewrite the index.
            # checkStat=minimal: after a restore the inodes differ, and it
            # would otherwise read every file again (and so "use" it).
            return subprocess.run(["git", "--no-optional-locks", "-c", "core.checkStat=minimal", "-C", path, *args],
                                  capture_output=True, text=True, timeout=20).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ""

    remotes = {}
    for line in git("remote", "-v").splitlines():
        parts = line.split()
        if len(parts) >= 2:
            remotes[parts[0]] = _clean_url(parts[1])
    return {"head": git("rev-parse", "HEAD") or None, "branch": git("rev-parse", "--abbrev-ref", "HEAD") or None,
            "uncommitted": bool(git("status", "--porcelain")), "remotes": remotes,
            "last_commit": git("log", "-1", "--format=%cI %s")[:200] or None}


def conversation_dirs(path: str) -> list[str]:
    """Claude's transcript folders that belong to this project and nothing
    else: the one for the folder itself and those of folders inside it.
    Names inside ~/.claude/projects.

    Claude names them after the path with every other character turned into
    "-", so ``my-app``, ``my_app`` and ``my/app`` share one. What a folder
    holds is checked against the directory its transcripts record; one that
    is shared stays where it is (``conversations_shared_with``)."""
    own = claude_project_dir(path)
    out = [own.name] if own.is_dir() and not conversations_shared_with(path) else []
    try:
        candidates = [d for d in os.scandir(own.parent) if d.is_dir() and d.name.startswith(own.name + "-")]
    except OSError:
        return out
    for d in candidates:
        cwds = _recorded_cwds(d.path)
        if cwds and all(_under(c, path) for c in cwds):
            out.append(d.name)
    return sorted(out)


def conversations_shared_with(path: str) -> list[str]:
    """Other folders whose conversations are in this project's transcript
    folder: by what the transcripts say, or by simply existing."""
    own = claude_project_dir(path)
    if not own.is_dir():
        return []
    out = {c for c in _recorded_cwds(str(own)) if not _under(c, path)}
    near = set(all_folders())
    with contextlib.suppress(OSError):
        near.update(e.path for e in os.scandir(os.path.dirname(path)) if e.is_dir(follow_symlinks=False))
    out.update(p for p in near if p != path and claude_project_dir(p) == own and os.path.isdir(p))
    return sorted(out)


def _recorded_cwds(transcripts: str) -> set[str]:
    """The directories that the transcripts in this folder were started in."""
    out: set[str] = set()
    try:
        files = [f.path for f in os.scandir(transcripts) if f.name.endswith(".jsonl")]
    except OSError:
        return out
    for path in files:
        with contextlib.suppress(OSError), open(path, errors="replace") as f:
            for _ in range(60):
                line = f.readline()
                if not line:
                    break
                try:
                    cwd = json.loads(line).get("cwd")
                except (ValueError, AttributeError):
                    continue
                if isinstance(cwd, str) and cwd.startswith("/"):
                    out.add(os.path.realpath(cwd))
                    break
    return out


def _check_archive_disk(path: str, need: int) -> Path:
    """The folder's place on the archive disk, made ready. Refuses an
    archive directory on the project's own filesystem (an unmounted share
    would otherwise fill the local disk it was meant to relieve)."""
    base = archive_dir()
    if base is None:
        raise ArchiveError("no archive directory is set up")
    try:
        os.listdir(base)                         # wakes an automount
        if os.environ.get(SAME_FS_ENV) != "1" and _same_disk(str(base), path):
            raise ArchiveError(Problem(
                "destination", f"The archive directory {base} is on the same disk as the project: "
                "the share isn't mounted there.",
                " ".join(x for x in ("Mount the share, then try again.", _setup_hint()) if x)))
        dest = _free_place(path)
        dest.mkdir(parents=True, exist_ok=True)
        vfs = os.statvfs(dest)
    except OSError as exc:
        raise ArchiveError(Problem(
            "destination", f"The archive directory {base} couldn't be opened: {exc.strerror or exc}.",
            " ".join(x for x in ("Check that the share is mounted and its server is up, then try again.",
                                 _setup_hint()) if x)))
    room = vfs.f_bavail * vfs.f_frsize
    if room < need + (64 << 20):
        raise ArchiveError(Problem(
            "space", f"There isn't enough room in the archive directory {base}: this project needs up to "
            f"{_size(need)} and {_size(room)} is free there.",
            "Free some space there (or raise its quota), then try again."))
    return dest


def _note_text(m: dict[str, Any]) -> str:
    when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(m["archived_at"]))
    c, a = m["content"], m["archive"]
    git = m.get("git") or {}
    lines = [
        "# This project is archived",
        "",
        f"ccpipe moved the contents of `{m['path']}` to the archive on {when}",
        f"({c['files']} files, {c['bytes'] / 2**30:.2f} GB). Nothing is lost: it comes back when its",
        "session is opened in ccpipe (or with \"restore project\" in the session's menu).",
        "",
        "By hand, if ccpipe isn't available:",
        "",
        "```",
        f"cd {json.dumps(m['path'])}",
        f"sha256sum {json.dumps(os.path.join(a['dir'], a['project']['file']))}   # {a['project']['sha256']}",
        f"zstd -dc --long=27 {json.dumps(os.path.join(a['dir'], a['project']['file']))} "
        "| tar -xpf - --strip-components=1",
        f"rm {MANIFEST} {NOTE}",
        "```",
        "",
    ]
    if a.get("conversations"):
        lines += ["Claude's conversations for it are in `" + a["conversations"]["file"] + "` next to it",
                  "(unpack in `~/.claude/projects`).", ""]
    if git.get("head"):
        lines += [f"Git: `{git['head'][:12]}` on `{git.get('branch')}`"
                  + (", with uncommitted changes" if git.get("uncommitted") else "")
                  + (f"; remotes: {', '.join(git['remotes'].values())}" if git.get("remotes") else "") + ".", ""]
    lines += [f"Details: `{MANIFEST}` in this folder.", ""]
    return "\n".join(lines)


def _remove_local(path: str, convo: list[str]) -> int:
    """Remove everything in the folder but the stub. Returns what couldn't go."""
    left = 0
    for e in list(os.scandir(path)):
        if e.name in STUB:
            continue
        try:
            if e.is_dir(follow_symlinks=False):
                shutil.rmtree(e.path)
            else:
                os.unlink(e.path)
        except OSError as exc:
            left += 1
            log.warning("archive: could not remove %s: %s", e.path, exc)
    base = claude_project_dir(path).parent
    for name in convo:
        with contextlib.suppress(OSError):
            shutil.rmtree(base / name)
    return left


def _free(path: str) -> int:
    v = os.statvfs(path)
    return v.f_bavail * v.f_frsize


def _settle(path: str) -> None:
    """Have the filesystem account for what was just removed: btrfs only
    gives the space back when its transaction commits, half a minute later
    by itself, and the figure is wanted now (for the manifest: it is what a
    restore will need)."""
    try:
        import ctypes
        fd = os.open(path, os.O_RDONLY)
        try:
            ctypes.CDLL(None, use_errno=True).syncfs(fd)
        finally:
            os.close(fd)
    except (OSError, AttributeError):
        pass


def _do_archive(job: Job, last_look: Callable[[], Problem | None] | None = None) -> None:
    """``last_look``: is anything using the folder, asked right before its
    files are removed (``_run_job`` passes one that knows the sessions)."""
    path = job.path
    tools = _probe_tools()
    job.phase = "scanning"
    before = scan(path)
    found = before.problem_list(path)
    blockers = [x for x in found if x.level == "block"]
    if blockers:
        raise ArchiveError(blockers)
    notes = [x for x in found if x.level == "note"]
    agreed = {n.get("code") for n in job.notes}
    if notes and (not job.accept_notes or (agreed and any(x.code not in agreed for x in notes))):
        raise NeedsOk(notes)
    own_files_only = "foreign" not in before.problems
    if before.files == 0:
        raise ArchiveError(Problem("empty", "There are no files in it, so there is nothing to archive."))
    if job.unused_days and time.time() - before.newest < job.unused_days * 86400:
        raise ArchiveError(Problem(
            "recent", f"A file in it was read or changed {int((time.time() - before.newest) // 86400)} days ago; "
            f"the nightly pass only takes projects untouched for {job.unused_days} days.",
            "It will be looked at again tomorrow night. It can still be archived by hand."))
    convo = conversation_dirs(path)
    convo_root = str(claude_project_dir(path).parent)
    convo_before = {c: scan(os.path.join(convo_root, c)) for c in convo}
    convo_bytes = sum(x.bytes for x in convo_before.values())
    job.total = 2 * (before.bytes + convo_bytes)        # read once to pack, once to compare
    dest = _check_archive_disk(path, before.bytes + convo_bytes)
    tag = secrets.token_hex(4)
    parent, base = os.path.dirname(path), os.path.basename(path)
    tmp_p, tmp_c = dest / f"project.tar.zst.tmp-{tag}", dest / f"conversations.tar.zst.tmp-{tag}"
    try:
        job.phase = "copying"
        _pack(job, parent, [base], tmp_p, "the project", own_files_only)
        job.done = before.bytes
        if convo:
            _pack(job, convo_root, convo, tmp_c, "the conversations")
        job.done = job.total // 2
        job.phase = "verifying"
        # The compare reads the archive, not the tree, through the meter;
        # show it as the second half all the same.
        half = job.done
        _compare(job, parent, tmp_p, "the project", own_files_only)
        if convo:
            _compare(job, convo_root, tmp_c, "the conversations")
        job.done = half
        sha_p = _sha256(job, tmp_p)
        sha_c = _sha256(job, tmp_c) if convo else None
        after = scan(path)
        if after.digest != before.digest:
            raise ArchiveError(Problem("changed", "Files in it changed while it was being archived.",
                                       "Nothing was removed. Something is still writing to it; try again when "
                                       "it is quiet."))
        if any(scan(os.path.join(convo_root, c)).digest != x.digest for c, x in convo_before.items()):
            raise ArchiveError(Problem("changed", "Claude's conversations for it changed while it was being archived.",
                                       "Nothing was removed. A Claude is still at work on it somewhere; try again "
                                       "when it is done."))
        job.done = job.total
        size_p = tmp_p.stat().st_size
        size_c = tmp_c.stat().st_size if convo else 0
        meta = session_meta.load()
        manifest: dict[str, Any] = {
            "format": FORMAT, "state": "removing", "owner": _me(), "archived_at": int(time.time()), "by": job.by,
            "host": socket.gethostname(), "path": path,
            "archive": {"dir": str(dest),
                        "project": {"file": "project.tar.zst", "bytes": size_p, "sha256": sha_p},
                        "conversations": ({"file": "conversations.tar.zst", "bytes": size_c, "sha256": sha_c,
                                           "dirs": convo, "plain_bytes": convo_bytes} if convo else None)},
            "content": {"files": before.files, "dirs": before.dirs, "symlinks": before.symlinks,
                        "bytes": before.bytes, "newest": int(before.newest), "digest": before.digest,
                        "top": before.top[:200]},
            "git": _git_info(path),
            # What was known and accepted when it was archived (other users' files, say).
            "notes": [x.public() for x in notes]
                     + [n for n in job.notes if n.get("code") not in {x.code for x in notes}],
            "sessions": sorted(n for n, e in meta.items() if e.get("cwd") == path),
            "tools": {"tar": tools.get("tar"), "zstd": tools.get("zstd"), "level": _level()},
        }
        # The copy is proven. Last look before the point of no return:
        # nothing has started to use the folder meanwhile (this took
        # minutes), and nobody asked to stop.
        hit = (last_look or (lambda: _busy(path, _snapshot(fresh=True))))()
        with job.lock:
            if job.cancel:
                raise ArchiveError(job.why_cancelled)
            if hit is None and (proc := _procs_in(path)):
                hit = Problem("process", "A process is running in it.", "Stop it first.", proc)
            if hit is not None:
                raise ArchiveError(Problem(hit.code, f"While it was being archived: {hit.text}",
                                           f"Nothing was removed. {hit.fix}".strip(), hit.detail, hit.command))
            job.phase = "removing"
        os.replace(tmp_p, dest / "project.tar.zst")
        if convo:
            os.replace(tmp_c, dest / "conversations.tar.zst")
        else:
            with contextlib.suppress(OSError):
                os.unlink(dest / "conversations.tar.zst")
        _write_json(dest / "manifest.json", manifest)
        _settle(path)
        free_before = _free(path)
        # From this line on the folder counts as archived.
        _write_json(Path(path) / MANIFEST, manifest)
    except BaseException:
        for t in (tmp_p, tmp_c):
            with contextlib.suppress(OSError):
                os.unlink(t)
        if job.phase == "removing" and not is_archived(path):
            # Put in its place, but the folder never became a stub: all of
            # it is still here, and nothing points at that copy.
            for name in ("project.tar.zst", "conversations.tar.zst", "manifest.json"):
                with contextlib.suppress(OSError):
                    os.unlink(dest / name)
        with contextlib.suppress(OSError):
            os.rmdir(dest)                       # a place made for nothing
        raise
    job.removed = True
    _register([path])
    left = _remove_local(path, convo)
    _settle(path)
    freed = _free(path) - free_before
    manifest["state"] = "archived"
    manifest.pop("owner", None)
    manifest["content"]["freed_bytes"] = freed if 0 < freed <= 2 * (before.bytes + convo_bytes) else None
    if left:
        manifest["content"]["left_behind"] = left
    _write_json(Path(path) / MANIFEST, manifest)
    try:
        with open(os.path.join(path, NOTE), "w") as f:
            f.write(_note_text(manifest))
        _write_json(dest / "manifest.json", manifest)
    except OSError as exc:                       # neither is needed to bring it back
        log.warning("archive of %s: could not finish its notes: %s", path, exc)
    job.result = {"files": before.files, "bytes": before.bytes, "convo_bytes": convo_bytes,
                  "archive_bytes": size_p + size_c,
                  "freed": manifest["content"]["freed_bytes"], "conversations": len(convo),
                  "left_behind": left}
    log.info("archived %s: %d files, %.2f GB plain -> %.2f GB in %s (freed %s)", path, before.files,
             before.bytes / 2**30, (size_p + size_c) / 2**30, dest,
             f"{freed / 2**30:.2f} GB" if manifest["content"]["freed_bytes"] else "unknown")


def _move_up(src: str, dst: str) -> None:
    """Move every entry of ``src`` into ``dst``. Something already there
    with the same name (made while the project was archived) is kept, in
    a ``.ccpipe-conflicts-…`` folder."""
    aside: str | None = None
    for e in list(os.scandir(src)):
        target = os.path.join(dst, e.name)
        if os.path.lexists(target):
            if aside is None:
                aside = os.path.join(dst, f"{CONFLICTS}{time.strftime('%Y%m%d-%H%M%S')}")
                os.makedirs(aside, exist_ok=True)
            os.rename(target, os.path.join(aside, e.name))
        os.rename(e.path, target)
    os.rmdir(src)


def _merge_conversations(tmp: str, base: str) -> None:
    """Put the restored transcript folders back. What was made meanwhile
    is kept; where both have a file by one name and they differ, the
    archived one is put next to it as ``<name>.from-archive``."""
    for e in list(os.scandir(tmp)):
        target = os.path.join(base, e.name)
        if not os.path.lexists(target):
            os.rename(e.path, target)
        elif e.is_dir(follow_symlinks=False) and os.path.isdir(target):
            _merge_conversations(e.path, target)
        elif (e.is_file(follow_symlinks=False) and os.path.isfile(target)
              and filecmp.cmp(e.path, target, shallow=False)):
            os.unlink(e.path)
        else:
            spare = f"{target}.from-archive"
            n = 2
            while os.path.lexists(spare):
                spare, n = f"{target}.from-archive-{n}", n + 1
            os.rename(e.path, spare)
    os.rmdir(tmp)


def _do_restore(job: Job) -> None:
    path = job.path
    m = read_manifest(path)
    if m is None:
        if job.queued_behind is not None and job.queued_behind.error:
            return                                # the archiving it waited for came to nothing: all still here
        raise ArchiveError(Problem("state", "It isn't archived (any more): there is nothing to restore."))
    dest = place_of(m)
    if m["state"] == "finishing":                 # unpacked already; only the move was cut short
        _finish_restore(path, m, dest)
        return
    for e in list(os.scandir(path)):              # what an earlier attempt left
        if e.name.startswith(RESTORE_TMP):
            shutil.rmtree(e.path, ignore_errors=True)
    a = m["archive"]
    proj = dest / "project.tar.zst"
    conv = dest / "conversations.tar.zst" if a.get("conversations") else None
    job.phase = "checking"
    try:
        os.listdir(archive_dir() or dest)
        size = proj.stat().st_size
    except OSError as exc:
        raise ArchiveError(Problem(
            "destination", f"Its archive can't be reached at {dest}: {exc.strerror or exc}.",
            " ".join(x for x in ("Check that the archive share is mounted and its server is up, then open "
                                 "the session again. The project's files are safe there meanwhile.",
                                 _setup_hint()) if x)))
    if size != a["project"]["bytes"]:
        raise ArchiveError(Problem(
            "damaged", f"The archive {proj} is {_size(size)}, but {_size(a['project']['bytes'])} was recorded "
            "when it was made: it has been replaced or cut short.",
            "Nothing was unpacked. Look at that folder by hand before trying again."))
    freed = (m.get("content") or {}).get("freed_bytes")
    plain = m["content"]["bytes"] + ((a.get("conversations") or {}).get("plain_bytes") or 0)
    need = int(freed * 1.1) + (256 << 20) if freed else plain + (256 << 20)
    if _free(path) < need:
        raise ArchiveError(Problem(
            "space", f"There isn't enough free disk space on this machine to restore it: about {_size(need)} "
            f"is needed and {_size(_free(path))} is free.",
            "Free some space (archiving another project is one way), then open the session again."))
    job.total = 2 * size + (2 * a["conversations"]["bytes"] if conv else 0)
    if _sha256(job, proj) != a["project"]["sha256"]:
        raise ArchiveError(Problem(
            "damaged", f"The archive {proj} doesn't match the hash recorded when it was made, so it is "
            "damaged or was changed.", "Nothing was unpacked. The share may have a snapshot of it."))
    job.done = size
    if conv and _sha256(job, conv) != a["conversations"]["sha256"]:
        raise ArchiveError(Problem(
            "damaged", f"The conversations archive {conv} doesn't match the hash recorded when it was made.",
            "Nothing was unpacked."))
    job.done = job.total // 2
    tmp = os.path.join(path, RESTORE_TMP + secrets.token_hex(4))
    m["state"], m["owner"] = "restoring", _me()
    _write_json(Path(path) / MANIFEST, m)
    job.phase = "restoring"
    try:
        os.mkdir(tmp, 0o700)
        _run(job, [
            ["zstd", "-d", "--long=27", "-q", "-c", str(proj)],
            ["tar", "--extract", "--file=-", f"--directory={tmp}", "--strip-components=1",
             "--preserve-permissions", "--numeric-owner", "--delay-directory-restore",
             "--warning=no-timestamp", *_tar_meta()],
        ], what="unpacking the project")
        if conv:
            base = str(claude_project_dir(path).parent)
            os.makedirs(base, exist_ok=True)
            ctmp = os.path.join(base, RESTORE_TMP + secrets.token_hex(4))
            os.mkdir(ctmp, 0o700)
            try:
                _run(job, [
                    ["zstd", "-d", "--long=27", "-q", "-c", str(conv)],
                    ["tar", "--extract", "--file=-", f"--directory={ctmp}", "--preserve-permissions",
                     "--numeric-owner", "--delay-directory-restore", "--warning=no-timestamp", *_tar_meta()],
                ], what="unpacking the conversations")
                _merge_conversations(ctmp, base)
            except BaseException:
                shutil.rmtree(ctmp, ignore_errors=True)
                raise
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        m["state"] = "archived"
        m.pop("owner", None)
        with contextlib.suppress(OSError):
            _write_json(Path(path) / MANIFEST, m)
        raise
    with job.lock:
        cancelled = job.cancel
        if not cancelled:
            job.phase = "finishing"
    if cancelled:
        shutil.rmtree(tmp, ignore_errors=True)
        m["state"] = "archived"
        m.pop("owner", None)
        _write_json(Path(path) / MANIFEST, m)
        raise ArchiveError(job.why_cancelled)
    m["state"] = "finishing"
    m["restore_tmp"] = os.path.basename(tmp)
    _write_json(Path(path) / MANIFEST, m)
    _finish_restore(path, m, dest)
    job.done = job.total


def _mark_restored(dest: Path, m: dict[str, Any]) -> None:
    """From here on the archive is a spare copy, which cleanup() removes
    after a while. Not while another folder's stub still points at it (this
    one may have been a copy of an archived folder), and only if it really
    is the archive this manifest was made with."""
    target = dest / "manifest.json"
    try:
        there = json.loads(target.read_text())
        if there["archive"]["project"]["sha256"] != m["archive"]["project"]["sha256"]:
            return
        if dest.name in _referenced():
            log.info("%s is kept: another archived folder still points at it", dest)
            return
        there.update(state="restored", restored_at=int(time.time()))
        there.pop("owner", None)
        _write_json(target, there)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        log.warning("could not mark %s as restored: %s", dest, exc)


def _finish_restore(path: str, m: dict[str, Any], dest: Path | None) -> None:
    tmp = os.path.join(path, os.path.basename(str(m.get("restore_tmp") or "")))
    if os.path.basename(tmp).startswith(RESTORE_TMP) and os.path.isdir(tmp):
        _move_up(tmp, path)
    for name in STUB:
        with contextlib.suppress(OSError):
            os.unlink(os.path.join(path, name))
    got = scan(path)
    want = m["content"]
    if (got.files, got.bytes) != (want["files"], want["bytes"]):
        log.warning("restored %s has %d files / %d bytes, the manifest recorded %d / %d", path,
                    got.files, got.bytes, want["files"], want["bytes"])
    _register([], [path])
    if dest is not None:
        _mark_restored(dest, m)
    job_now = _jobs.get(path)
    if job_now is not None and job_now.active:
        job_now.result = {"files": got.files, "bytes": got.bytes}
    log.info("restored %s: %d files, %.2f GB", path, got.files, got.bytes / 2**30)


def _went_wrong(job: Job, exc: Exception) -> str:
    """What an unforeseen error means for the files, which depends on how
    far the job had got."""
    if job.kind == "archive" and job.removed:
        state = ("Its archive was complete and checked before anything was removed, so nothing is lost: open its "
                 "session, or use restore, to bring it back")
    elif job.kind == "archive":
        state = "Nothing was removed"
    elif job.phase == "finishing":
        state = "Its files are unpacked in the folder but not all in place yet: try again to finish it"
    else:
        state = "Its archive is untouched"
    return f"Something unexpected went wrong: {exc}. {state}. The details are in ccpipe's log."


async def _run_job(job: Job) -> None:
    global _one_at_a_time
    if _one_at_a_time is None:
        _one_at_a_time = asyncio.Lock()
    loop = asyncio.get_running_loop()

    def last_look() -> Problem | None:
        asked = asyncio.run_coroutine_threadsafe(in_use(job.path), loop)
        try:
            return asked.result(timeout=90)
        except TimeoutError:
            asked.cancel()
            return Problem("unknown", "It couldn't be checked whether something is using it.", "Try again later.")

    try:
        async with _one_at_a_time:
            if job.cancel:
                raise ArchiveError(job.why_cancelled)
            if job.kind == "archive":
                busy = await in_use(job.path)
                if busy:
                    raise ArchiveError(busy)
                await asyncio.to_thread(_do_archive, job, last_look)
            else:
                await asyncio.to_thread(_do_restore, job)
    except asyncio.CancelledError:
        # The app is going down and couldn't wait (see shutdown()). The
        # thread may still be at it; recover() sorts it out next time.
        _stop_job(job, INTERRUPTED)
        job.error = INTERRUPTED
        raise
    except ArchiveError as exc:
        job.error = exc.full()
        job.problems = [x.public() for x in exc.problems]
        log.warning("%s of %s failed: %s", job.kind, job.path, exc)
    except Exception as exc:
        job.error = _went_wrong(job, exc)
        job.problems = [{"code": "bug", "text": job.error, "fix": ""}]
        log.exception("%s of %s failed", job.kind, job.path)
    finally:
        job.finished = time.time()
        job.phase = "failed" if job.error else "done"
        _checks.pop(job.path, None)                    # whatever was known about it is out of date
        # (A restore that found nothing to do has no result to tell of.)
        if job.error != "cancelled" and (job.error or job.result):
            with contextlib.suppress(Exception):
                _record(job)


INTERRUPTED = "ccpipe was restarted while this was running. Nothing is lost; start it again."


def _stop_job(job: Job, why: str = "cancelled") -> bool:
    """Ask a job to stop. False when it is past the point of no return."""
    if not job.active:
        return False
    with job.lock:
        if job.phase in ("removing", "finishing"):
            return False                           # let it finish
        job.cancel, job.why_cancelled = True, why
    for p in list(job.procs):
        with contextlib.suppress(OSError):
            p.kill()
    return True


async def shutdown(wait_s: float = 12.0) -> None:
    """The app is going down: stop what can be stopped (seconds, and
    nothing is changed) and give what can't a moment to finish. Without
    this the process hung on the packing thread until systemd killed it."""
    running = [(t, j) for t, j in _tasks.items() if not t.done()]
    for _t, job in running:
        _stop_job(job, INTERRUPTED)
    if running:
        await asyncio.wait([t for t, _j in running], timeout=wait_s)


def _start(path: str, kind: str, by: str) -> Job:
    cur = _jobs.get(path)
    if cur is not None and cur.active and cur.kind == kind:
        return cur
    # Another kind at work on it: this one waits its turn (one at a time).
    job = Job(path=path, kind=kind, by=by, queued_behind=cur if cur is not None and cur.active else None)
    _jobs[path] = job
    task = asyncio.create_task(_run_job(job))
    _tasks[task] = job
    task.add_done_callback(lambda t: _tasks.pop(t, None))
    for old in [p for p, j in _jobs.items() if not j.active and time.time() - (j.finished or 0) > 3600]:
        _jobs.pop(old, None)
    return job


async def start_archive(path: str, by: str = "manual", unused_days: int = 0,
                        accept_notes: bool = False, seen: list[str] | None = None) -> Job:
    """Queue the folder for archiving. ArchiveError if that is out of the
    question from the start; what needs a look at the files is found by
    the job (its ``error``)."""
    path = os.path.realpath(path)
    if not os.path.isdir(path):
        raise ArchiveError(Problem("state", f"There is no folder {path}."))
    if is_archived(path):
        raise ArchiveError(Problem("state", "It is already archived.",
                                   "Open its session, or use restore, to bring it back."))
    where = destination(path)
    if not where["ok"]:
        raise ArchiveError(Problem("destination", where["text"], where["fix"]))
    if forbidden(path):
        raise ArchiveError(forbidden(path))            # type: ignore[arg-type]
    # A proper look first (a second or so): every reason at once, here and
    # now, not a job that fails a moment later with the first of them.
    await survey([path], force=True)
    check = _checks.get(path) or {}
    if check.get("problems"):
        raise ArchiveError([_problem(x) for x in check["problems"]])
    notes = check.get("notes") or []
    # ``seen``: the ones the user agreed to. One that has turned up since
    # was not among them, whatever else was accepted.
    if notes and (not accept_notes or (seen is not None and any(n["text"] not in seen for n in notes))):
        raise NeedsOk([_problem(x) for x in notes])
    job = _start(path, "archive", by)
    job.unused_days = unused_days
    job.accept_notes = accept_notes
    job.notes = list(check.get("notes") or [])
    return job


def holder(path: str | None) -> str | None:
    """The folder, this one or one it is in, that is archived or has a job
    at work on it: what has to come back before *path* can be used (which
    may not exist until then)."""
    if not path:
        return None
    home = os.path.realpath(str(Path.home()))
    p = os.path.normpath(path)
    while p not in ("/", home):
        job = _jobs.get(p)
        if (job is not None and job.active) or is_archived(p):
            return p
        p = os.path.dirname(p)
    return None


def open_for_use(path: str) -> bool:
    """A session is about to start in this folder. True: go ahead (an
    archive job that was still only copying has been stopped). False: it is
    on its way back from the archive; ask again when that is done.
    ArchiveError: it can't be brought back."""
    root = holder(path)
    if root is None:
        return True
    job = _jobs.get(root)
    if job is not None and job.active:
        if job.kind == "restore":
            return False
        if _stop_job(job):
            return True
    start_restore(root)
    return False


def start_restore(path: str) -> Job:
    """Start (or join) the restore of an archived folder."""
    path = os.path.realpath(path)
    job = _jobs.get(path)
    # (While its files are being removed it is as good as archived: the
    # restore waits for that to finish.)
    leaving = job is not None and job.active and job.kind == "archive" and job.phase == "removing"
    if not is_archived(path) and not leaving:
        raise ArchiveError(Problem("state", "It isn't archived, so there is nothing to restore."))
    where = destination(path)
    if not where["ok"]:
        raise ArchiveError(Problem(
            "destination", f"This project is archived, but its archive can't be reached: {where['text']}",
            where["fix"]))
    return _start(path, "restore", "manual")


def cancel(path: str) -> bool:
    job = _jobs.get(os.path.realpath(path))
    return job is not None and _stop_job(job)


def info(path: str | None) -> dict[str, Any] | None:
    """For the session list: the folder's archive state and any job on it."""
    if not path:
        return None
    job = _jobs.get(path)
    m = read_manifest(path)
    if m is None and (job is None or (not job.active and not job.error)):
        return None
    out: dict[str, Any] = {"state": m["state"] if m else None, "path": path}
    if m:
        c = m.get("content") or {}
        out.update(at=m.get("archived_at"), by=m.get("by"), bytes=c.get("bytes"), files=c.get("files"),
                   freed=c.get("freed_bytes"))
    if job is not None and (job.active or job.error):
        out["job"] = job.public()
    return out


def session_info(cwd: str | None) -> dict[str, Any] | None:
    """``info`` for the folder a session lives in, or the archived one that
    folder is in (its ``path`` says which)."""
    return info(holder(cwd) or cwd)


# ─── after a crash, and old copies ────────────────────────────────────────

def recover(paths: list[str]) -> None:
    """Put right what a crash in the middle of a job left in these folders."""
    for path in paths:
        m = read_manifest(path)
        if m is None:
            continue
        if m["state"] != "archived" and _owner_alive(m):
            continue                               # another ccpipe is at work on it right now
        m.pop("owner", None)
        try:
            if m["state"] == "removing":
                # The copy was proven before anything was removed: it IS
                # archived; whatever is still here is restored over.
                m["state"] = "archived"
                _write_json(Path(path) / MANIFEST, m)
            elif m["state"] == "restoring":
                for e in os.scandir(path):
                    if e.name.startswith(RESTORE_TMP):
                        shutil.rmtree(e.path, ignore_errors=True)
                m["state"] = "archived"
                _write_json(Path(path) / MANIFEST, m)
            elif m["state"] == "finishing":
                _finish_restore(path, m, None)
        except (OSError, KeyError) as exc:
            log.warning("archive recovery of %s failed: %s", path, exc)


def cleanup() -> None:
    """On the archive disk: remove copies of projects restored more than
    ``keep_days`` ago, and temp files a failed job left. Blocking; call it
    from a job's thread, when the disk is awake anyway."""
    base = archive_dir()
    if base is None:
        return
    host = base / _host_name()
    now = time.time()
    needed = _referenced()
    try:
        slots = [d for d in os.scandir(host) if d.is_dir(follow_symlinks=False)]
    except OSError:
        return
    for d in slots:
        try:
            for f in os.scandir(d.path):
                if ".tmp-" in f.name and now - f.stat().st_mtime > 2 * 86400:
                    os.unlink(f.path)
            m = json.loads(Path(d.path, "manifest.json").read_text())
            if d.name in needed:
                continue                           # an archived folder still points at it
            if m.get("state") == "restored" and now - int(m.get("restored_at", now)) > keep_days() * 86400:
                shutil.rmtree(d.path)
                log.info("removed the spare copy of %s (restored %d days ago)", m.get("path"),
                         (now - int(m["restored_at"])) // 86400)
        except (OSError, ValueError, TypeError):
            continue


def known_paths() -> list[str]:
    """Every folder a session lives in."""
    out = {e["cwd"] for e in session_meta.load().values() if e.get("cwd")}
    out.update(e["cwd"] for e in sticky.load().values() if e.get("cwd"))
    return sorted(out)


def all_folders() -> list[str]:
    """Every folder that is or could be archived: where sessions live, the
    folders next to those, and the ones on record as archived."""
    known = known_paths()
    out = set(known) | set(_registry())
    for root in _project_roots(known):
        with contextlib.suppress(OSError):
            out.update(e.path for e in os.scandir(root)
                       if e.is_dir(follow_symlinks=False) and not e.name.startswith("."))
    return sorted(p for p in out if os.path.isdir(p))


# ─── which folders, and the nightly pass ──────────────────────────────────

MIN_SESSIONS_FOR_ROOT = 3
NIGHTLY_WINDOW_S = 3 * 3600


def _project_roots(cwds: list[str]) -> list[str]:
    """Folders that hold projects: the parent of at least a few sessions'
    folders (so ``~/Projects``, but not the home directory because one
    session happens to live directly in it)."""
    home = os.path.realpath(str(Path.home()))
    count: dict[str, int] = {}
    for c in cwds:
        parent = os.path.dirname(c.rstrip("/"))
        if parent not in ("", "/", home):
            count[parent] = count.get(parent, 0) + 1
    return sorted(p for p, n in count.items() if n >= MIN_SESSIONS_FOR_ROOT)


CHECK_TTL_S = 600
_survey_task: asyncio.Task[None] | None = None


def _check(path: str, live: set[str], cwds: dict[str, str | None], snap: _Snapshot) -> dict[str, Any]:
    """A proper look at one folder: how big it is, when a file in it was
    last read or changed, and every reason it couldn't be archived now."""
    out: dict[str, Any] = {"at": time.time(), "files": None, "bytes": None, "newest": None,
                           "biggest": [], "problems": [], "notes": []}
    if is_archived(path):
        return out
    never = forbidden(path)
    if never:
        early = [never]
    else:
        session = _session_in(path, live, cwds)
        # The processes of a running session are that session: one reason, not two.
        early = ([session] if session else []) + [x for x in _busy_all(path, snap)
                                                  if not (session and x.code == "process")]
    found: list[Problem] = list(early)
    seen = {x.code for x in early}
    try:
        sc = scan(path)
    except ArchiveError as exc:
        found += exc.problems
    else:
        out.update(files=sc.files, bytes=sc.bytes, newest=int(sc.newest) or None,
                   biggest=sorted(sc.by_top.items(), key=lambda kv: -kv[1])[:6])
        found += [x for x in sc.problem_list(path) if x.code not in seen]
        if sc.files == 0 and not found:
            found.append(Problem("empty", "There are no files in it, so there is nothing to archive."))
    out["problems"] = [x.public() for x in found if x.level == "block"]
    out["notes"] = [x.public() for x in found if x.level == "note"]
    return out


async def survey(paths: list[str], *, force: bool = False) -> None:
    """Look at each of these folders, unless it was looked at in the last
    CHECK_TTL_S. A walk of each tree (stat only), one after the other."""
    now = time.time()
    todo = [p for p in paths if force or now - _checks.get(p, {}).get("at", 0) > CHECK_TTL_S]
    if not todo:
        return
    sessions, complete = await tmux.list_sessions_checked()
    live = {s.name for s in sessions} if complete else set()
    meta = await asyncio.to_thread(session_meta.load)
    cwds = {n: e.get("cwd") for n, e in meta.items()}
    snap = await asyncio.to_thread(_snapshot, force)
    for path in todo:
        try:
            _checks[path] = await asyncio.to_thread(_check, path, live, cwds, snap)
        except Exception:
            log.debug("check of %s failed", path, exc_info=True)
    for gone in [p for p in _checks if not os.path.isdir(p)]:
        _checks.pop(gone, None)


def _survey_soon(paths: list[str]) -> None:
    global _survey_task
    if _survey_task is None or _survey_task.done():
        _survey_task = asyncio.create_task(survey(paths))


async def overview(folders: bool = True, *, look: bool = True) -> list[dict[str, Any]]:
    """Every folder a session lives in and (``folders``) the other folders
    next to them, each with what the last look at it found (``survey``):
    size, files, when it was last touched, why it can't be archived.
    ``look``: start looking, in the background, at those not looked at
    lately; until that is done a folder has ``checked: False`` and only
    the reasons that need no walk. The archive directory is not touched."""
    from . import config as app_config, sysstats
    cfg = app_config.load().sessions
    sessions, complete = await tmux.list_sessions_checked()
    live = {s.name for s in sessions} if complete else set()
    meta = await asyncio.to_thread(session_meta.load)
    stick = await asyncio.to_thread(sticky.load)
    by_cwd: dict[str, dict[str, Any]] = {}
    for name in set(meta) | set(stick):
        cwd = meta.get(name, {}).get("cwd") or stick.get(name, {}).get("cwd")
        if not cwd:
            continue
        item = by_cwd.setdefault(cwd, {"sessions": [], "sticky": False, "running": False, "last_used": 0})
        item["sessions"].append(name)
        item["sticky"] = item["sticky"] or name in stick
        item["running"] = item["running"] or name in live
        item["last_used"] = max(item["last_used"], session_meta.last_used(meta.get(name, {})))
    cwds = {n: e.get("cwd") for n, e in meta.items()}
    awake = [e["cwd"] for e in meta.values() if e.get("awake") and e.get("cwd")]

    def build() -> list[dict[str, Any]]:
        paths = dict(by_cwd)
        if folders:
            for root in _project_roots(list(by_cwd)):
                try:
                    kids = [e.path for e in os.scandir(root)
                            if e.is_dir(follow_symlinks=False) and not e.name.startswith(".")]
                except OSError:
                    continue
                for k in kids:
                    paths.setdefault(k, {"sessions": [], "sticky": False, "running": False, "last_used": 0})
        # An archived one is always listed: it has to be possible to get it back.
        for k in _registry():
            if is_archived(k):
                paths.setdefault(k, {"sessions": [], "sticky": False, "running": False, "last_used": 0})
        now = time.time()
        out = []
        for path, item in sorted(paths.items()):
            if not os.path.isdir(path):
                continue
            state = info(path)
            archived = bool(state and state.get("state"))
            check = _checks.get(path)
            notes: list[dict[str, str]] = []
            if archived:
                problems: list[dict[str, str]] = []
            elif check is not None:
                problems, notes = check["problems"], check.get("notes") or []
            else:
                quick = forbidden(path) or _session_in(path, live, cwds) or git_links(path)
                problems = [quick.public()] if quick else []
            days = cfg.archive_sticky_days if item["sticky"] else cfg.archive_other_days
            if not item["sessions"] and not cfg.archive_folders:
                days = 0
            if any(_under(c, path) for c in awake):
                days = 0                              # kept awake: only by hand
            newest = check["newest"] if check else None
            # What "unused" is measured from: the later of the last session
            # use and the last time a file in it was read or changed.
            touched = max(item["last_used"] or 0, newest or 0) or None
            out.append({
                "path": path, "name": os.path.basename(path), "sessions": sorted(item["sessions"]),
                "sticky": item["sticky"], "running": item["running"], "last_used": item["last_used"] or None,
                "size": check["bytes"] if check and check["bytes"] is not None else sysstats.project_size(path),
                "files": check["files"] if check else None, "newest": newest, "touched": touched,
                "checked": archived or check is not None,
                "archive": state, "problems": problems, "blocked": problems[0]["text"] if problems else None,
                # What archiving it would cost: it can be done, by hand, once you've seen these.
                "notes": notes,
                "auto_days": days,
                # Would tonight's pass take it? Not one with notes: nobody is there to say yes.
                "due": bool(days and not archived and not problems and not notes and touched is not None
                            and now - touched >= days * 86400),
            })
        return out

    items = await asyncio.to_thread(build)
    if look:
        _survey_soon([i["path"] for i in items])
    return items


async def preflight(path: str) -> dict[str, Any]:
    """Before archiving a folder: what would move, where to, everything
    that stands in the way and everything it would cost. For the dialog
    the user decides in."""
    path = os.path.realpath(path)
    where = destination(path)
    out: dict[str, Any] = {"path": path, "name": os.path.basename(path), "destination": where,
                           "bytes": None, "files": None, "conversations": {"count": 0, "bytes": 0},
                           "blockers": [], "notes": []}
    if is_archived(path):
        out["blockers"] = [Problem("state", "It is already archived.",
                                   "Open its session to bring it back.").public()]
    else:
        await survey([path], force=True)
        check = _checks.get(path) or {}
        out.update(bytes=check.get("bytes"), files=check.get("files"),
                   blockers=list(check.get("problems") or []), notes=list(check.get("notes") or []))

        def convo() -> dict[str, Any]:
            names = conversation_dirs(path)
            base = str(claude_project_dir(path).parent)
            size = 0
            for c in names:
                with contextlib.suppress(ArchiveError):
                    size += scan(os.path.join(base, c)).bytes
            return {"count": len(names), "bytes": size,
                    "shared_with": [_short(x) for x in conversations_shared_with(path)]}

        out["conversations"] = await asyncio.to_thread(convo)
    if not where["ok"]:
        out["blockers"].insert(0, Problem("destination", where["text"], where["fix"]).public())
    out["can"] = not out["blockers"]
    return out


async def details(path: str) -> dict[str, Any]:
    """Everything about one folder, for the details view: looked at afresh
    if it is here, from its manifest if it is archived."""
    path = os.path.realpath(path)
    meta = await asyncio.to_thread(session_meta.load)
    stick = await asyncio.to_thread(sticky.load)
    sessions, _complete = await tmux.list_sessions_checked()
    live = {s.name for s in sessions}
    names = sorted({n for n, e in meta.items() if e.get("cwd") == path}
                   | {n for n, e in stick.items() if e.get("cwd") == path})
    job = _jobs.get(path)
    out: dict[str, Any] = {
        "path": path, "name": os.path.basename(path),
        "sessions": [{"name": n, "sticky": n in stick, "running": n in live,
                      "last_used": session_meta.last_used(meta.get(n, {})) or None} for n in names],
        "destination": destination(path),
        "job": job.public() if job is not None else None,
        "history": await asyncio.to_thread(recent, 6, path),
    }
    m = read_manifest(path)
    if m is not None:
        a, c = m["archive"], m.get("content") or {}
        conv = a.get("conversations")
        freed = c.get("freed_bytes")
        plain = c.get("bytes", 0) + ((conv or {}).get("plain_bytes") or 0)
        out["archived"] = {
            "state": m["state"], "at": m.get("archived_at"), "by": m.get("by"), "host": m.get("host"),
            "files": c.get("files"), "folders": c.get("dirs"), "links": c.get("symlinks"),
            "bytes": c.get("bytes"), "freed": freed, "left_behind": c.get("left_behind"),
            "where": str(place_of(m)),
            "project_file": a["project"]["file"], "project_bytes": a["project"]["bytes"],
            "sha256": a["project"]["sha256"],
            "conversations": ({"bytes": conv["bytes"], "plain_bytes": conv.get("plain_bytes"),
                               "count": len(conv.get("dirs") or [])} if conv else None),
            "archive_bytes": a["project"]["bytes"] + (conv["bytes"] if conv else 0),
            "top": (c.get("top") or [])[:40], "git": m.get("git"), "tools": m.get("tools"),
            "restore_needs": int(freed * 1.1) + (256 << 20) if freed else plain + (256 << 20),
            "free_here": await asyncio.to_thread(_free, path),
        }
        return out
    await survey([path], force=True)
    check = _checks.get(path) or {}

    def extra() -> dict[str, Any]:
        convo = conversation_dirs(path)
        base = str(claude_project_dir(path).parent)
        size = 0
        for c in convo:
            with contextlib.suppress(ArchiveError):
                size += scan(os.path.join(base, c)).bytes
        return {"git": _git_info(path), "conversations": {"count": len(convo), "bytes": size}}

    out["project"] = {**check, **await asyncio.to_thread(extra)}
    return out


async def nightly() -> int:
    """Archive what is due, oldest first, one at a time. Returns how many
    were archived."""
    if not destination()["ok"]:
        log.warning("nightly archive pass skipped: %s", destination()["text"])
        return 0
    listed = await overview(look=False)
    await survey([i["path"] for i in listed], force=True)        # tonight's facts, not this morning's
    items = [i for i in await overview(look=False) if i["due"]]
    items.sort(key=lambda i: i["touched"] or 0)
    deadline = time.monotonic() + NIGHTLY_WINDOW_S
    done = 0
    for item in items:
        if time.monotonic() > deadline:
            break
        try:
            job = await start_archive(item["path"], by="auto", unused_days=item["auto_days"])
        except ArchiveError as exc:
            log.info("auto-archive skipped %s: %s", item["path"], exc)
            continue
        while job.active:
            await asyncio.sleep(2)
        if job.error:
            log.info("auto-archive of %s did not happen: %s", item["path"], job.error)
        else:
            done += 1
    # Old spare copies: when the archive disk is awake anyway, or weekly.
    if done or time.localtime().tm_wday == 6:
        await asyncio.to_thread(cleanup)
    return done


async def run() -> None:
    """Background loop (started by the app lifespan): tidy after a crash,
    then the nightly pass in the hour set in Settings → Sessions."""
    from . import config as app_config
    def tidy() -> None:
        folders = all_folders()
        recover(folders)
        _register([p for p in folders if is_archived(p)])

    with contextlib.suppress(Exception):
        await asyncio.to_thread(tidy)
    last_day = -1
    while True:
        try:
            cfg = app_config.load().sessions
            now = time.localtime()
            wanted = cfg.archive_sticky_days or cfg.archive_other_days
            if wanted and now.tm_hour == cfg.archive_hour and now.tm_yday != last_day:
                last_day = now.tm_yday
                n = await nightly()
                log.info("nightly archive pass: %d archived", n)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("archive pass failed")
        await asyncio.sleep(120)
