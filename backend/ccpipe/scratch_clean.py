"""Cleaning up scratch space (scratch.py measures it).

Who decides depends on whether a Claude is still at work there:

- **A project with a Claude running**: only that Claude knows what it still
  needs. ``ask_text`` is a request to list what could go and wait for an
  OK; it is put in the session's prompt box, and you send it. Nothing in
  such a project is ever removed from here.
- **Everything else**: conversations nobody has open, and what other
  programs left in your temp directory. The latter are listed by what made
  them (``_groups``): a project's own test tools can leave gigabytes there,
  and with a Claude at work in that project they are its to judge, as above.
  You pick; it is moved to a trash folder on the same filesystem (a rename:
  immediate, and undone just as fast) and deleted for good after KEEP_S, or
  at once if you say so.

What is refused, each time, just before moving (``_Look``): a folder that
changed lately, that any process has open, runs from or names in its
arguments or environment, that a container, mount, timer or service uses,
or that isn't one of the folders scratch.find() lists. Claude's own
support folders (bundled skills and the like) are never offered.

A trash entry is ``<trash>/<id>/`` with the folders, numbered, and
``entry.json`` saying where each came from. It is written before anything
moves, so an interrupted move can still be undone.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import secrets
import shutil
import stat
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import proctree, scratch, session_meta, statefile, tmux, units
from .paths import claude_project_dir, state_dir

log = logging.getLogger(__name__)

KEEP_S = 7 * 86400
FRESH_S = 24 * 3600                  # a conversation's folder changed more recently: not yet
LOOSE_S = 7 * 86400                  # other programs' files: untouched at least this long
DELETE_TIMEOUT_S = 2 * 3600
_ID = re.compile(r"^[0-9a-f]{12}$")
_FINISHED = ("done", "failed", "stopped", "completed")       # states of a background session


class CleanError(Exception):
    """Why it can't be done, in words for the user."""


# ─── what is in use ───────────────────────────────────────────────────────

@dataclass
class _Look:
    """What is in use right now. Gathered once per request, never kept."""
    claudes: set[str] = field(default_factory=set)            # conversations a live Claude has
    cwds: set[str] = field(default_factory=set)               # directories one is running in
    jobs: dict[str, str] = field(default_factory=dict)        # background sessions on record → state
    job_cwds: set[str] = field(default_factory=set)           # directories of the unfinished ones
    configs: set[str] = field(default_factory=set)            # CLAUDE_CONFIG_DIR of what is running
    paths:dict[str, str] = field(default_factory=dict)       # a path in use → by what

    def user_of(self, path: str) -> str | None:
        inside = path.rstrip("/") + "/"
        return next((who for p, who in self.paths.items() if p == path or p.startswith(inside)), None)


def _look(roots: list[str]) -> _Look:
    """*roots*: the temp directories whose contents matter. Blocking."""
    from . import archive
    out = _Look()
    _look_at_processes(roots, out)
    # A Claude with a configuration directory of its own keeps its record there.
    records = [Path(c) / "sessions" for c in {str(Path.home() / ".claude"), *out.configs}]
    for f in [f for d in records for f in d.glob("*.json")]:
        try:
            d = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        pid = d.get("pid") if isinstance(d, dict) else None
        if not isinstance(pid, int) or str(d.get("procStart", "")) != tmux._proc_start_time(pid):
            continue
        if isinstance(d.get("sessionId"), str):
            out.claudes.add(d["sessionId"])
        if isinstance(d.get("cwd"), str):
            out.cwds.add(d["cwd"])
    for j in scratch._subdirs(Path.home() / ".claude" / "jobs"):
        try:
            d = json.loads(Path(j.path, "state.json").read_text())
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            d = {}
        state = d.get("state") if isinstance(d, dict) else None
        out.jobs[j.name] = state if isinstance(state, str) else "unknown"
        cwd = d.get("cwd") if isinstance(d, dict) else None
        if isinstance(cwd, str) and out.jobs[j.name] not in _FINISHED:
            out.job_cwds.add(cwd)

    snap = archive._snapshot(fresh=True)
    for mp in snap.mounts:
        out.paths.setdefault(mp, "something mounted there")
    for name, _state, sources in snap.containers:
        for src, _rw in sources:
            out.paths.setdefault(src, f"the Docker container {name}")
    for u in units.look():
        for p in u.paths:
            out.paths.setdefault(p, f"the cron job \u201c{u.name[:60]}\u201d" if u.scope == "cron" else u.name)
    return out


