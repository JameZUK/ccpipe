"""Session lifecycle: every session is remembered (session_meta.py), a
stopped one resumes the same Claude conversation when opened, only the most
recently used few start at boot, and idle ones are stopped to free memory.

Settings (config.SessionsConfig, Settings → Sessions):
  boot_sticky / boot_other            how many of the most recently used
                                      sticky / other sessions start at boot
  idle_stop_sticky_min / _other_min   stop after this long completely idle
                                      (0 = never)

A session marked "keep awake" (session_meta "awake") is outside all of
that: never stopped for being idle, never restarted by itself for an
update (claude_update.py), never archived by the nightly pass, and started
at boot on top of the counts above, unless you had stopped it yourself.

"Completely idle" is deliberately hard to reach. A session is BUSY — and
its idle clock restarts — whenever any of these holds (busy_reason):
  1. a terminal or tile is attached;
  2. there was output or input in the pane;
  3. Claude is working, or idle with a background shell task — Claude
     Code's own status ("busy" / "shell") in ~/.claude/sessions/<pid>.json
     — or with a background MCP task ("mcp": only its footer says so)
     (attention.claude_states); older versions: a spinner in the pane title;
  4. a Claude tool command is running, foreground or background — Claude
     runs each as `bash -c 'source ~/.claude/shell-snapshots/…'`, so any
     process under Claude carrying that is a task (a CI-wait loop sleeping
     at 0 % CPU still counts);
  5. a pane's shell is running anything other than Claude — a server, a
     build, an editor, in any window or pane of the session;
  6. its processes used CPU (≥ CPU_BUSY_PCT of a core over the last tick);
  7. Claude is waiting on a question / permission prompt (its status is
     "waiting"; older versions: checked from the screen just before a stop).
Helpers Claude starts by itself (MCP servers, the Playwright browser,
language servers) are NOT tasks: on 2026-11-02 19 of 23 idle sessions had
exactly those running and nothing else.

Only CLAUDE sessions are idle-stopped — a Claude process must be running
in the session — and only when the directory is known (so it can resume).
A plain shell (one started over ssh, say) costs next to nothing and is
never touched. Every auto-stop is logged with how long it had been idle.

Resuming starts `claude --resume <its conversation>` (or `--continue` when
the transcript is gone); a session never seen running Claude resumes as a
plain shell in its directory.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shlex
import time
from pathlib import Path
from typing import Any, NamedTuple

from . import config as app_config
from . import attention, harness, proctree, session_meta, sticky, tmux
from .paths import claude_project_dir

log = logging.getLogger(__name__)

TICK_S = 60
CPU_BUSY_PCT = 3.0                 # of one core, averaged over a tick
DETAILS_EVERY_S = 300
PROMPT_RE = re.compile(r"Do you want to|Would you like to|❯\s*1\.\s*Yes|\[y/n\]|\(y/n\)", re.I)

_started = time.time()                        # ≈ process start (imported at startup)
_busy_at: dict[str, float] = {}               # last moment a busy signal was seen
_cpu_prev: dict[str, tuple[float, float]] = {}  # (monotonic, cpu seconds) last tick
_details_at: dict[str, float] = {}
_status: dict[str, dict[str, Any]] = {}


class LifecycleError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


# ─── busy / idle ──────────────────────────────────────────────────────────

def _working(title: str | None) -> bool:
    first = (title or "").lstrip()[:1]
    return bool(first) and 0x2800 <= ord(first) <= 0x28FF


OPEN, OUTPUT = "open in a terminal", "recent output"


def busy_reasons(s: tmux.TmuxSession, roots: list[int], table: proctree.Table,
                 title: str | None, now: float, mono: float,
                 claude: str | None = None) -> list[str]:
    """Every reason the session is in use right now, the most telling
    first; empty when nothing says so. All of them: a terminal being open
    on it must not hide that something is also running in it."""
    out: list[str] = []
    if s.clients > 0:
        out.append(OPEN)
    if now - s.activity < TICK_S * 2:
        out.append(OUTPUT)
    if claude == "waiting":
        out.append("waiting for an answer")
    if claude == "busy" or _working(title):
        out.append("Claude is working")
    if claude == "shell":
        out.append("background task running")
    if claude == "mcp":
        out.append("MCP task running")
    running, pids = running_in(roots, table)
    if running:
        out.append(running)
    cpu = table.cpu_of(pids)
    prev = _cpu_prev.get(s.name)
    _cpu_prev[s.name] = (mono, cpu)
    if prev and mono > prev[0]:
        pct = (cpu - prev[1]) / (mono - prev[0]) * 100.0
        if pct >= CPU_BUSY_PCT:
            out.append(f"using CPU ({pct:.0f}% of a core)")
    return out


def running_in(roots: list[int], table: proctree.Table) -> tuple[str | None, list[int]]:
    """(what is running in the session besides an idle Claude, or None;
    all its processes)."""
    pids: list[int] = []
    found: str | None = None
    for root in roots:
        rp = table.procs.get(root)
        if rp is None:
            continue
        pids.extend(table.subtree(root))
        claudes = [root] if rp.is_claude else []
        if not rp.is_claude:
            for c in table.kids.get(root, ()):
                cp = table.procs[c]
                if cp.is_claude:
                    claudes.append(c)
                elif cp.is_harness:
                    # Its own start command: what it put between itself and
                    # Claude (a model gateway, say) is part of it. Nothing
                    # but Claude can say it is idle, so without one it is
                    # running something.
                    inner = table.claudes_under(c)
                    claudes += inner
                    if not inner:
                        kid = next(iter(table.kids.get(c, ())), None)
                        found = found or f"running {table.procs[kid].comm if kid in table.procs else 'its start command'}"
                else:
                    found = found or f"running {cp.comm}"
        for cr in claudes:
            for p in table.subtree(cr)[1:]:
                if table.procs[p].is_claude_task:
                    found = found or "running a command"
    return found, pids


def busy_reason(s: tmux.TmuxSession, roots: list[int], table: proctree.Table,
                title: str | None, now: float, mono: float,
                claude: str | None = None) -> str | None:
    """Why the session is in use right now, or None if nothing says so."""
    return next(iter(busy_reasons(s, roots, table, title, now, mono, claude)), None)


def has_claude(roots: list[int], table: proctree.Table, state: str | None) -> bool:
    """Is a Claude process running in the session (any pane)?"""
    if state is not None:
        return True
    return any(table.procs[p].is_claude for r in roots for p in table.subtree(r))


def status() -> dict[str, dict[str, Any]]:
    """name → {"busy": reason | None, "reasons": [all of them],
    "idle_since": unix, "stops_at": unix | None, "elsewhere": host | None
    (it runs on another model service, with no start command saved)}, as of
    the last tick."""
    return _status


def restart_idle_clock(name: str) -> None:
    """Count *name*'s idle time from now."""
    _busy_at[name] = time.time()


