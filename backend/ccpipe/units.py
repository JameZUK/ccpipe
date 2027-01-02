"""Which systemd units and cron jobs use a folder.

A nightly timer whose script lives in a project fails every night once the
project is archived, and nothing connects the two (it happened: a disk
clean-up stopped the day its project went to the archive). Nothing in
/proc shows it either: between two runs there is no process.

Looked at: the units you or an administrator wrote (not the
distribution's, under /usr/lib) and your crontab. Only paths written out in
them are seen, not what a script goes on to call. Reads only.
"""
from __future__ import annotations

import contextlib
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

_PATH = re.compile(r"(?<![\w./:])/[^\s\"'\\;,|&<>()]+")
_SUFFIXES = (".service", ".timer", ".path", ".socket", ".mount")


@dataclass
class Unit:
    name: str
    scope: str                                   # "user" | "system" | "cron"
    paths: set[str] = field(default_factory=set)
    description: str = ""
    running: bool = False
    enabled: bool = False
    triggers: list[str] = field(default_factory=list)     # active timers (…) that start it

    def uses(self, folder: str) -> str | None:
        """The first path of it at or under *folder*."""
        return next((p for p in sorted(self.paths) if p == folder or p.startswith(folder.rstrip("/") + "/")), None)

    @property
    def live(self) -> bool:
        """It runs, or something will start it. Not: a unit left disabled."""
        return self.running or self.enabled or bool(self.triggers)


def paths_in(text: str) -> set[str]:
    """Absolute paths in a unit file or a crontab line."""
    home = str(Path.home())
    for var in ("%h", "${HOME}", "$HOME"):
        text = text.replace(var, home)
    text = re.sub(r"(?<![\w./])~/", home + "/", text)
    out = set()
    for m in _PATH.finditer(text):
        # A PATH-like list is several.
        out.update(p.rstrip("/") for p in m.group().split(":") if p.startswith("/") and len(p) > 1)
    return out


def _dirs() -> list[tuple[str, Path]]:
    conf = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return [("user", Path(conf) / "systemd" / "user"), ("user", Path("/etc/systemd/user")),
            ("system", Path("/etc/systemd/system"))]


def _systemctl(scope: str, *args: str) -> str:
    exe = shutil.which("systemctl")
    if not exe:
        return ""
    try:
        return subprocess.run([exe, *(["--user"] if scope == "user" else []), "--no-pager", *args],
                              capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def show(scope: str, names: list[str], *props: str) -> dict[str, dict[str, str]]:
    """`systemctl show` of several units: name → property → value."""
    if not names:
        return {}
    text = _systemctl(scope, "show", *(f"--property={p}" for p in ("Id", *props)), "--", *names)
    out: dict[str, dict[str, str]] = {}
    for block in text.split("\n\n"):
        d = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if d.get("Id"):
            out[d["Id"]] = d
    return out


def _unit_files() -> dict[tuple[str, str], Unit]:
    found: dict[tuple[str, str], Unit] = {}
    for scope, base in _dirs():
        try:
            entries = list(os.scandir(base))
        except OSError:
            continue
        for e in entries:
            name = e.name.removesuffix(".d")
            # "x@.service" is a template: its instances are other names.
            if not name.endswith(_SUFFIXES) or "@." in name:
                continue
            files = [e.path]
            if e.name.endswith(".d"):
                with contextlib.suppress(OSError):
                    files = [f.path for f in os.scandir(e.path) if f.name.endswith(".conf")]
            unit = found.setdefault((scope, name), Unit(name, scope))
            for f in files:
                with contextlib.suppress(OSError, UnicodeDecodeError):
                    lines = Path(f).read_text().splitlines()
                    unit.paths |= paths_in("\n".join(x for x in lines if not x.lstrip().startswith(("#", ";"))))
                    real = os.path.realpath(f)
                    if real != f:
                        unit.paths.add(real)          # linked to a file in the project
    return found


def _cron() -> list[Unit]:
    exe = shutil.which("crontab")
    if not exe:
        return []
    try:
        text = subprocess.run([exe, "-l"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    out = []
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#") and (paths := paths_in(line)):
            out.append(Unit(line, "cron", paths, enabled=True))
    return out


def look() -> list[Unit]:
    """Every unit and cron job that is in use and names a path. Blocking."""
    found = _unit_files()
    for scope in ("user", "system"):
        mine = {n: u for (s, n), u in found.items() if s == scope and u.paths}
        state = show(scope, list(mine), "ActiveState", "SubState", "UnitFileState", "TriggeredBy", "Description")
        timers = {t for d in state.values() for t in d.get("TriggeredBy", "").split()}
        active = {n for n, d in show(scope, sorted(timers), "ActiveState").items() if d.get("ActiveState") == "active"}
        for name, unit in mine.items():
            d = state.get(name, {})
            unit.description = d.get("Description", "")
            unit.running = d.get("SubState") == "running" or d.get("ActiveState") == "activating"
            unit.enabled = d.get("UnitFileState", "").startswith("enabled")
            unit.triggers = [t for t in d.get("TriggeredBy", "").split() if t in active]
    return [u for u in found.values() if u.paths and u.live] + _cron()