def _look_at_processes(roots: list[str], out: _Look) -> None:
    """Every path under *roots* that a process is in, runs from, has open
    or mapped, or names in its arguments or environment; and the
    conversations Claudes were started on."""
    prefixes = tuple(r.rstrip("/") + "/" for r in roots)
    named = re.compile(b"|".join(re.escape(p.encode()) + rb"[^\0\s\"':;,=()<>|&]+" for p in prefixes)) if prefixes else None
    me = os.getpid()

    def add(path: str, who: str) -> None:
        if path.startswith(prefixes):
            out.paths.setdefault(path.removesuffix(" (deleted)"), who)

    for pid in os.listdir("/proc"):
        if not pid.isdigit() or int(pid) == me:
            continue
        base = f"/proc/{pid}"
        try:
            with open(f"{base}/comm") as f:
                who = f"{f.read().strip()} (process {pid})"
        except OSError:
            continue
        for link in ("cwd", "exe", "root"):
            with contextlib.suppress(OSError):
                add(os.readlink(f"{base}/{link}"), who)
        with contextlib.suppress(OSError):
            for fd in os.listdir(f"{base}/fd"):
                with contextlib.suppress(OSError):
                    add(os.readlink(f"{base}/fd/{fd}"), who)
        with contextlib.suppress(OSError):
            with open(f"{base}/maps", "rb") as f:
                for line in f:
                    cols = line.split(None, 5)
                    if len(cols) == 6:
                        add(os.fsdecode(cols[5].rstrip(b"\n")), who)
        for name in ("cmdline", "environ"):
            with contextlib.suppress(OSError):
                with open(f"{base}/{name}", "rb") as f:
                    raw = f.read()
                for m in named.findall(raw) if named else ():
                    add(os.fsdecode(m), who)
                if name == "environ":
                    key = b"CLAUDE_CONFIG_DIR="
                    out.configs.update(os.fsdecode(v[len(key):]) for v in raw.split(b"\0") if v.startswith(key + b"/"))
                if name == "cmdline" and b"claude" in raw:
                    out.claudes.update(a for a in os.fsdecode(raw).split("\0") if session_meta.UUID_RE.match(a))
    with contextlib.suppress(OSError):
        with open("/proc/net/unix") as f:
            for line in f:
                cols = line.split(None, 7)
                if len(cols) == 8:
                    add(cols[7].strip(), "an open socket")


def _claudes_own(p: scratch.Place) -> bool:
    """Not a conversation's: bundled skills, probes and the like."""
    return p.kind == "other" and os.path.basename(os.path.dirname(p.path)) == f"claude-{os.getuid()}"


def _blocked(p: scratch.Place, look: _Look, now: float) -> str | None:
    """Why this folder can't be cleaned up from here now."""
    if p.kind == "job":
        if p.owner in look.jobs:
            return "Claude still has this background session. Ask it, or delete it in Claude first."
    elif _claudes_own(p):
        return "Claude Code's own."
    live = {scratch.number_of(c) for c in look.claudes} | look.claudes
    if p.owner in look.claudes or os.path.basename(p.path) in live:
        return "A running Claude is on this conversation."
    user = look.user_of(p.path)
    if user:
        return f"In use by {user}."
    if p.newest is None or p.bytes is None:
        return "It couldn't be measured."
    if now - p.newest < FRESH_S:
        return "Something in it changed in the last 24 hours."
    return None


# ─── what there is to clean ───────────────────────────────────────────────

def _roots(places: list[scratch.Place]) -> list[str]:
    return sorted({*scratch._tmp_dirs(), str(Path.home() / ".claude" / "jobs")}
                  | {os.path.dirname(p.path) for p in places if p.kind == "job"})


async def _running() -> dict[str, str]:
    """project folder name → a running session whose Claude can be asked."""
    out: dict[str, str] = {}
    meta = await asyncio.to_thread(session_meta.load)
    for name in sorted(await tmux.claude_procs()):
        cwd = meta.get(name, {}).get("cwd")
        if cwd:
            out.setdefault(claude_project_dir(cwd).name, name)
    return out


def _repo(cwd: str) -> str:
    """The repository *cwd* belongs to: the same for its subdirectories and
    for all its worktrees, one that is gone included. Without one, *cwd*."""
    home = str(Path.home())
    at = cwd.rstrip("/")
    while at.count("/") > 1 and at != home:
        git = os.path.join(at, ".git")
        if os.path.isdir(git):
            return at
        if os.path.isfile(git):
            with contextlib.suppress(OSError, UnicodeDecodeError):
                m = re.match(r"gitdir: (/.+)/\.git/worktrees/[^/]+\s*$", Path(git).read_text())
                return m.group(1) if m else at
        at = os.path.dirname(at)
    return cwd


