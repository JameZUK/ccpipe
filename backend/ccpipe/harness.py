"""The command a session is started with: ``claude`` unless it has its own.

Meant for commands that run Claude Code on another model, usually a small
function in your shell's start-up file (``gemini-code``, ``qwen4``) that
sets a few variables and ends in ``claude … "$@"``. Claude Code's own files
are then the same as ever, so the session list, history, resuming, idle
detection and spoken replies all keep working. ccpipe adds ``--resume
<conversation>`` or ``--continue`` when it starts a session again, so the
command has to pass its arguments on.

Another program altogether works as far as being started: it is started
with no arguments, and never stopped for being idle (only Claude says
whether it is working).

Functions and aliases exist only in an interactive shell, so the command
runs in one: ``$SHELL -ic ': ccpipe-harness; gemini-code --resume …'``.
The ``:`` (it does nothing) marks that shell, so that what runs under it
isn't taken for something you started next to Claude (proctree.py,
lifecycle.running_in).
"""
from __future__ import annotations

import os
import re
import shlex

DEFAULT = "claude"
MAX_LEN = 200
MAX_KNOWN = 20
MARK = ": ccpipe-harness;"
# Ctrl+Z does nothing in a session started with plain ``claude``: there is
# no job control there. In this shell it would suspend Claude, the shell
# would carry on to its end, and Claude would be hung up. So: back to the
# foreground at once. A function that calls itself, not a loop: bash leaves
# a loop when something in it is suspended, so a second Ctrl+Z would get
# through. (fish and others: left as they are.)
_STAY = '; ccpipe_stay() { [ -n "$(jobs -s)" ] && { fg >/dev/null 2>&1 || sleep 0.2; ccpipe_stay; }; }; ccpipe_stay'
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def clean(text: object) -> str | None:
    """A start command as it is stored; None for the default. ValueError
    says, for the user, what is wrong with it.

    One command with its arguments, not a script: it has to be possible to
    add ``--resume …`` at the end. Every word is quoted when it is run, so
    ``;``, ``|`` or ``$(…)`` would reach the command as plain text, which
    is never what was meant: they are refused instead."""
    if text is None:
        return None
    if not isinstance(text, str):
        raise ValueError("the start command must be text")
    text = text.strip()
    if not text or text == DEFAULT:
        return None
    if len(text) > MAX_LEN:
        raise ValueError(f"the start command is longer than {MAX_LEN} characters")
    if not text.isprintable():
        raise ValueError("the start command must be a single line")
    try:
        words = shlex.split(text)
    except ValueError:
        raise ValueError("the start command has an unclosed quote")
    at = _command_at(words)
    if at is None:
        raise ValueError("the start command has no command in it")
    if words[at].startswith("-"):
        raise ValueError("the start command can't start with a dash")
    if re.search(r"[;&|<>`]|\$\(", text):
        raise ValueError("the start command must be one command: put anything longer in a shell "
                         "function or a script, and use its name here")
    return text


def _command_at(words: list[str]) -> int | None:
    """Where the command is, after any NAME=value in front of it."""
    return next((i for i, w in enumerate(words) if not _ASSIGN.match(w)), None)


def program(command: str) -> str:
    """The command's own name, without variables and arguments."""
    words = shlex.split(command)
    at = _command_at(words)
    return words[at] if at is not None else command


def line(command: str | None, args: str = "") -> str:
    """The shell command that starts it with *args* (already quoted)."""
    from . import plan_usage
    if command is None:
        return plan_usage.claude_command(args)
    words = shlex.split(command)
    if words[0] == DEFAULT:                            # claude with options of your own
        return plan_usage.claude_command(" ".join([*map(shlex.quote, words[1:]), args]).strip())
    at = _command_at(words) or 0
    parts = []
    for w in words[:at]:
        name, _, value = w.partition("=")
        parts.append(f"{name}={shlex.quote(value)}")
    parts.append(shlex.quote(os.path.expanduser(words[at])))
    parts += map(shlex.quote, words[at + 1:])
    if args:
        parts.append(args)
    shell = _shell()
    stay = _STAY if os.path.basename(shell) in ("bash", "zsh") else ""
    return f"{shlex.quote(shell)} -ic {shlex.quote(f'{MARK} ' + ' '.join(parts) + stay)}"


def _shell() -> str:
    return os.environ.get("SHELL") or "/bin/bash"


async def missing(command: str | None) -> bool:
    """Your shell doesn't know the command (a typo). False as well when
    that can't be told: starting it will show."""
    if command is None:
        return False
    from . import proctree
    word = shlex.quote(os.path.expanduser(program(command)))
    out = await proctree.run_argv(
        [_shell(), "-ic", f"type {word} >/dev/null 2>&1 && echo ccpipe-found || echo ccpipe-missing"], 15.0)
    return bool(out) and out.strip().endswith("ccpipe-missing")


def known() -> list[dict[str, object]]:
    """The commands to offer: the saved list, and any a session uses."""
    from . import config, session_meta
    users: dict[str, list[str]] = {c: [] for c in config.load().sessions.harnesses}
    for name, e in sorted(session_meta.load().items()):
        if e.get("harness"):
            users.setdefault(e["harness"], []).append(name)
    return [{"command": c, "sessions": s} for c, s in users.items()]


def remember(command: str | None) -> None:
    """Offer it from now on."""
    from . import config
    if command is None or command in config.load().sessions.harnesses:
        return
    cfg = config.load_for_edit()
    cfg.sessions.harnesses = [*cfg.sessions.harnesses, command][-MAX_KNOWN:]
    config.save(cfg)