async def tick() -> None:
    cfg = app_config.load().sessions
    sessions, complete = await tmux.list_sessions_checked()
    if not complete:
        return                     # tmux unreachable: decide nothing this tick
    live = {s.name for s in sessions}
    for gone in set(_status) - live:
        _status.pop(gone, None)
        _busy_at.pop(gone, None)
        _cpu_prev.pop(gone, None)
    if not sessions:
        return
    panes, details, claude, procs = await asyncio.gather(
        tmux.session_roots(), tmux.active_panes(), attention.claude_states(), tmux.claude_procs())
    table = await asyncio.to_thread(proctree.snapshot)
    stick = sticky.load()
    meta = session_meta.load()
    now, mono = time.time(), time.monotonic()
    for s in sessions:
        cwd, title = details.get(s.name, (None, None))
        roots = panes.get(s.name, [])
        state = claude.get(s.name, (None, 0))[0]
        reasons = busy_reasons(s, roots, table, title, now, mono, state)
        reason = reasons[0] if reasons else None
        if reason:
            _busy_at[s.name] = now
        m = meta.get(s.name, {})
        idle_since = max(_busy_at.get(s.name, _started), s.activity, s.created, m.get("opened", 0))
        limit = (0 if m.get("awake") else
                 cfg.idle_stop_sticky_min if s.name in stick else cfg.idle_stop_other_min)
        resumable = bool(m.get("cwd") or stick.get(s.name, {}).get("cwd") or cwd)
        claude_in = has_claude(roots, table, state)
        # On another model, started by hand: stopped, it would come back as
        # plain `claude`. Not by itself, until it has a start command.
        elsewhere = None
        if not m.get("harness"):
            elsewhere = next(filter(None, (tmux.other_service(p.pid) for p in procs.get(s.name, []))), None)
        stoppable = bool(limit and resumable and claude_in and not reason and not elsewhere)
        stops_at = idle_since + limit * 60 if stoppable else None
        _status[s.name] = {"busy": reason, "reasons": reasons, "idle_since": int(idle_since),
                           "stops_at": int(stops_at) if stops_at else None, "elsewhere": elsewhere}

        if now - _details_at.get(s.name, 0) >= DETAILS_EVERY_S:
            _details_at[s.name] = now
            try:
                sid, ccwd = await tmux.claude_sid_and_cwd(s.name)
                jobs = await tmux.attached_jobs(s.name)
                session_meta.note_details(s.name, ccwd or cwd, sid, claude_in,
                                          jobs[0] if jobs else None)
            except Exception:
                log.debug("details for %s failed", s.name, exc_info=True)

        if stops_at is not None and now >= stops_at:
            screen = await tmux.capture_screen(s.name) or []
            if attention.asking(s.name) or PROMPT_RE.search("\n".join(screen[-15:])):
                _busy_at[s.name] = now
                _status[s.name].update(busy="waiting for an answer", stops_at=None)
                continue
            # Marked while this pass was under way.
            if session_meta.is_awake(s.name):
                _status[s.name]["stops_at"] = None
                continue
            log.info("idle stop: %s (%s) — idle %.1f h, limit %d min",
                     s.name, "sticky" if s.name in stick else "ephemeral",
                     (now - idle_since) / 3600, limit)
            try:
                await stop(s.name, reason="idle")
            except Exception:
                log.exception("idle stop of %s failed", s.name)
                _busy_at[s.name] = now      # try again after another idle period