def _refusal(project: str, look: _Look) -> str | None:
    """Why nothing of this project is cleaned up from here."""
    cwd = scratch.cwd_of(project)
    mine = _repo(cwd) if cwd else None
    for cwds, why in ((look.cwds, "A Claude is running in this project"),
                      (look.job_cwds, "Claude has an unfinished background session for this project")):
        if any(claude_project_dir(c).name == project or (mine and _repo(c) == mine) for c in cwds):
            return f"{why}: only it knows what it still needs."
    return None


def _transcripts(cid: str, convos: dict[str, str]) -> list[str]:
    """A conversation's file, and the folder with its subagents'."""
    base = Path.home() / ".claude" / "projects" / convos[cid]
    return [str(p) for p in (base / f"{cid}.jsonl", base / cid) if p.exists()]


async def _mentioned(paths: list[str], claudes: set[str]) -> dict[str, list[str]]:
    """folder → the running sessions whose conversation names something in
    it (not just the folder, as a list of sizes does). A Claude does work
    from another conversation's scratch folder (seen 2027-01-02: 92 times
    in one project, of an older one's), and between two commands nothing in
    /proc shows that."""
    convos = await asyncio.to_thread(scratch._conversations)
    names = {p.sid: n for n, ps in (await tmux.claude_procs()).items() for p in ps}
    out: dict[str, list[str]] = {}
    gate = asyncio.Semaphore(3)

    async def search(cid: str) -> None:
        async with gate:
            # In a transcript a path is as it is here: nothing in it needs escaping.
            text = await proctree.run_argv(scratch._idle(
                ["grep", "-raohF", *(x for p in paths for x in ("-e", p + "/")), "--", *_transcripts(cid, convos)]),
                60, env={**os.environ, "LC_ALL": "C"})
        for p in set((text or "").splitlines()):
            out.setdefault(p.rstrip("/"), []).append(names.get(cid) or "another one")

    if paths:
        await asyncio.gather(*(search(c) for c in claudes if c in convos))
    return {p: sorted(set(n)) for p, n in out.items()}


async def project(name: str) -> dict[str, Any]:
    """One project's folders, each with whether it can go."""
    await scratch.refresh(force=True)
    places = [p for p in scratch.places() if p.project == name and p.bytes and not _claudes_own(p)]
    if not places:
        raise CleanError("There are no scratch files for this project any more.")
    look = await asyncio.to_thread(_look, _roots(places))
    why = _refusal(name, look)
    now = time.time()
    resumes = {e["claude"]: n for n, e in session_meta.load().items() if e.get("claude")}
    free = [p.path for p in places if not why and not _blocked(p, look, now)]
    mentioned = await _mentioned(free, look.claudes)
    items = []
    for p in sorted(places, key=lambda p: p.bytes or 0, reverse=True):
        notes = []
        if p.path in mentioned:
            who = mentioned[p.path]
            notes.append(f"Claude in {', '.join(who)} (running) has worked with files in it, and may still need them.")
        if p.owner in resumes:
            notes.append(f"Session {resumes[p.owner]} resumes this conversation: it will find these files gone.")
        if p.kind == "other":
            notes.append("Its conversation isn't here: deleted, or in the archive with its project.")
        if not (blocked := why or _blocked(p, look, now)) and (repo := await asyncio.to_thread(_checkout, p.path)):
            notes.append(f"Holds a git checkout ({os.path.relpath(repo, p.path)}): check it has nothing you still want.")
        items.append({"path": p.path, "kind": p.kind, "owner": p.owner, "bytes": p.bytes, "newest": p.newest,
                      "blocked": blocked, "notes": notes})
    asked = (await _running()).get(name)
    made = await _made_by(asked) if asked else []
    return {"project": name, "name": scratch.name_of(name), "ask": asked, "why": why,
            "bytes": sum(p.bytes or 0 for p in places), "items": items, "keep_days": KEEP_S // 86400,
            "made": [{"path": g.shown(tmp), "bytes": g.bytes, "count": len(g.places), "file": g.file} for tmp, g in made]}


def _checkout(path: str, depth: int = 3) -> str | None:
    """A git checkout in the first few levels of it."""
    level = [path]
    for _ in range(depth):
        below = []
        for d in level:
            for e in scratch._subdirs(d):
                if e.name == ".git":
                    return d
                below.append(e.path)
        level = below[:500]
    return None


