# Sessions

[← Documentation](../README.md)

- [The session list](#the-session-list)
- [Stopped sessions come back](#stopped-sessions-come-back)
- [Keeping a session awake](#keeping-a-session-awake)
- [Starting a session](#starting-a-session)
- [Another model or start command](#another-model-or-start-command)
- [Scratch space](#scratch-space)
- [Tiles: several sessions on one screen](#tiles)
- [tmux controls](#tmux-controls)

## The session list

The landing page lists every session, running or stopped. The header
shows whether the server is online, the round-trip time, and a summary
such as *8 running · 1 working · 1 with a task · 3 stopped*. Below it
are the machine's CPU and memory, each with ten minutes of history, its
free disk space, and how much of your Claude plan you've used (see
[Status](status.md)).

<p align="center">
  <img src="../screenshots/Desktop-Sessions.png" width="720" alt="The session list on a desktop, as a detailed table: each running session with its state, Claude's task, directory, last activity, CPU, memory and disk bars, last opened and created times, and below it the stopped sessions, each saying whether it resumes its conversation or as a shell">
</p>

Each session shows:

- **What Claude is working on:** the task Claude Code puts in the pane
  title.
- **Its state:** **working** while Claude is on a turn, **task running**
  while a background shell task runs (**MCP task running** for an MCP tool
  Claude moved to the background), idle otherwise, and **open** while
  a terminal is attached somewhere.
- **Whether it needs you:** **has a question** or **needs permission**
  (a red dot, with the question) while Claude waits for you, and
  **finished** (a green ring, with the end of the reply) when Claude
  finished while no one was looking. These go to the top when the list
  is sorted. See [When Claude needs you](notifications.md).
- **Its directory and resources:** CPU, memory, project size and
  [scratch space](#scratch-space).
  - CPU reads like `top`: 100% is one core busy, so a session using three
    cores shows 300%.
  - It covers Claude and everything it started, including short commands
    that finished between two readings, averaged over about 15 seconds.
- **When it was last active,** last opened and first created.
- **A pin** if it's sticky, and how many windows it has.
- **auto-stop in 1h 57m** when it's idle and will be stopped (see below).

Filter by name, task or directory (`/` jumps to the filter box). Sort by
recent activity, last opened, newest, name, CPU, memory, disk or scratch
space. Pick a
compact list, a detailed table, or a grid of live screen previews. Each
session's `⋮` menu opens, renames, stops or forgets it, or makes it
sticky. Settings → Display → *status & graphs* turns the system panel
and the per-session figures off on that device.

<p align="center">
  <img src="../screenshots/Desktop-Sessions-Grid.png" width="720" alt="The session list as a grid: each card shows a live preview of the session's screen above its directory, state, CPU, memory, disk and times">
</p>

### How ccpipe knows Claude is working

ccpipe reads Claude Code's own status file
(`~/.claude/sessions/<pid>.json`: busy, idle, or idle with a background
shell task) rather than guessing from the screen. A long tool call that
prints nothing for minutes still counts as working.

A pane that only shows a Claude background session (`claude attach
<job>`) counts as that session: its status, CPU, memory, history and
idle time are the background Claude's, not the viewer's. It stays that
way when you go to Claude's agent list (the left arrow) and open an agent
from there: the session keeps the one it was opened on, and one that is
only on screen counts towards its status but is never stopped with it.

Stopping such a session (by hand, or when it has sat idle) also stops
the background Claude, with Claude's own `claude stop <job>`; closing
the pane alone would leave it running out of sight. Opening the session
again attaches to the same background session, which starts it again. If
Claude can't stop it, ccpipe leaves the session running and says so.

## Stopped sessions come back

A session that isn't running stays on the list under **stopped**. That
happens after a reboot, after an idle stop, or after you stop it from its
menu. Tap it and it comes back: same name, same directory, and
`claude --resume` on the conversation it was on. A session that never ran
Claude (a shell you started over ssh, say) resumes as a shell in its
directory instead. *Forget* removes a session for good.

Under Settings → Sessions:

- **Start at boot.** After a reboot, only the most recently used few
  start by themselves: 5 sticky sessions and 0 others by default. The rest
  wait until you open them. Restarting ccpipe (a deploy, say) starts
  nothing and leaves stopped sessions stopped.
- **Idle stop.** Sessions that sit idle are stopped to free their memory,
  after 1 day for sticky sessions and 2 hours for others (0 = never).
  Idle is deliberately hard to reach. A session counts as in use while
  any of these holds:
  - a terminal is attached;
  - its pane shows output;
  - Claude is working, or has a background task or tool command running;
  - anything else runs in its shell;
  - it uses CPU;
  - a question or permission prompt is waiting.

  Only sessions running Claude are ever stopped, and every stop is logged.

Two edge cases:

- **The directory is gone.** Opening the session says so and leaves its
  record alone. It never quietly starts a fresh Claude in `$HOME`.
- **A terminal has the session open.** Stopping or forgetting it sends
  that terminal back to the list with a note ("weather-api was stopped")
  rather than reconnecting.

<p align="center">
  <img src="../screenshots/Desktop-Sessions-Settings.png" width="380" alt="Settings → Sessions: how many sticky and other sessions start at boot, and how long each kind may sit idle before it's stopped">
</p>

The details are in
[Configuration → Remembered, stopped and sticky sessions](../configuration.md#remembered-stopped-and-sticky-sessions).

## Keeping a session awake

**keep awake** in a session's **⋮** menu exempts it from everything
ccpipe does by itself:

- it is never stopped for being idle, whatever the idle limits say;
- it isn't restarted for a Claude Code update (the **update** badge still
  shows, and you can restart it from the menu);
- its project isn't archived by the nightly pass;
- it starts at boot, on top of the number set for sticky and other
  sessions.

It gets an **awake** badge. You can still stop or archive it yourself;
after you stop it by hand it stays stopped at the next boot. **let it
sleep** ends it, and the idle time counts from that moment.

*Sticky* is milder: a sticky session has a longer idle limit and is
earlier in line at boot.

## Leaving a session to work in the background

When one session is busy with something long and you want to get on with
another, open its **⋮** menu and choose **run in background**. It keeps
working, and gives way to everything else:

- **Processor.** When other work wants the processor it gets a small
  share (about a sixth of a normal session's, measured with both flat
  out). When nothing else does, it runs at full speed.
- **Memory.** It can only grow into memory that is spare. About 15% of
  the machine's memory is kept free for the other sessions. If that runs
  short, the background session is held back and partly moved to swap,
  and its badge reads **background · held**. That makes it slower; it is
  never stopped for it.
- **If the machine runs out of memory anyway**, the background session's
  processes are the first the system ends, not the session you're in.

**run normally** in the same menu puts it back. The choice stays with the
session through a stop and a resume, and applies to everything the
session starts, in every pane, and to a Claude background session
the pane is attached to.

It needs Linux with systemd and tmux 3.4 or newer (each pane then runs in
its own systemd scope). Elsewhere the menu doesn't show the item.

## Archiving a project you're not using

With an archive directory set up on the server, a stopped session's
**⋮** menu has **archive project**. It opens a dialog that looks at the
folder and then either offers to archive it, saying what will move and
where to, or lists what has to be dealt with first, each with the
command to run. Its files, and Claude's
conversations for it, move to the archive (another disk or a share),
are checked there, and only then are removed from this machine. The row
then reads **archived**, with the space it freed.

Open the session as usual to get it back: the row shows the restore's
progress and the session opens when it is done. **restore project** in
the menu brings the files back without opening it.

Settings → Sessions can do the archiving by itself for projects unused
for a number of days, and lists every project folder with a reason
where one can't be archived (something is running in it, a container
uses it, another git checkout depends on it). The details are in
[Configuration → Archiving projects](../configuration.md#archiving-projects).

## Keeping Claude Code up to date

Updating Claude Code replaces the program, but a Claude that is already
running stays on the old version until it is restarted. A session that
is behind shows an **update** badge (hover for the two versions), and
its **⋮** menu gets **restart on <version>**: the session restarts on the
same conversation.

A restart is refused, with the reason, unless nothing can be lost:
Claude says it is idle (not working, not waiting for an answer, no
background task), nothing else is running in the session, and it has a
single pane and a single Claude.

**Settings → Sessions → Keep Claude Code up to date** does the same by
itself, one session at a time, once a session has been idle like that
for 10 minutes with no terminal open on it. It is off by default,
because one thing can't be seen from outside: a wake-up or loop an idle
Claude has scheduled for later, which a restart would drop.

A pane attached to a Claude background session is restarted by Claude
itself (`claude respawn <job>`) and attached again; that needs Claude's
own record of the session to show nothing in flight.

## Starting a session

**+ new** opens a panel. Pick a working directory (type it or
**browse…**) and a session name, which is filled in from the directory.

If Claude has conversations from that directory, they're listed by their
first prompt and age. Tap one to resume it, or leave none selected to
start fresh. The ↓ beside each one downloads that conversation as
Markdown.

<p align="center">
  <img src="../screenshots/Mobile-CreateSession.jpg" width="220" alt="The new session panel: a working directory with a browse button, three earlier Claude conversations from that directory to resume, each with its first prompt, age and a download button, and the session name">
</p>

## Another model or start command

A session starts with `claude` unless you choose something else: under
**start with** when you create it, or with **start command…** in its
**⋮** menu later. ccpipe remembers the command with the session and uses
it every time the session starts: when you open it after a stop, at boot
and after an update. The session list shows it as a badge.

It is meant for commands that run Claude Code on another model, such as
a function in your `~/.bashrc`:

```bash
qwen4() { ANTHROPIC_BASE_URL=http://my-server:8080 claude --model qwen4 "$@"; }
```

- **Pass the arguments on** (`"$@"`). ccpipe adds `--resume
  <conversation>` or `--continue` when it opens the session again.
- **Functions, aliases, scripts and programs** all work: the command runs
  in your interactive shell. `claude` with options of your own
  (`claude --model opus`) works too.
- **One command only.** Put anything longer in a function or a script.
  ccpipe refuses a command your shell doesn't know.
- **Changing it** doesn't touch the running Claude. It applies the next
  time the session starts.
- **Another program altogether** (not Claude Code) can be started this
  way, but ccpipe can't tell whether it is working. It is started without
  arguments and never stopped for being idle.

**no start command** is a warning. The session runs on another model
service, but was started by hand, so ccpipe doesn't know with what. It
would come back as plain `claude`, so ccpipe won't stop or restart it by
itself. Save its command to clear the warning.

## Scratch space

Claude keeps temporary files outside your project: scripts, downloads,
builds, the output of background tasks. **Scratch** in the session list
is how much disk they take for that session's project. On a narrow
screen it shows from 100 MB up.

Settings → Sessions → *scratch space* lists every project, including
those without a session, with its biggest folders. *Conversations that no
longer exist* are left-overs whose project can't be told any more, and
*other temporary files* is what other programs left in your own temp
directory.

It is measured every 15 minutes while the list is open.

### Cleaning it up

*Clean up scratch…* in a session's **⋮** menu (from 50 MB), or the button
beside a project in Settings. What you get depends on who can judge:

- **Claude is running in the project.** Only it knows what it still needs,
  so ccpipe removes nothing. It puts a request in the session's prompt
  box: list what could go, with sizes, and wait for your OK. Read it,
  change it if you like, and send it. Nothing is deleted until you agree.
- **Nothing is running there.** You get a list of folders to pick from.
  A folder can't be picked while something uses it (a program, a
  container, a timer), or if anything in it changed in the last 24 hours.
  Folders with something to know, such as a git checkout inside or a
  session that resumes that conversation, aren't picked for you.
- **Other temporary files** are grouped by what made them, and only those
  untouched for a week are listed. Tools a project runs can leave
  gigabytes here. If Claude is running in that project, they are left to
  it, and the request above names them.

**Move to trash** keeps them for 7 days, listed at the bottom of *scratch
space* with **restore** and **delete now**. The disk space comes back when
they are deleted. **Delete now** skips the trash.

## Tiles

On an iPad or a desktop, the toolbar **tiles** button adds other sessions
beside or below the terminal you're in, so you can keep an eye on several
at once. Drag the dividers to resize, or pick a preset: side by side,
grid, main + stack, stacked.

- **Watching or live.** Each tile starts out **watching**: a read-only
  view that never resizes the session, so watching a session doesn't
  reflow it on your other devices. Click into a tile and start typing (or
  tap its *watching* label) and it goes **live**. Your keys, the prompt
  box and the tmux controls then act on that session.
- **New output** lights up a tile's header. **⤢** gives it the whole
  screen for a moment, and **↗** makes it the main session.
- **Remembered per session,** on the server: open the same session on
  another device and its tiles come back. On a phone the screen is too
  narrow, so the terminal stays full screen and the tiles wait for a
  bigger screen.

<p align="center">
  <img src="../screenshots/Desktop-Tiles.png" width="720" alt="Four sessions on one screen: the main session with a git log and a split pane, a live tile showing a test run, and two watching tiles showing a web server's log and a system monitor">
</p>
<p align="center">
  <img src="../screenshots/Desktop-Tiles-Menu.png" width="440" alt="The tiles menu: add another session beside or below the focused tile, or arrange the tiles side by side, as a grid, main + stack, or stacked">
</p>

## tmux controls

The toolbar **tmux** button opens a slim row of tmux controls for the
focused session:

- **Windows:** tabs (click to switch), new, rename and close.
- **Panes:** split side by side or top/bottom, next pane, zoom, close.
- **Copy mode** with page up and page down.
- **C-b**, the prefix key, for anything else.

Each button runs a fixed tmux command on the server, so nothing you type
there reaches tmux's command line. Hover over any toolbar icon, or press
and hold it on a touch screen, to see what it does.

<p align="center">
  <img src="../screenshots/Desktop-Tmux-Controls.png" width="560" alt="The tmux controls row: window tabs, new / rename / close window, pane split and zoom buttons, copy mode, and the C-b prefix key, with a tooltip explaining the split button; below, a window split into two panes">
</p>