async def run() -> None:
    """Background loop (started by the app lifespan)."""
    while True:
        await asyncio.sleep(TICK_S)
        try:
            await tick()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("lifecycle tick failed")


# ─── resume / stop / forget ───────────────────────────────────────────────

def _transcript_exists(cwd: str, claude_id: str) -> bool:
    return (claude_project_dir(cwd) / f"{claude_id}.jsonl").is_file()


def resume_command(cwd: str, claude_id: str | None, shell: bool = False,
                   job: str | None = None, command: str | None = None) -> str:
    """The conversation the session was on when known (and its transcript is
    still there); otherwise the directory's most recent one. A session that
    never ran Claude gets its shell back. One that was showing a Claude
    background session attaches to it again (which restarts it if it was
    stopped), as long as Claude still has it on record. ``command``: its
    own start command (harness.py). Without a conversation on record that
    may not even be a Claude, so it is started with no arguments."""
    if shell and not command:
        return f"exec {shlex.quote(os.environ.get('SHELL') or '/bin/bash')} -i"
    if tmux.job_known(job):
        return tmux.wrap_in_shell(f"claude attach {shlex.quote(str(job))}")
    if claude_id and session_meta.UUID_RE.match(claude_id) and _transcript_exists(cwd, claude_id):
        return tmux.wrap_in_shell(harness.line(command, f"--resume {shlex.quote(claude_id)}"))
    return tmux.wrap_in_shell(harness.line(command, "" if command and not claude_id else "--continue"))


class Resumable(NamedTuple):
    cwd: str
    claude: str | None
    shell: bool
    job: str | None = None
    harness: str | None = None