async def _loose(tmp: str) -> tuple[list[scratch.Place], int, _Look]:
    """What other programs left in *tmp*, untouched for LOOSE_S and not in
    use; how many bytes are left out (too new, or in use); what is in use."""
    def entries() -> list[str]:
        out = []
        with os.scandir(tmp) as it:
            for e in it:
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                if (st.st_uid == os.getuid() and (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode))
                        and e.name != f"claude-{os.getuid()}" and not e.name.startswith(".")
                        # Small, and may stand for something that is running.
                        and not e.name.endswith((".lock", ".pid", ".sock"))):
                    out.append(e.path)
        return out

    sizes = await scratch._du(await asyncio.to_thread(entries))
    look = await asyncio.to_thread(_look, [tmp])
    # Thousands of entries: what is in use, by entry, looked up once.
    at = len(tmp.rstrip("/")) + 1
    used = {p[at:].split("/", 1)[0] for p in look.paths if p.startswith(tmp.rstrip("/") + "/")}
    now = time.time()
    good, kept = [], 0
    for path, (size, newest) in sizes.items():
        if now - newest >= LOOSE_S and os.path.basename(path) not in used:
            good.append(scratch.Place(path, scratch.OTHER, "loose", None, size, newest))
        else:
            kept += size
    return good, kept, look


def family(name: str) -> str:
    """A temporary name without its random or counted part: what the
    program that made it calls them. The whole name if it has none."""
    for rx in (r"(.+[-_.])[a-z0-9_]{8}", r"(tmp)[a-z0-9_]{8}",        # Python's tempfile
               r"(.+\.)[A-Za-z0-9]{6,12}",                             # mktemp
               r"(.*?[^\d\W].*?)\d{2,}.*", r"(.+[-_.])\d+"):           # a process id; a counter
        if m := re.fullmatch(rx, name):
            return m.group(1)
    return name


@dataclass
class Group:
    """Loose files of one family."""
    key: str                                 # the family, or REST
    places: list[scratch.Place]
    repo: str | None = None                  # the project whose code makes them …
    file: str | None = None                  # … and where
    blocked: str | None = None
    session: str | None = None               # whose Claude to ask about them

    @property
    def bytes(self) -> int:
        return sum(p.bytes or 0 for p in self.places)

    def shown(self, tmp: str) -> str:
        return os.path.join(tmp, self.key + "*" if len(self.places) > 1 else os.path.basename(self.places[0].path))


REST = "*"                                   # the group of all families under SMALL
SMALL = 2 ** 20
SEARCH_S = 25
_QUERY_MAX = 60_000                          # bytes of names per search: an argument has a limit
# Notes and logs mention such names too, but make nothing.
_PROSE = ("*.md", "*.txt", "*.rst", "*.adoc", "*.log", "*.html", "*.json", "*.jsonl", "*.csv", "*.svg")


def _ere(text: str) -> str:
    """*text* as it is, in a grep -E pattern."""
    return re.sub(r"([.\[\]{}()*+?^$|\\])", r"\\\1", text)


async def _makers(families: list[str], folder: str) -> dict[str, tuple[str, int]] | None:
    """family → the file in *folder* whose code makes such names, and how
    many places there do: the family starts a string or a path's last part,
    and a quote or a placeholder ends it. None: it couldn't be searched."""
    words: list[str] = []
    for f in families:
        if len(f.strip("-_. ")) >= 4 and "\n" not in f and sum(map(len, words)) < _QUERY_MAX:
            words.append(f)
    if not words:
        return {}
    rx = "[\"'`/=[:space:]](" + "|".join(map(_ere, words)) + ")[\"'`X${%<*]"
    env = {**os.environ, "LC_ALL": "C", "GIT_OPTIONAL_LOCKS": "0"}
    git = ["git", "-C", folder]
    if await proctree.run_argv([*git, "rev-parse", "--is-inside-work-tree"], SEARCH_S, env=env, check=True):
        argv = [*git, "grep", "--untracked", "-zoIE", "--no-color", "-e", rx, "--", *(f":(exclude){x}" for x in _PROSE)]
    else:
        argv = ["grep", "-rZoIE", "--exclude-dir=node_modules", "--exclude-dir=.venv",
                *(f"--exclude={x}" for x in _PROSE), "-e", rx, "--", folder]
    text = await proctree.run_argv(scratch._idle(argv), SEARCH_S, env=env)
    if text is None:
        return None
    out: dict[str, tuple[str, int]] = {}
    for line in text.splitlines():
        file, _, hit = line.partition("\0")
        if (word := hit[1:-1]) in words:
            first, n = out.get(word, (os.path.relpath(file, folder) if file.startswith("/") else file, 0))
            out[word] = (first, n + 1)
    return out


