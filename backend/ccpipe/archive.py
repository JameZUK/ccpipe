"""Archiving a cold project off the local disk, and bringing it back.

A project folder nobody has used for a while is packed (``tar`` + ``zstd``)
into the archive directory (``CCPIPE_ARCHIVE_DIR``: another disk, or a
mounted share), checked there, and removed locally. What stays in the
folder is a manifest, ``.ccpipe-archive.json``, and a note for whoever
wanders in. Opening its session restores it first.

    <archive dir>/<host>/<name>.<id>/project.tar.zst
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
as before (so nothing changed meanwhile). Only then the local files go.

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
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import socket
import stat
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import session_meta, sticky, tmux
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


class ArchiveError(Exception):
    """Why it can't be done, in words for the user."""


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


# ─── the local manifest ───────────────────────────────────────────────────

def read_manifest(path: str | Path) -> dict[str, Any] | None:
    """The folder's archive manifest, or None when it isn't archived."""
    try:
        data = json.loads((Path(path) / MANIFEST).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("format") != FORMAT or "state" not in data:
        return None
    return data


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


def remote_dir(path: str) -> Path:
    base = archive_dir()
    if base is None:
        raise ArchiveError("no archive directory is set up")
    host = re.sub(r"[^A-Za-z0-9._-]+", "_", socket.gethostname()) or "host"
    return base / host / slot(path)


# ─── scanning a tree ──────────────────────────────────────────────────────

@dataclass
class Scan:
    files: int = 0
    dirs: int = 0
    symlinks: int = 0
    bytes: int = 0
    newest: float = 0.0           # newest read or change of any regular file
    digest: str = ""              # of every entry's path, type, size, mtime, mode
    problems: dict[str, list[str]] = field(default_factory=dict)
    top: list[str] = field(default_factory=list)

    def problem(self, kind: str, where: str) -> None:
        self.problems.setdefault(kind, []).append(where)

    def refusal(self) -> str | None:
        """Why this tree can't be archived faithfully, or None."""
        if not self.problems:
            return None
        parts = []
        for kind, where in self.problems.items():
            eg = ", ".join(where[:MAX_PROBLEM_EXAMPLES])
            more = f" and {len(where) - MAX_PROBLEM_EXAMPLES} more" if len(where) > MAX_PROBLEM_EXAMPLES else ""
            parts.append(f"{kind} ({eg}{more})")
        return "; ".join(parts)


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


def scan(root: str, *, skip: tuple[str, ...] = ()) -> Scan:
    """Walk the tree once: totals, a digest of its exact state, and
    everything that would not survive an archive made by this user:

    * files owned by someone else (their owner can't be put back);
    * files this user can't read;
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
            out.problem("unreadable folders", os.path.relpath(d, root))
            continue
        for e in entries:
            rel = os.path.relpath(e.path, root)
            if d == root:
                if e.name in skip:
                    continue
                out.top.append(e.name)
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                out.problem("unreadable entries", rel)
                continue
            mode = st.st_mode
            if stat.S_ISSOCK(mode):
                continue                       # a runtime leftover; tar skips it too
            if st.st_uid != me:
                out.problem("files owned by another user", rel)
            h.update(f"{rel}\0{mode}\0{st.st_size if stat.S_ISREG(mode) else 0}\0{st.st_mtime_ns}\n".encode(
                "utf-8", "surrogateescape"))
            if stat.S_ISDIR(mode):
                out.dirs += 1
                if st.st_dev != root_dev:
                    out.problem("another filesystem is mounted inside", rel)
                    continue
                if e.name == ".git":
                    try:
                        if any(os.scandir(os.path.join(e.path, "worktrees"))):
                            out.problem("other git checkouts depend on it (git worktrees)", rel)
                    except OSError:
                        pass
                stack.append(e.path)
            elif stat.S_ISLNK(mode):
                out.symlinks += 1
                with contextlib.suppress(OSError):
                    h.update(os.readlink(e.path).encode("utf-8", "surrogateescape"))
            elif stat.S_ISREG(mode):
                out.files += 1
                out.bytes += st.st_size
                out.newest = max(out.newest, st.st_mtime, st.st_atime)
                if not mode & stat.S_IRUSR:
                    out.problem("files this user can't read", rel)
                if e.name == ".git" and _gitdir_outside(e.path, root):
                    out.problem("it is a git worktree of another checkout", rel)
            else:
                out.problem("device files or pipes", rel)
    out.digest = h.hexdigest()
    out.top.sort()
    return out


# ─── is anything using it ─────────────────────────────────────────────────

def _under(child: str, parent: str) -> bool:
    return child == parent or child.startswith(parent.rstrip("/") + "/")


def _procs_in(path: str) -> str | None:
    """A process whose working directory is in the folder (its name)."""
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
            try:
                with open(f"/proc/{pid}/comm") as f:
                    return f"{f.read().strip()} (pid {pid})"
            except OSError:
                return f"pid {pid}"
    return None


def _mounts_in(path: str) -> str | None:
    try:
        with open("/proc/self/mountinfo") as f:
            for line in f:
                parts = line.split()
                if len(parts) > 4:
                    mp = parts[4].replace("\\040", " ")
                    if mp != path and _under(mp, path):
                        return mp
    except OSError:
        pass
    return None


def _containers_using(path: str) -> str | None:
    """A Docker container (running or not) that mounts something in the
    folder, or the folder itself. None too when Docker can't be asked."""
    exe = shutil.which("docker")
    if not exe:
        return None
    try:
        ids = subprocess.run([exe, "ps", "-aq"], capture_output=True, text=True, timeout=15).stdout.split()
        if not ids:
            return None
        raw = subprocess.run([exe, "inspect", "--format", "{{.Name}}\t{{range .Mounts}}{{.Source}}\t{{end}}",
                              *ids[:200]], capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for line in raw.splitlines():
        name, *sources = line.split("\t")
        for src in sources:
            if src and (_under(src, path) or _under(path, src)):
                return name.lstrip("/")
    return None


def git_links(path: str) -> str | None:
    """A git reason the folder can't stand alone (cheap: no tree walk)."""
    git = os.path.join(path, ".git")
    if os.path.isfile(git) and _gitdir_outside(git, path):
        return "it is a git worktree of another checkout"
    try:
        n = len(os.listdir(os.path.join(git, "worktrees")))
    except OSError:
        n = 0
    return f"{n} other git checkout{'s' if n != 1 else ''} depend on it (git worktrees)" if n else None


async def in_use(path: str) -> str | None:
    """Why the folder can't be archived right now (something uses it), or
    None. Everything here is quick; the file-by-file checks are ``scan``."""
    sessions, complete = await tmux.list_sessions_checked()
    if not complete:
        return "tmux didn't answer, so running sessions can't be ruled out"
    live = {s.name for s in sessions}
    meta = await asyncio.to_thread(session_meta.load)
    for name, entry in meta.items():
        cwd = entry.get("cwd")
        if name in live and cwd and (_under(cwd, path) or _under(path, cwd)):
            return f"session {name} is running in it"

    def blocking() -> str | None:
        hit = _procs_in(path)
        if hit:
            return f"a process is running in it: {hit}"
        hit = _mounts_in(path)
        if hit:
            return f"something is mounted inside it: {hit}"
        hit = _containers_using(path)
        if hit:
            return f"the container {hit} uses it"
        return git_links(path)

    return await asyncio.to_thread(blocking)


def forbidden(path: str) -> str | None:
    """Folders that are never archived, whatever is in them."""
    home = os.path.realpath(str(Path.home()))
    p = os.path.realpath(path)
    if p in ("/", home) or _under(home, p):
        return "the home directory and what contains it can't be archived"
    never = [str(state_dir()), os.path.join(home, ".claude"), os.path.join(home, ".config"),
             os.path.join(home, ".local"), os.path.join(home, ".ssh"),
             os.path.realpath(os.path.join(os.path.dirname(__file__), "..", ".."))]
    base = archive_dir()
    if base is not None:
        never.append(str(base))
    for n in never:
        n = os.path.realpath(n)
        if _under(p, n) or _under(n, p):
            return f"it contains (or is inside) {n}"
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
    cancel: bool = False
    # Auto jobs only: refuse unless no file was read or changed for this long.
    unused_days: int = 0
    procs: list[subprocess.Popen[bytes]] = field(default_factory=list)
    # Guards the step into "removing": a cancel either lands before it or not at all.
    lock: threading.Lock = field(default_factory=threading.Lock)

    def public(self) -> dict[str, Any]:
        pct = round(100 * self.done / self.total) if self.total else None
        return {"kind": self.kind, "phase": self.phase, "pct": None if pct is None else min(100, pct),
                "started": int(self.started), "finished": int(self.finished) if self.finished else None,
                "error": self.error}

    @property
    def active(self) -> bool:
        return self.finished is None


_jobs: dict[str, Job] = {}
_tasks: set[asyncio.Task[None]] = set()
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
                raise ArchiveError("cancelled")
            job.done = base + _read_chars(procs[meter].pid)
            time.sleep(0.5)
        for i, p in enumerate(procs):
            if p.returncode not in ok:
                errs[i].seek(0)
                tail = errs[i].read()[-600:].decode("utf-8", "replace").strip().splitlines()
                raise ArchiveError(f"{what or 'a step'} failed ({os.path.basename(argvs[i][0])} "
                                   f"exit {p.returncode}): {' | '.join(tail[-3:]) or 'no message'}")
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


def _pack(job: Job, parent: str, names: list[str], target: Path, what: str) -> None:
    """tar the named entries of ``parent`` through zstd into ``target``."""
    threads = max(1, min(4, (os.cpu_count() or 2) // 2))
    _run(job, [
        ["tar", "--create", "--file=-", f"--directory={parent}", "--format=posix",
         "--pax-option=delete=atime,delete=ctime", "--sparse", "--numeric-owner",
         # Don't touch access times: a failed attempt must not make the
         # project look "read today" to the next nightly pass.
         "--atime-preserve=system",
         "--warning=no-file-ignored", *_tar_meta(), "--", *names],
        ["zstd", f"-{_level()}", "--long=27", f"-T{threads}", "-q", "-f", "-o", str(target)],
    ], what=f"packing {what}")
    fd = os.open(target, os.O_RDONLY)
    try:
        os.fsync(fd)                              # on the archive disk, not in a cache
    finally:
        os.close(fd)


def _compare(job: Job, parent: str, source: Path, what: str) -> None:
    """Unpack the archive again and compare it with the tree it came from."""
    diff = _run(job, [
        ["zstd", "-d", "--long=27", "-q", "-c", str(source)],
        ["tar", "--compare", "--file=-", f"--directory={parent}", "--numeric-owner",
         "--atime-preserve=system"],
    ], ok=(0, 1), what=f"checking {what}")
    lines = [line for line in diff.splitlines() if line.strip()]
    if lines:
        raise ArchiveError(f"{what} changed while it was being archived ({len(lines)} differences, "
                           f"first: {lines[0][:160]})")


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
            return subprocess.run(["git", "-C", path, *args], capture_output=True, text=True,
                                  timeout=20).stdout.strip()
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
    """Claude's transcript folders for the project: the one for the folder
    itself and those of folders inside it (checked against the directory
    the transcripts themselves record: the folder names are ambiguous,
    "a/b-c" and "a-b/c" encode alike). Names inside ~/.claude/projects."""
    own = claude_project_dir(path)
    base = own.parent
    out = [own.name] if own.is_dir() else []
    try:
        candidates = [d for d in os.scandir(base) if d.is_dir() and d.name.startswith(own.name + "-")]
    except OSError:
        return out
    for d in candidates:
        cwd = _recorded_cwd(d.path)
        if cwd and _under(cwd, path) and cwd != path:
            out.append(d.name)
    return sorted(out)


def _recorded_cwd(transcripts: str) -> str | None:
    try:
        files = sorted(f.path for f in os.scandir(transcripts) if f.name.endswith(".jsonl"))
    except OSError:
        return None
    for path in files[:3]:
        try:
            with open(path, errors="replace") as f:
                for _ in range(60):
                    line = f.readline()
                    if not line:
                        break
                    try:
                        cwd = json.loads(line).get("cwd")
                    except (ValueError, AttributeError):
                        continue
                    if isinstance(cwd, str) and cwd.startswith("/"):
                        return cwd
        except OSError:
            continue
    return None


def _check_archive_disk(path: str, need: int) -> Path:
    """The folder's place on the archive disk, made ready. Refuses an
    archive directory on the project's own filesystem (an unmounted share
    would otherwise fill the local disk it was meant to relieve)."""
    dest = remote_dir(path)
    base = archive_dir()
    assert base is not None
    try:
        os.listdir(base)                         # wakes an automount
        if os.stat(base).st_dev == os.stat(path).st_dev and os.environ.get(SAME_FS_ENV) != "1":
            raise ArchiveError(f"the archive directory {base} is on the same disk as the project "
                               "(is the share mounted?)")
        dest.mkdir(parents=True, exist_ok=True)
        vfs = os.statvfs(dest)
    except OSError as exc:
        raise ArchiveError(f"the archive directory {base} can't be used: {exc.strerror or exc}")
    if vfs.f_bavail * vfs.f_frsize < need + (64 << 20):
        raise ArchiveError(f"not enough room in the archive directory for {need / 2**30:.1f} GB")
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


def _do_archive(job: Job) -> None:
    path = job.path
    tools = _probe_tools()
    job.phase = "scanning"
    before = scan(path)
    refusal = before.refusal()
    if refusal:
        raise ArchiveError(refusal)
    if before.files == 0:
        raise ArchiveError("there is nothing in it")
    if job.unused_days and time.time() - before.newest < job.unused_days * 86400:
        raise ArchiveError(f"a file in it was read or changed {int((time.time() - before.newest) // 86400)} "
                           f"days ago (the limit is {job.unused_days})")
    convo = conversation_dirs(path)
    convo_root = str(claude_project_dir(path).parent)
    convo_bytes = sum(scan(os.path.join(convo_root, c)).bytes for c in convo)
    job.total = 2 * (before.bytes + convo_bytes)        # read once to pack, once to compare
    dest = _check_archive_disk(path, before.bytes + convo_bytes)
    tag = secrets.token_hex(4)
    parent, base = os.path.dirname(path), os.path.basename(path)
    tmp_p, tmp_c = dest / f"project.tar.zst.tmp-{tag}", dest / f"conversations.tar.zst.tmp-{tag}"
    try:
        job.phase = "copying"
        _pack(job, parent, [base], tmp_p, "the project")
        job.done = before.bytes
        if convo:
            _pack(job, convo_root, convo, tmp_c, "the conversations")
        job.done = job.total // 2
        job.phase = "verifying"
        # The compare reads the archive, not the tree, through the meter;
        # show it as the second half all the same.
        half = job.done
        _compare(job, parent, tmp_p, "the project")
        if convo:
            _compare(job, convo_root, tmp_c, "the conversations")
        job.done = half
        sha_p = _sha256(job, tmp_p)
        sha_c = _sha256(job, tmp_c) if convo else None
        after = scan(path)
        if after.digest != before.digest:
            raise ArchiveError("files in it changed while it was being archived")
        job.done = job.total
        size_p = tmp_p.stat().st_size
        size_c = tmp_c.stat().st_size if convo else 0
        meta = session_meta.load()
        manifest: dict[str, Any] = {
            "format": FORMAT, "state": "removing", "archived_at": int(time.time()), "by": job.by,
            "host": socket.gethostname(), "path": path,
            "archive": {"dir": str(dest),
                        "project": {"file": "project.tar.zst", "bytes": size_p, "sha256": sha_p},
                        "conversations": ({"file": "conversations.tar.zst", "bytes": size_c, "sha256": sha_c,
                                           "dirs": convo, "plain_bytes": convo_bytes} if convo else None)},
            "content": {"files": before.files, "dirs": before.dirs, "symlinks": before.symlinks,
                        "bytes": before.bytes, "newest": int(before.newest), "digest": before.digest,
                        "top": before.top[:200]},
            "git": _git_info(path),
            "sessions": sorted(n for n, e in meta.items() if e.get("cwd") == path),
            "tools": {"tar": tools.get("tar"), "zstd": tools.get("zstd"), "level": _level()},
        }
        os.replace(tmp_p, dest / "project.tar.zst")
        if convo:
            os.replace(tmp_c, dest / "conversations.tar.zst")
        else:
            with contextlib.suppress(OSError):
                os.unlink(dest / "conversations.tar.zst")
        _write_json(dest / "manifest.json", manifest)
    except BaseException:
        for t in (tmp_p, tmp_c):
            with contextlib.suppress(OSError):
                os.unlink(t)
        raise
    # The copy is proven. Last look before the point of no return: nobody
    # asked to stop, and nothing has started up in the folder meanwhile.
    with job.lock:
        hit = _procs_in(path)
        if job.cancel or hit:
            for t in (dest / "project.tar.zst", dest / "conversations.tar.zst", dest / "manifest.json"):
                with contextlib.suppress(OSError):
                    os.unlink(t)
            raise ArchiveError("cancelled" if job.cancel else f"a process started in it meanwhile: {hit}")
        job.phase = "removing"
    _settle(path)
    free_before = _free(path)
    _write_json(Path(path) / MANIFEST, manifest)
    left = _remove_local(path, convo)
    _settle(path)
    freed = _free(path) - free_before
    manifest["state"] = "archived"
    manifest["content"]["freed_bytes"] = freed if 0 < freed <= 2 * (before.bytes + convo_bytes) else None
    if left:
        manifest["content"]["left_behind"] = left
    with open(os.path.join(path, NOTE), "w") as f:
        f.write(_note_text(manifest))
    _write_json(Path(path) / MANIFEST, manifest)
    with contextlib.suppress(OSError):
        _write_json(dest / "manifest.json", manifest)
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
    for d in list(os.scandir(tmp)):
        target = os.path.join(base, d.name)
        if not os.path.lexists(target):
            os.rename(d.path, target)
            continue
        for e in list(os.scandir(d.path)):          # made meanwhile: keep those, add the rest
            t = os.path.join(target, e.name)
            if not os.path.lexists(t):
                os.rename(e.path, t)
        shutil.rmtree(d.path, ignore_errors=True)
    os.rmdir(tmp)


def _do_restore(job: Job) -> None:
    path = job.path
    m = read_manifest(path)
    if m is None:
        raise ArchiveError("it isn't archived")
    # Where the archive is comes from the configuration, not from the
    # manifest: that file sits in a folder anything can write to.
    dest = remote_dir(m.get("path") or path)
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
        raise ArchiveError(f"the archive can't be reached at {dest}: {exc.strerror or exc}")
    if size != a["project"]["bytes"]:
        raise ArchiveError("the archive isn't the size the manifest records")
    freed = (m.get("content") or {}).get("freed_bytes")
    plain = m["content"]["bytes"] + ((a.get("conversations") or {}).get("plain_bytes") or 0)
    need = int(freed * 1.1) + (256 << 20) if freed else plain + (256 << 20)
    if _free(path) < need:
        raise ArchiveError(f"not enough free disk space to restore it: {need / 2**30:.1f} GB needed, "
                           f"{_free(path) / 2**30:.1f} GB free")
    job.total = 2 * size + (2 * a["conversations"]["bytes"] if conv else 0)
    if _sha256(job, proj) != a["project"]["sha256"]:
        raise ArchiveError("the archive doesn't match its recorded hash: not restoring from it")
    job.done = size
    if conv and _sha256(job, conv) != a["conversations"]["sha256"]:
        raise ArchiveError("the conversations archive doesn't match its recorded hash")
    job.done = job.total // 2
    tmp = os.path.join(path, RESTORE_TMP + secrets.token_hex(4))
    m["state"] = "restoring"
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
        with contextlib.suppress(OSError):
            _write_json(Path(path) / MANIFEST, m)
        raise
    job.phase = "finishing"
    m["state"] = "finishing"
    m["restore_tmp"] = os.path.basename(tmp)
    _write_json(Path(path) / MANIFEST, m)
    _finish_restore(path, m, dest)
    job.done = job.total


def _finish_restore(path: str, m: dict[str, Any], dest: Path | None) -> None:
    tmp = os.path.join(path, str(m.get("restore_tmp") or ""))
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
    if dest is not None:
        # Kept for a while as a spare copy; cleanup() removes it later.
        with contextlib.suppress(OSError, ArchiveError):
            _write_json(dest / "manifest.json", {**m, "state": "restored", "restored_at": int(time.time())})
    log.info("restored %s: %d files, %.2f GB", path, got.files, got.bytes / 2**30)


async def _run_job(job: Job) -> None:
    global _one_at_a_time
    if _one_at_a_time is None:
        _one_at_a_time = asyncio.Lock()
    try:
        async with _one_at_a_time:
            if job.cancel:
                raise ArchiveError("cancelled")
            if job.kind == "archive":
                busy = await in_use(job.path)
                if busy:
                    raise ArchiveError(busy)
            await asyncio.to_thread(_do_archive if job.kind == "archive" else _do_restore, job)
    except ArchiveError as exc:
        job.error = str(exc)
        log.warning("%s of %s failed: %s", job.kind, job.path, exc)
    except Exception as exc:
        job.error = f"unexpected error: {exc}"
        log.exception("%s of %s failed", job.kind, job.path)
    finally:
        job.finished = time.time()
        job.phase = "failed" if job.error else "done"


def _start(path: str, kind: str, by: str) -> Job:
    cur = _jobs.get(path)
    if cur is not None and cur.active:
        return cur
    job = Job(path=path, kind=kind, by=by)
    _jobs[path] = job
    task = asyncio.create_task(_run_job(job))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    for old in [p for p, j in _jobs.items() if not j.active and time.time() - (j.finished or 0) > 3600]:
        _jobs.pop(old, None)
    return job


async def start_archive(path: str, by: str = "manual", unused_days: int = 0) -> Job:
    """Queue the folder for archiving. ArchiveError if that is out of the
    question from the start; what needs a look at the files is found by
    the job (its ``error``)."""
    if not available():
        raise ArchiveError("archiving isn't set up on this host")
    path = os.path.realpath(path)
    if not os.path.isdir(path):
        raise ArchiveError("no such folder")
    if is_archived(path):
        raise ArchiveError("it is already archived")
    why = forbidden(path) or await in_use(path)
    if why:
        raise ArchiveError(why)
    job = _start(path, "archive", by)
    job.unused_days = unused_days
    return job


def release_for_use(path: str) -> None:
    """The folder is about to be used (a session is starting in it): stop
    an archive job that is still only copying. ArchiveError when it is
    already being removed; the caller should try again shortly."""
    job = _jobs.get(os.path.realpath(path))
    if job is not None and job.active and job.kind == "archive" and not cancel(path):
        raise ArchiveError("it is being archived right now; try again in a moment")


def start_restore(path: str) -> Job:
    """Start (or join) the restore of an archived folder."""
    path = os.path.realpath(path)
    if not is_archived(path):
        raise ArchiveError("it isn't archived")
    if not available():
        raise ArchiveError("archiving isn't set up on this host, so it can't be restored here")
    return _start(path, "restore", "manual")


def cancel(path: str) -> bool:
    job = _jobs.get(os.path.realpath(path))
    if job is None or not job.active:
        return False
    with job.lock:
        if job.phase in ("removing", "finishing"):
            return False                           # past the point of no return: let it finish
        job.cancel = True
    for p in job.procs:
        with contextlib.suppress(OSError):
            p.kill()
    return True


def info(path: str | None) -> dict[str, Any] | None:
    """For the session list: the folder's archive state and any job on it."""
    if not path:
        return None
    job = _jobs.get(path)
    m = read_manifest(path)
    if m is None and (job is None or (not job.active and not job.error)):
        return None
    out: dict[str, Any] = {"state": m["state"] if m else None}
    if m:
        c = m.get("content") or {}
        out.update(at=m.get("archived_at"), by=m.get("by"), bytes=c.get("bytes"), files=c.get("files"),
                   freed=c.get("freed_bytes"))
    if job is not None and (job.active or job.error):
        out["job"] = job.public()
    return out


# ─── after a crash, and old copies ────────────────────────────────────────

def recover(paths: list[str]) -> None:
    """Put right what a crash in the middle of a job left in these folders."""
    for path in paths:
        m = read_manifest(path)
        if m is None:
            continue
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
    host = base / (re.sub(r"[^A-Za-z0-9._-]+", "_", socket.gethostname()) or "host")
    now = time.time()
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


async def overview(folders: bool = True) -> list[dict[str, Any]]:
    """Every folder a session lives in and (``folders``) the other folders
    next to them: what it is, whether it is archived, and the quick reasons
    it couldn't be. Nothing here reads the archive directory or walks a
    tree; the file-by-file checks happen when a job runs."""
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
        item["running"] = item["running"] or name in live or not complete
        item["last_used"] = max(item["last_used"], session_meta.last_used(meta.get(name, {})))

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
        now = time.time()
        out = []
        for path, item in sorted(paths.items()):
            if not os.path.isdir(path):
                continue
            state = info(path)
            blocked = None
            if not (state and state.get("state")):
                running = [n for n in item["sessions"] if n in live]
                inner = [n for c, i in by_cwd.items() if c != path and _under(c, path) and i["running"]
                         for n in i["sessions"]]
                blocked = (forbidden(path)
                           or (f"session {running[0]} is running in it" if running else None)
                           or ("tmux didn't answer" if item["running"] and not running else None)
                           or (f"session {inner[0]} is running inside it" if inner else None)
                           or git_links(path))
            days = cfg.archive_sticky_days if item["sticky"] else cfg.archive_other_days
            if not item["sessions"] and not cfg.archive_folders:
                days = 0
            idle = (now - item["last_used"]) / 86400 if item["last_used"] else None
            out.append({
                "path": path, "name": os.path.basename(path), "sessions": sorted(item["sessions"]),
                "sticky": item["sticky"], "last_used": item["last_used"] or None,
                "size": sysstats.project_size(path), "archive": state, "blocked": blocked,
                "auto_days": days,
                # Would tonight's pass try it? (It still has to pass the file checks.)
                "due": bool(days and not blocked and not (state and state.get("state"))
                            and (idle is None or idle >= days)),
            })
        return out

    return await asyncio.to_thread(build)


async def nightly() -> int:
    """Archive what is due, oldest first, one at a time. Returns how many
    were archived."""
    if not available():
        return 0
    items = [i for i in await overview() if i["due"]]
    items.sort(key=lambda i: i["last_used"] or 0)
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
    with contextlib.suppress(Exception):
        await asyncio.to_thread(recover, known_paths())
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