def resumable(name: str) -> Resumable | None:
    m = session_meta.load().get(name, {})
    cwd = m.get("cwd") or sticky.load().get(name, {}).get("cwd")
    return Resumable(cwd, m.get("claude"), bool(m.get("shell")), m.get("job"), m.get("harness")) if cwd else None


def ended_note(name: str) -> str:
    """Why a session that was open is no longer running, for the terminal."""
    m = session_meta.load().get(name)
    if m is None:
        return f"{name} was removed"
    return {"stopped": f"{name} was stopped",
            "idle": f"{name} was stopped after being idle",
            "update": f"{name} was restarted on the new Claude Code"}.get(m.get("stop_reason", ""),
                                                                f"{name} has ended")


async def resume(name: str, *, capped: bool = True) -> None:
    """Start a remembered session again in its directory. No-op if running."""
    if await tmux.session_exists(name):
        return
    target = resumable(name)
    if target is None:
        raise LifecycleError(404, "nothing to resume: its directory isn't known")
    cwd, claude_id, shell, job, command = target
    # A project in the archive comes back first (archive.py): this folder,
    # or one it is in (then it doesn't even exist until that is done). It
    # takes minutes, so it isn't waited for here: 202 says "started, ask
    # again".
    from fastapi import HTTPException
    from . import archive
    from .routes.fs import _enforce_fs_jail
    root = archive.holder(cwd)
    if root is not None:
        try:
            _enforce_fs_jail(Path(root))
        except HTTPException:
            raise LifecycleError(403, f"directory is outside the allowed root: {root}")
        try:
            ready = archive.open_for_use(cwd)
        except archive.ArchiveError as exc:
            raise LifecycleError(409, str(exc))
        if not ready:
            raise LifecycleError(202, f"{name} is being restored from the archive; "
                                      "it opens by itself when that is done")
    try:
        resolved = Path(cwd).resolve(strict=True)
    except (OSError, RuntimeError):
        raise LifecycleError(409, f"its directory no longer exists: {cwd}")
    if not resolved.is_dir():
        raise LifecycleError(409, f"not a directory: {cwd}")
    # Same jail as creating a session (the recorded cwd came from the pane,
    # which a shell can have cd'd anywhere).
    try:
        _enforce_fs_jail(resolved)
    except HTTPException:
        raise LifecycleError(403, f"directory is outside the allowed root: {cwd}")
    if capped and await tmux.at_session_cap():
        raise LifecycleError(429, f"session limit reached ({tmux.MAX_SESSIONS})")
    await tmux.create_session(name, command=resume_command(str(resolved), claude_id, shell, job, command),
                              cwd=str(resolved))
    session_meta.mark_running(name)
    _busy_at[name] = time.time()
    log.info("resumed session %r in %s%s (%s)", name, resolved, f" with {harness.program(command)}" if command else "",
             "shell" if shell else f"background session {job}" if tmux.job_known(job) else f"conversation {claude_id}" if claude_id else "latest conversation")


async def _stop_background(name: str) -> None:
    """End the Claude background sessions this session is showing. Ending
    the pane only ends the viewer: the Claude behind it runs under Claude's
    own daemon and would carry on, unseen, holding its memory. If one
    can't be stopped the session is left as it is, still visible."""
    for job in await tmux.attached_jobs(name):
        if not await tmux.stop_job(job):
            raise LifecycleError(500, f"could not stop its background Claude ({job}); "
                                      f"try `claude stop {job}` in the session")
        log.info("stopped background Claude %s of session %r", job, name)


async def _respawn_background(name: str) -> None:
    """Have Claude restart the background sessions this session shows, on
    the installed version (`claude respawn`). They keep running under
    Claude's daemon; only the viewer in the pane ends."""
    for job in await tmux.attached_jobs(name):
        if not await tmux.respawn_job(job):
            raise LifecycleError(500, f"could not restart its background Claude ({job})")
        log.info("respawned background Claude %s of session %r", job, name)