async def _named(tmp: str, look: _Look) -> set[str]:
    """The names in *tmp* that a running Claude's conversation mentions."""
    convos = await asyncio.to_thread(scratch._conversations)
    gate = asyncio.Semaphore(3)
    # Up to a character that ends a path, in text or in JSON.
    rx = _ere(tmp.rstrip("/")) + "/[^]/[:space:]\"'`\\:;,=()<>|&*{}$[]+"

    async def search(cid: str) -> set[str]:
        async with gate:
            text = await proctree.run_argv(scratch._idle(["grep", "-rahoE", "-e", rx, "--", *_transcripts(cid, convos)]),
                                           60, env={**os.environ, "LC_ALL": "C"})
        return {line.rsplit("/", 1)[1] for line in (text or "").splitlines() if "/" in line}
    found = await asyncio.gather(*(search(c) for c in look.claudes if c in convos))
    return set().union(*found)


async def _groups(tmp: str) -> tuple[list[Group], int]:
    """The loose files by what made them, and how many bytes are left out."""
    good, kept, look = await _loose(tmp)
    meta = await asyncio.to_thread(session_meta.load)
    live = {_repo(c) for c in look.cwds | look.job_cwds}
    known = live | {_repo(e["cwd"]) for e in meta.values() if e.get("cwd")}
    folders = [f for f in sorted(known) if os.path.isdir(f) and f != str(Path.home())]
    sessions: dict[str, str] = {}
    for name in (await _running()).values():
        sessions.setdefault(_repo(meta[name]["cwd"]), name)

    by: dict[str, Group] = {}
    named = await _named(tmp, look)
    for p in sorted(good, key=lambda p: p.bytes or 0, reverse=True):
        name = os.path.basename(p.path)
        if name in named:
            kept += p.bytes or 0
        else:
            by.setdefault(family(name), Group(family(name), [])).places.append(p)
    families = sorted(by, key=lambda k: by[k].bytes, reverse=True)
    gate = asyncio.Semaphore(4)

    async def one(folder: str) -> tuple[str, dict[str, tuple[str, int]] | None]:
        async with gate:
            return folder, await _makers(families, folder)
    found = await asyncio.gather(*(one(f) for f in folders))
    best: dict[str, tuple[bool, int]] = {}
    for folder, made in found:
        where = os.path.basename(folder)
        if made is None and folder in live:
            for g in by.values():
                g.blocked = g.blocked or f"ccpipe couldn't check whether {where} makes these, and Claude is at work there."
        for key, (file, n) in (made or {}).items():
            # Where a Claude is at work comes first: its say counts.
            if best.get(key, (False, 0)) >= (folder in live, n):
                continue
            best[key] = (folder in live, n)
            g = by[key]
            g.repo, g.file = folder, file
            if folder in live:
                g.session = sessions.get(folder)
                g.blocked = f"Made by {file} in {where}, where Claude is at work: only it knows what it still needs."
    out, small = [], []
    for g in by.values():
        if g.blocked or g.repo or g.bytes >= SMALL:
            out.append(g)
        else:
            small += g.places
    if small:
        out.append(Group(REST, small))
    return sorted(out, key=lambda g: g.bytes, reverse=True), kept


def _for_page(g: Group, tmp: str) -> dict[str, Any]:
    notes = []
    if g.repo and not g.blocked:
        notes.append(f"Made by {g.file} in {os.path.basename(g.repo)}.")
    elif g.key in ("tmp", "tmp."):
        notes.append("The name programs use when they don't choose one: there is no telling which made these.")
    return {"key": g.key, "label": "everything smaller than 1 MB" if g.key == REST else g.shown(tmp),
            "count": len(g.places), "bytes": g.bytes, "newest": max((p.newest or 0 for p in g.places), default=0),
            "blocked": g.blocked, "ask": g.session, "notes": notes}


async def _made_by(session: str) -> list[tuple[str, Group]]:
    """(temp directory, group) of what this session's project leaves among
    the loose files."""
    tmps = list(scratch.loose())
    found = await asyncio.gather(*(_groups(t) for t in tmps))
    return [(t, g) for t, (groups, _kept) in zip(tmps, found) for g in groups
            if g.session == session and g.bytes >= SMALL]


