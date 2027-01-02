"""What needs looking after on this machine, for the landing page's host line.

  disk       the filesystems ccpipe, the projects and the temp files are on.
             Low or nearly full: shown, and pushed once (notify.host) with
             what grew most since about a day before
  services   systemd units of yours, or the system's, that have failed
  reboot     the running kernel's modules are gone: an update replaced them
  reclaim    what Docker, package managers and caches could give back. With
             the command for it; ccpipe runs none of them
  repos      git checkouts with work that exists only here

The first three are alerts; the other two are there when you look. Free
space is read every minute. The rest takes processes (git, docker, du), so
it is measured at idle priority, every MEASURE_S, or when you press "check
again". Nothing here changes anything outside host.json.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import proctree, scratch, statefile, units
from .paths import state_dir

log = logging.getLogger(__name__)

GB = 2**30
TICK_S = 60
UNITS_S = 300
MEASURE_S = 6 * 3600
SAMPLES = 120                        # 30 days of them
# Low / nearly full: a share of the disk, but no more than so much. 10% of
# a 4 TB disk is no reason to worry anyone.
LOW = (0.10, 20 * GB)
FULL = (0.05, 10 * GB)
REARM = 1.15                         # told again only after it has been this much better
GREW_MIN = 200 * 2**20
SHOW_MIN = 500 * 2**20
RANK = {"ok": 0, "warn": 1, "bad": 2}

_lock = threading.Lock()
_units: list[dict[str, Any]] = []
_units_at = -1e9
_measured: dict[str, Any] = {"at": None, "reclaim": [], "repos": []}
_measuring: asyncio.Task[None] | None = None


def size(n: float) -> str:
    return f"{n / GB:.1f} GB" if n >= GB else f"{n / 2**20:.0f} MB"


# ─── state ────────────────────────────────────────────────────────────────

def _path() -> Path:
    return state_dir() / "host.json"


def _load() -> dict[str, Any]:
    data = statefile.read_json(_path())
    d = data if isinstance(data, dict) else {}
    return {"samples": [s for s in d.get("samples") or [] if isinstance(s, dict) and isinstance(s.get("parts"), dict)
                        and isinstance(s.get("at"), (int, float))],
            "ignored": {k: str(v) for k, v in (d.get("ignored") or {}).items()} if isinstance(d.get("ignored"), dict) else {},
            "told": d.get("told") if isinstance(d.get("told"), dict) else {}}


def _update(change: Callable[[dict[str, Any]], None]) -> None:
    """Read, change and write it in one go: several tasks do."""
    with _lock:
        data = _load()
        change(data)
        try:
            statefile.write(_path(), json.dumps(data).encode())
        except OSError as exc:
            log.warning("could not save host.json: %s", exc)


# ─── disk ─────────────────────────────────────────────────────────────────

def _level(free: int, total: int) -> str:
    if free < min(FULL[0] * total, FULL[1]):
        return "bad"
    return "warn" if free < min(LOW[0] * total, LOW[1]) else "ok"


def disks() -> list[dict[str, Any]]:
    """Each disk once, however many of its filesystems are in use."""
    from . import archive
    table = archive._mount_table()
    seen: dict[str, dict[str, Any]] = {}
    for path in ("/", str(Path.home()), str(state_dir()), *scratch._tmp_dirs()):
        try:
            st = os.statvfs(path)
        except OSError:
            continue
        total, free = st.f_blocks * st.f_frsize, st.f_bavail * st.f_frsize
        device = archive._device_of(os.path.realpath(path), table) or path
        # A RAM disk isn't where anything piles up unseen: it is emptied by
        # a reboot and counted as memory.
        if total and device not in seen and device not in ("tmpfs", "ramfs"):
            seen[device] = {"path": path, "total": total, "free": free, "level": _level(free, total)}
    return list(seen.values())


def grew(samples: list[dict[str, Any]], now: float | None = None) -> dict[str, Any] | None:
    """What has grown most between the sample about a day before the last
    one and the last one."""
    if len(samples) < 2:
        return None
    last = samples[-1]
    older = [s for s in samples[:-1] if last["at"] - s["at"] >= 3600]
    if not older:
        return None
    base = min(older, key=lambda s: abs(last["at"] - s["at"] - 86400))
    parts = [(k, v - base["parts"].get(k, 0)) for k, v in last["parts"].items() if isinstance(v, int)]
    top = sorted((p for p in parts if p[1] >= GREW_MIN), key=lambda p: p[1], reverse=True)[:4]
    return {"since": int(base["at"]), "parts": [{"what": k, "bytes": v} for k, v in top]}


async def _check_disks() -> None:
    """Push once when a disk gets low, and once more when it is nearly full."""
    from . import notify
    data = await asyncio.to_thread(_load)
    told, changed = dict(data["told"]), False
    for d in await asyncio.to_thread(disks):
        before = told.get(d["path"], "ok")
        if RANK[d["level"]] > RANK.get(before, 0):
            await measure()
            data = await asyncio.to_thread(_load)
            g = grew(data["samples"])
            body = f"{size(d['free'])} free of {size(d['total'])}."
            if g and g["parts"]:
                body += " Grew most: " + ", ".join(f"{p['what']} +{size(p['bytes'])}" for p in g["parts"][:3]) + "."
            log.warning("disk %s: %s", d["path"], body)
            await notify.host("Disk nearly full" if d["level"] == "bad" else "Disk space is low", body,
                              urgent=d["level"] == "bad")
            told[d["path"]], changed = d["level"], True
        elif before != "ok" and _level(int(d["free"] / REARM), d["total"]) != before:
            now = _level(int(d["free"] / REARM), d["total"])
            if RANK[now] < RANK[before]:
                told[d["path"]], changed = now, True
    if changed:
        await asyncio.to_thread(_update, lambda d: d.update(told=told))


# ─── services and the kernel ──────────────────────────────────────────────

def _failed_units() -> list[dict[str, Any]]:
    from . import archive
    out = []
    for scope in ("user", "system"):
        try:
            listed = json.loads(units._systemctl(scope, "list-units", "--state=failed", "-o", "json") or "[]")
        except ValueError:
            continue
        names = [u["unit"] for u in listed if isinstance(u, dict) and isinstance(u.get("unit"), str)][:50]
        info = units.show(scope, names, "Description", "Result", "ExecMainStatus", "InactiveEnterTimestamp",
                          "TriggeredBy", "FragmentPath")
        sc = "systemctl --user" if scope == "user" else "systemctl"
        for name in names:
            d = info.get(name, {})
            code = d.get("ExecMainStatus", "0")
            result = d.get("Result", "")
            why = {"203": "its program could not be started", "200": "its folder could not be entered"}.get(code) or (
                f"it ended with exit code {code}" if result == "exit-code" else
                {"timeout": "it timed out", "oom-kill": "it was ended because memory ran out",
                 "signal": "it was killed", "start-limit-hit": "it failed too often in a row"}.get(result, result))
            detail = ". ".join(x for x in (d.get("Description", "") if d.get("Description") != name else "",
                                           f"{why[:1].upper()}{why[1:]}" if why else "",
                                           d.get("InactiveEnterTimestamp", "")) if x)
            fix, command = "See why:", f"{'journalctl --user' if scope == 'user' else 'journalctl'} -u {name} -n 30"
            try:
                paths = units.paths_in(Path(d["FragmentPath"]).read_text()) if d.get("FragmentPath") else set()
            except (OSError, UnicodeDecodeError):
                paths = set()
            away = next((a for p in sorted(paths) if (a := archive.holder(p))), None)
            timer = next(iter(d.get("TriggeredBy", "").split()), None)
            if away:
                fix = (f"It uses {os.path.basename(away)}, which is archived. Restore that project, or switch "
                       f"{'its timer' if timer else 'it'} off:")
                command = f"{sc} disable --now {timer or name}"
            out.append({"key": f"unit:{scope}:{name}", "level": "warn", "text": f"{name} failed",
                        "detail": detail, "fix": fix, "command": command,
                        "clear": f"{sc} reset-failed {name}"})
    return out


def reboot() -> dict[str, Any] | None:
    """The machine needs a restart to finish an update."""
    kernel = os.uname().release
    alert = {"key": f"reboot:{kernel}", "level": "warn", "text": "reboot needed", "detail": "", "fix": "", "command": ""}
    if os.path.exists("/run/reboot-required"):                     # Debian, Ubuntu
        return {**alert, "detail": "An update asks for it."}
    base = next((d for d in ("/usr/lib/modules", "/lib/modules") if os.path.isdir(d)), None)
    if base is None or os.path.isdir(os.path.join(base, kernel)):
        return None
    try:
        others = sorted(e.name for e in os.scandir(base) if os.path.exists(os.path.join(e.path, "modules.dep")))
    except OSError:
        return None
    if not others:
        return None                                                # a container: it has no kernel of its own
    return {**alert, "detail": f"Linux {kernel} is running, and an update has removed its modules (installed: "
                               f"{', '.join(others)}). Drivers that aren't loaded yet can't be until you restart."}


# ─── what could be given back, and what isn't backed up ───────────────────

_DOCKER_SIZE = re.compile(r"^([\d.]+)\s*([kKMGT]?B)")
_UNIT = {"B": 1, "kB": 1e3, "KB": 1e3, "MB": 1e6, "GB": 1e9, "TB": 1e12}
# A cache's folder under ~/.cache → how its own program empties it.
_CACHE_COMMANDS = {"uv": "uv cache prune", "pip": "pip cache purge", "go-build": "go clean -cache",
                   "paru": "paru -Sc", "yay": "yay -Sc"}


def _docker_bytes(text: str) -> int:
    m = _DOCKER_SIZE.match(text or "")
    return int(float(m.group(1)) * _UNIT.get(m.group(2), 0)) if m else 0


async def _reclaim() -> list[dict[str, Any]]:
    out = []
    docker = await proctree.run_argv(["docker", "system", "df", "--format", "{{json .}}"], 60, check=True)
    for line in (docker or "").splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        what = {"Images": ("Docker images no container uses", "docker image prune -a",
                           "They are downloaded or built again when needed."),
                "Build Cache": ("Docker build cache", "docker builder prune", "The next builds take longer."),
                "Containers": ("Stopped Docker containers", "docker container prune",
                               "Deletes them, with anything written inside them.")}.get(d.get("Type"))
        if what:
            out.append({"what": what[0], "bytes": _docker_bytes(d.get("Reclaimable", "")), "command": what[1],
                        "note": what[2]})
    for path, name, command in (("/var/cache/pacman/pkg", "Downloaded packages (pacman)", "sudo paccache -rk1"),
                                ("/var/cache/apt/archives", "Downloaded packages (apt)", "sudo apt clean"),
                                ("/var/cache/dnf", "Downloaded packages (dnf)", "sudo dnf clean packages"),
                                ("/var/log/journal", "The system's log", "sudo journalctl --vacuum-size=500M")):
        if os.path.isdir(path):
            got = (await scratch._du([path])).get(path)
            out.append({"what": name, "bytes": got[0] if got else 0, "command": command, "note": ""})
    cache = Path.home() / ".cache"
    for path, (n, _when) in (await scratch._du([d.path for d in scratch._subdirs(cache)])).items():
        name = os.path.basename(path)
        out.append({"what": f"~/.cache/{name}", "bytes": n, "command": _CACHE_COMMANDS.get(name, ""),
                    "note": "" if name in _CACHE_COMMANDS else "A cache by its place, but check before deleting it."})
    return sorted((x for x in out if x["bytes"] >= SHOW_MIN), key=lambda x: x["bytes"], reverse=True)


_GIT = ["git", "-c", "core.fsmonitor=false", "-C"]


async def _repo(path: str) -> dict[str, Any] | None:
    """What of a checkout exists only on this machine."""
    async def git(*args: str) -> str | None:
        return await proctree.run_argv(scratch._idle([*_GIT, path, *args]), 30, check=True, env={
            **os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"})

    linked = os.path.isfile(os.path.join(path, ".git"))              # a worktree: its commits are the main one's
    status, remotes, ahead = await asyncio.gather(
        git("status", "--porcelain", "--ignore-submodules"), git("remote"),
        git("rev-list", "--count", "--branches", "--not", "--remotes"))
    if status is None:
        return None
    changed = len(status.splitlines())
    remote = bool((remotes or "").strip())
    unpushed = int(ahead) if remote and not linked and (ahead or "").strip().isdigit() else 0
    if not changed and not unpushed and (remote or linked):
        return None
    return {"path": path, "name": os.path.basename(path), "changed": changed, "unpushed": unpushed,
            "remote": remote or linked}


async def _repos(folders: list[str]) -> list[dict[str, Any]]:
    gate = asyncio.Semaphore(3)

    async def one(path: str) -> dict[str, Any] | None:
        async with gate:
            return await _repo(path)

    found = await asyncio.gather(*(one(p) for p in folders if os.path.lexists(os.path.join(p, ".git"))))
    return sorted((r for r in found if r), key=lambda r: (not r["remote"], r["unpushed"], r["changed"]), reverse=True)


async def _measure() -> None:
    from . import archive
    folders = [p for p in await asyncio.to_thread(archive.all_folders) if not archive.is_archived(p)]
    await scratch.refresh(force=True)
    sizes, reclaim, repos = await asyncio.gather(scratch._du(folders), _reclaim(), _repos(folders))
    now = time.time()
    _measured.update(at=int(now), reclaim=reclaim, repos=repos)
    parts = {f"{os.path.basename(p)} (project)": n for p, (n, _t) in sizes.items()}
    o = scratch.overview()
    for g in o["projects"]:
        parts[f"{g['name'] or 'old conversations'} (scratch)"] = g["bytes"]
    for x in o["loose"]:
        parts[f"temporary files in {x['path']}"] = x["bytes"]
    for r in reclaim:
        parts[r["what"]] = r["bytes"]
    sample = {"at": int(now), "parts": parts}
    await asyncio.to_thread(_update, lambda d: d.update(samples=[*d["samples"], sample][-SAMPLES:]))


async def measure() -> None:
    """Measure now, or wait for the measuring that is going on."""
    global _measuring
    if _measuring is None or _measuring.done():
        _measuring = asyncio.create_task(_measure())
    await asyncio.shield(_measuring)


async def _refresh_units(force: bool = False) -> None:
    global _units, _units_at
    if force or time.monotonic() - _units_at >= UNITS_S:
        _units_at = time.monotonic()
        _units = await asyncio.to_thread(_failed_units)


# ─── for the page ─────────────────────────────────────────────────────────

async def snapshot() -> dict[str, Any]:
    await _refresh_units()
    data = await asyncio.to_thread(_load)
    found = await asyncio.to_thread(disks)
    alerts: list[dict[str, Any]] = []
    held = scratch.overview()["total"]
    for d in found:
        if d["level"] != "ok":
            alerts.append({"key": f"disk:{d['path']}", "level": d["level"], "fixed": True,
                           "text": f"{'disk nearly full' if d['level'] == 'bad' else 'disk space is low'}: "
                                   f"{size(d['free'])} free", "detail": f"Of {size(d['total'])}."
                                     + (f" Claude's scratch files and other temporary files take {size(held)}." if held else ""),
                           "fix": "Clean up in Settings \u2192 Sessions \u2192 scratch space." if held else "", "command": ""})
    alerts += [u for u in _units if u["key"] not in data["ignored"]]
    again = await asyncio.to_thread(reboot)
    if again and again["key"] not in data["ignored"]:
        alerts.append(again)
    return {"level": max((a["level"] for a in alerts), key=lambda x: RANK[x], default="ok"),
            "alerts": alerts, "disks": found, "grew": grew(data["samples"]),
            "ignored": [{"key": k, "text": v} for k, v in sorted(data["ignored"].items())],
            "measuring": _measuring is not None and not _measuring.done(), **_measured}


async def check() -> None:
    await _refresh_units(force=True)
    await measure()


async def ignore(key: str, on: bool) -> None:
    """Leave an alert out of the line, or bring it back."""
    known = {a["key"]: a["text"] for a in (await snapshot())["alerts"] if not a.get("fixed")}
    if on and key not in known:
        raise KeyError(key)

    def change(data: dict[str, Any]) -> None:
        if on:
            data["ignored"][key] = known[key]
        else:
            data["ignored"].pop(key, None)
    await asyncio.to_thread(_update, change)


async def run() -> None:
    """Background loop (started by the app lifespan)."""
    from . import scratch_clean
    last_trash = -1e9
    await asyncio.sleep(TICK_S)
    while True:
        try:
            samples = (await asyncio.to_thread(_load))["samples"]
            if _measured["at"] is None or not samples or time.time() - samples[-1]["at"] >= MEASURE_S:
                await measure()
            await _check_disks()
            if time.monotonic() - last_trash >= 3600:
                last_trash = time.monotonic()
                await scratch_clean.tick()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("host check failed")
        await asyncio.sleep(TICK_S)