async def restart_for_update(name: str) -> None:
    """Restart the session's Claude on the installed Claude Code, same
    conversation (claude_update.py decides when that is safe). If the
    resume fails the session is left stopped, to be resumed with a tap."""
    await stop(name, reason="update", respawn=True)
    await resume(name, capped=False)


async def stop(name: str, reason: str = "stopped", *, respawn: bool = False) -> None:
    """Stop the session's processes, keeping it listed to resume later.
    ``respawn``: a background Claude it shows is restarted, not stopped."""
    if not await tmux.session_exists(name):
        return
    try:
        sid, cwd = await tmux.claude_sid_and_cwd(name)
        details, panes, states = await asyncio.gather(
            tmux.active_panes(), tmux.session_roots(), attention.claude_states())
        table = await asyncio.to_thread(proctree.snapshot)
        claude_in = has_claude(panes.get(name, []), table, states.get(name, (None, 0))[0])
        jobs = await tmux.attached_jobs(name)
        session_meta.note_details(name, cwd or details.get(name, (None, None))[0], sid, claude_in,
                                  jobs[0] if jobs else None)
    except Exception:
        log.debug("details before stop failed", exc_info=True)
    if respawn:
        await _respawn_background(name)
    else:
        await _stop_background(name)
    if not await tmux.kill_session(name):
        raise LifecycleError(500, "stop failed")
    session_meta.mark_stopped(name, reason)
    _status.pop(name, None)


async def forget(name: str) -> None:
    """Stop it if running and remove it from the list for good (sticky too,
    or it would come back after a reboot)."""
    if await tmux.session_exists(name):
        await _stop_background(name)
        await tmux.kill_session(name)
    session_meta.forget(name)
    sticky.clear(name)
    _status.pop(name, None)


# ─── boot ─────────────────────────────────────────────────────────────────

async def boot_restore() -> None:
    """At boot — a tmux server that started with ccpipe, so every session
    died since ccpipe last ran — start the sessions kept awake (not one you
    had stopped yourself) and, besides those, the most recently used
    ``boot_sticky`` sticky and ``boot_other`` other sessions.

    A backend restart (deploy) finds the tmux server already running and
    starts nothing, even when no user session is running: sessions the
    user stopped stay stopped. The server's age is the test, not the
    session count — ccpipe's hidden anchor session keeps the server alive
    with zero user sessions, and the lifespan creates that anchor before
    this runs."""
    if await tmux.list_sessions():
        return
    started = await tmux.server_started_at()
    if started is None or started < int(_started) - 1:
        log.info("boot: tmux server predates ccpipe (a restart, not a boot) — starting nothing")
        return
    cfg = app_config.load().sessions
    meta = session_meta.load()
    stick = sticky.load()
    names = {n for n, e in meta.items() if e.get("cwd")} | {n for n, e in stick.items() if e.get("cwd")}
    # Not the archived ones: starting them would unpack them at every boot.
    from . import archive
    names = {n for n in names
             if archive.holder(meta.get(n, {}).get("cwd") or stick.get(n, {}).get("cwd")) is None}

    def recency(n: str) -> int:
        return session_meta.last_used(meta.get(n, {}))

    awake = sorted(n for n in names if meta.get(n, {}).get("awake")
                   and meta[n].get("stop_reason") != "stopped")
    rest = names - set(awake)
    picks = (awake
             + sorted((n for n in rest if n in stick), key=recency, reverse=True)[:cfg.boot_sticky]
             + sorted((n for n in rest if n not in stick), key=recency, reverse=True)[:cfg.boot_other])
    log.info("boot: starting %d of %d remembered sessions (%d kept awake, %d sticky, %d other max): %s",
             len(picks), len(names), len(awake), cfg.boot_sticky, cfg.boot_other, ", ".join(picks) or "none")

    async def one(n: str) -> None:
        try:
            await resume(n, capped=False)
        except Exception as exc:
            log.warning("boot: could not start %r: %s", n, exc)

    await asyncio.gather(*(one(n) for n in picks))