def _own_tmp(tmp: str) -> str:
    """*tmp*, if it is a temp directory of the user's own."""
    if tmp not in scratch.find()[1]:
        raise CleanError("That isn't a temp directory of yours.")
    return tmp


async def loose(tmp: str) -> dict[str, Any]:
    tmp = await asyncio.to_thread(_own_tmp, tmp)
    groups, kept = await _groups(tmp)
    return {"tmp": tmp, "bytes": sum(g.bytes for g in groups), "kept": kept, "days": LOOSE_S // 86400,
            "keep_days": KEEP_S // 86400, "groups": [_for_page(g, tmp) for g in groups]}


# ─── the trash ────────────────────────────────────────────────────────────

def _roots_file() -> Path:
    return state_dir() / "scratch_trash.json"


def _trash_roots() -> list[str]:
    data = statefile.read_json(_roots_file())
    return [r for r in data if isinstance(r, str)] if isinstance(data, list) else []


def _private(path: str) -> bool:
    return scratch._own_dir(path) and not os.lstat(path).st_mode & 0o077


def _trash_for(path: str) -> str:
    """The trash folder on the same filesystem as *path*, made if needed."""
    tmp = next((t for t in scratch._tmp_dirs() if path.startswith(t.rstrip("/") + "/")), None)
    root = os.path.join(tmp, scratch.TRASH) if tmp else str(state_dir() / "scratch-trash")
    with contextlib.suppress(FileExistsError):
        os.mkdir(root, 0o700)
    if not _private(root):
        raise CleanError(f"{root} exists and isn't a private folder of yours.")
    known = _trash_roots()
    if root not in known:
        statefile.write(_roots_file(), json.dumps([*known, root]).encode())
    return root


def _entries() -> list[tuple[str, dict[str, Any]]]:
    """(folder, record) of everything in the trash, the newest first."""
    out = []
    for root in _trash_roots():
        if not os.path.isdir(root) or not _private(root):
            continue
        for e in scratch._subdirs(root):
            if not _ID.match(e.name):
                continue
            try:
                rec = json.loads(Path(e.path, "entry.json").read_text())
                ok = rec["id"] == e.name and isinstance(rec["items"], list) and float(rec["at"]) > 0
            except (OSError, ValueError, KeyError, TypeError):
                ok = False
            if ok:
                out.append((e.path, rec))
            else:
                log.warning("scratch trash: %s has no readable entry.json; left alone", e.path)
    return sorted(out, key=lambda x: x[1]["at"], reverse=True)


def _find_entry(entry: str) -> tuple[str, dict[str, Any]]:
    hit = next((x for x in _entries() if x[1]["id"] == entry), None) if _ID.match(entry) else None
    if hit is None:
        raise CleanError("That is no longer in the trash.")
    return hit


_deleting: dict[str, asyncio.Task[None]] = {}
_restoring: set[str] = set()


def _drop(folder: str) -> None:
    """Take an entry away that is empty by now. Never anything still in it."""
    with contextlib.suppress(OSError):
        if os.listdir(folder) == ["entry.json"]:
            os.unlink(os.path.join(folder, "entry.json"))
        os.rmdir(folder)


def trash() -> list[dict[str, Any]]:
    return [{"id": r["id"], "label": r.get("label") or "", "at": int(r["at"]), "until": int(r["at"] + KEEP_S),
             "bytes": r.get("bytes"), "count": len(r["items"]), "deleting": r["id"] in _deleting or bool(r.get("deleting"))}
            for _d, r in _entries()]


def _write(folder: str, rec: dict[str, Any]) -> None:
    statefile.write(Path(folder, "entry.json"), json.dumps(rec).encode())


def _move(places: list[scratch.Place], label: str) -> tuple[str, dict[str, Any], list[str]]:
    """Into the trash as one entry. Returns its folder, its record and what
    couldn't be moved."""
    root = _trash_for(places[0].path)
    rec: dict[str, Any] = {"id": secrets.token_hex(6), "at": time.time(), "label": label,
                           "bytes": sum(p.bytes or 0 for p in places),
                           "items": [{"from": p.path, "name": str(i), "bytes": p.bytes} for i, p in enumerate(places)]}
    folder = os.path.join(root, rec["id"])
    os.mkdir(folder, 0o700)
    _write(folder, rec)
    failed = []
    for p, item in zip(places, rec["items"]):
        try:
            os.rename(p.path, os.path.join(folder, item["name"]))
        except OSError as exc:
            failed.append(f"{p.path}: {exc.strerror or exc}")
            item["name"] = ""
    if failed:
        rec["items"] = [i for i in rec["items"] if i["name"]]
        rec["bytes"] = sum(i["bytes"] or 0 for i in rec["items"])
        if rec["items"]:
            _write(folder, rec)
        else:
            _drop(folder)
    return folder, rec, failed


async def _take(places: list[scratch.Place], label: str, delete: bool) -> dict[str, Any]:
    """Move to the trash, one entry per filesystem, and delete if asked."""
    groups: dict[str, list[scratch.Place]] = {}
    for p in places:
        groups.setdefault(await asyncio.to_thread(_trash_for, p.path), []).append(p)
    moved, size, failed = 0, 0, []
    for group in groups.values():
        folder, rec, bad = await asyncio.to_thread(_move, group, label)
        failed += bad
        moved += len(rec["items"])
        size += rec["bytes"]
        log.info("scratch clean-up: %d folder(s) of %s, %s%s", len(rec["items"]), label,
                 f"{rec['bytes'] / 2**30:.1f} GB", " to be deleted" if delete else " moved to the trash")
        if delete and rec["items"]:
            _start_delete(folder, rec)
    await scratch.refresh(force=True)
    if failed and not moved:
        raise CleanError(f"Nothing was moved: {failed[0]}")
    return {"moved": moved, "bytes": size, "failed": failed[:5], "deleted": delete}


async def clean(name: str, paths: list[str], delete: bool = False) -> dict[str, Any]:
    """Clean up these folders of one project. All or nothing: one that
    can't go any more stops it, so what you saw is what happens."""
    await scratch.refresh(force=True)
    places = {p.path: p for p in scratch.places() if p.project == name}
    picked = [places[p] for p in dict.fromkeys(paths) if p in places]
    if not picked or len(picked) != len(set(paths)):
        raise CleanError("Those folders have changed since you looked. Look again.")
    look = await asyncio.to_thread(_look, _roots(picked))
    now = time.time()
    for p in picked:
        why = _refusal(name, look) or _blocked(p, look, now)
        if why:
            raise CleanError(f"{p.path}: {why}")
    return await _take(picked, scratch.name_of(name) or "conversations no longer here", delete)


async def clean_loose(tmp: str, keys: list[str], delete: bool = False) -> dict[str, Any]:
    """Clean up these groups of loose files. All or nothing, as above."""
    tmp = await asyncio.to_thread(_own_tmp, tmp)
    groups = {g.key: g for g in (await _groups(tmp))[0]}
    if not keys or any(k not in groups for k in keys):
        raise CleanError("Those files have changed since you looked. Look again.")
    for k in keys:
        if why := groups[k].blocked:
            raise CleanError(f"{groups[k].shown(tmp)}: {why}")
    return await _take([p for k in dict.fromkeys(keys) for p in groups[k].places], f"other files in {tmp}", delete)


def _restore(entry: str) -> dict[str, Any]:
    folder, rec = _find_entry(entry)
    if entry in _deleting or rec.get("deleting"):
        raise CleanError("It is being deleted.")
    left = []
    for item in rec["items"]:
        src, to = os.path.join(folder, item["name"]), item["from"]
        if not os.path.lexists(src):
            continue                                   # never moved, or back already
        if os.path.lexists(to):
            left.append(item)                          # something new has that name
            continue
        try:
            os.makedirs(os.path.dirname(to), mode=0o700, exist_ok=True)
            os.rename(src, to)
        except OSError as exc:
            raise CleanError(f"{to} couldn't be put back ({exc.strerror or exc}). It is still in the trash.")
    restored = len(rec["items"]) - len(left)
    if left:
        rec["items"], rec["bytes"] = left, sum(i["bytes"] or 0 for i in left)
        _write(folder, rec)
    else:
        _drop(folder)
    return {"restored": restored, "left": [i["from"] for i in left][:5]}


async def restore(entry: str) -> dict[str, Any]:
    if entry in _restoring:
        raise CleanError("It is being put back already.")
    _restoring.add(entry)                    # _start_delete leaves it alone meanwhile
    try:
        out = await asyncio.to_thread(_restore, entry)
    finally:
        _restoring.discard(entry)
    await scratch.refresh(force=True)
    log.info("scratch clean-up: %s restored (%d)", entry, out["restored"])
    return out


def _start_delete(folder: str, rec: dict[str, Any]) -> None:
    entry = rec["id"]
    if entry in _deleting or entry in _restoring:
        return
    task = asyncio.get_running_loop().create_task(_delete(folder, rec))
    _deleting[entry] = task
    task.add_done_callback(lambda _t: _deleting.pop(entry, None))


async def _delete(folder: str, rec: dict[str, Any]) -> None:
    """For good, at idle priority. Marked first: cut short by a restart, it
    is finished then, not offered for restoring half gone."""
    await asyncio.to_thread(_write, folder, {**rec, "deleting": True})
    # Folders without write permission (Go's module cache) can't be emptied.
    # Only folders: a file may be hard-linked to one outside.
    await proctree.run_argv(scratch._idle(["find", folder, "-xdev", "-type", "d", "!", "-perm", "-700",
                                           "-exec", "chmod", "u+rwx", "{}", ";"]), DELETE_TIMEOUT_S)
    names = [os.path.join(folder, i["name"]) for i in rec["items"] if i["name"].isdigit()]
    for i in range(0, len(names), scratch.BATCH):
        await proctree.run_argv(scratch._idle(["rm", "-rf", "--one-file-system", "--", *names[i:i + scratch.BATCH]]),
                                DELETE_TIMEOUT_S)
    if any(os.path.lexists(n) for n in names):
        log.warning("scratch clean-up: not all of %s could be deleted", folder)
        return
    await asyncio.to_thread(_drop, folder)
    log.info("scratch clean-up: %s deleted (%.1f GB)", rec.get("label"), (rec.get("bytes") or 0) / 2**30)


async def delete(entry: str) -> None:
    folder, rec = await asyncio.to_thread(_find_entry, entry)
    _start_delete(folder, rec)


async def tick() -> None:
    """Delete what has been in the trash long enough, and finish what a
    restart interrupted."""
    now = time.time()
    for folder, rec in await asyncio.to_thread(_entries):
        if rec.get("deleting") or now - rec["at"] >= KEEP_S:
            _start_delete(folder, rec)


# ─── asking a running Claude ──────────────────────────────────────────────

def ask_text(places: list[scratch.Place], made: list[tuple[str, Group]]) -> str:
    """*made*: what the project's own tools left among the loose files."""
    def size(n: int) -> str:
        return f"{n / 2**30:.1f} GB" if n >= 2**30 else f"{n / 2**20:.0f} MB"
    listed = sorted((p for p in places if p.bytes), key=lambda p: p.bytes or 0, reverse=True)[:8]
    lines = [f"- {p.path} ({size(p.bytes or 0)})" for p in listed]
    lines += [f"- {g.shown(tmp)} ({size(g.bytes)} in {len(g.places):,}, untouched for a week), left by {g.file}"
              for tmp, g in made]
    total = sum(p.bytes or 0 for p in places) + sum(g.bytes for _tmp, g in made)
    at = listed[0].path if listed else made[0][0]
    free = shutil.disk_usage(at if os.path.isdir(at) else "/").free
    return (
        f"The scratch files of this project take {size(total)}, and the disk has {size(free)} free:\n\n"
        + "\n".join(lines)
        + "\n\nPlease work out what can go. Only look for now:\n"
        "1. List what is in these folders, the biggest first, with sizes, and say for each whether you or anything "
        "still running needs it. Old build copies, downloads and logs are the likely candidates.\n"
        "2. Say what you would delete, and how much space that frees.\n"
        "3. Then wait for my OK. Delete nothing before that, and afterwards only what I agreed to, and only inside "
        "these folders. Leave the project's own files alone."
        + ("\n4. Where one of this project's tools leaves files behind, suggest how it could clean up after itself."
           if made else "")
    )


_asked: dict[str, str] = {}                  # session → the last request put in its prompt box


async def ask(session: str) -> dict[str, Any]:
    """Put the request in the session's prompt box. Never sent from here."""
    from . import drafts, ws
    cwd = (await asyncio.to_thread(session_meta.load)).get(session, {}).get("cwd")
    if not cwd or session not in await tmux.claude_procs():
        raise CleanError("No Claude is running in this session.")
    await scratch.refresh()
    name = claude_project_dir(cwd).name
    places = [p for p in scratch.places() if p.project == name and p.bytes]
    made = await _made_by(session)
    if not places and not made:
        raise CleanError("There are no scratch files for this project.")
    text = ask_text(places, made)
    # An earlier request that wasn't sent is replaced; what you typed never is.
    if (now := drafts.get(session)) and now not in (text, _asked.get(session)):
        raise CleanError("There is something in this session's prompt box already. Send or clear it first.")
    ws.set_draft(session, text)
    _asked[session] = drafts.get(session)
    return {"session": session}
