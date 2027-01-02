# Debugging the PTY → WebSocket stream

When a user reports a "gap" in the terminal scrollback — content that
was there appearing to disappear, or text being missing until a page
refresh recovers it — this is the playbook. The framework was added
in May 2026 after the silent-drop bug in `forward_pty_to_ws`; the
tools land the moment a regression hits, so the diagnostic loop
shouldn't be longer than a journal grep.

## The invariant

Every PTY byte that leaves tmux must end up in **exactly one** of two
places in the WS counters:

```
bytes_read_pty == bytes_sent_ws + bytes_lost
```

`bytes_read_pty` is what `pump()` pulled out of the PTY.
`bytes_sent_ws` is what made it across `websocket.send_bytes()`.
`bytes_lost` is what `send_bytes` raised on (with a WARNING in the
journal). The invariant is a hard contract — drift means someone
introduced a code path that bypasses the accounting. The unit test
suite in `backend/tests/test_ws_byte_accounting.py` exists to catch
that the moment it happens.

The user-visible symptom of `bytes_lost > 0` is "content I saw is
gone from xterm scrollback until I refresh". The bytes are still in
tmux's pane (claude wrote them and tmux stored them), so a page
refresh / WS reconnect re-captures them via `capture-pane`. After
the May-2026 fix, a send failure also closes the WS so the auto-
reconnect path runs immediately and the user only sees a momentary
flicker rather than persistent gap.

## First check after a reboot/restart: tmux server defaults

If scrollback is broken *right after a reboot or `systemctl restart`* —
content not accumulating, or duplicated bands on reconnect — check the
tmux server-wide options before anything else:

```bash
tmux show-options -g history-limit          # want 50000, not 2000
tmux show-window-options -g alternate-screen # want off, not on
tmux display-message -p -t <session> '#{history_limit} #{alternate_on}'
```

`alternate-screen on` (the tmux default) sends Claude/Ink output to a
discarded alt buffer instead of the scrollback the browser can drag
through, so it looks like scrollback is dead. These are applied by
`tmux_setup.apply_server_defaults()` at startup; if they show defaults,
that step failed or didn't stick. The journal should show
`tmux server defaults applied` with **no** `error connecting` lines and a
completed `Application startup complete`. Two gotchas historically broke
this (see the `apply_server_defaults()` comments + git history): a
session-less tmux server exits before `-g` options stick (so an anchor
session is created first), and a server-spawning tmux subprocess with
pipe stdio hangs startup (so the anchor call routes stdio to DEVNULL).
To repair a live server without a restart:
`tmux set-option -g history-limit 50000 && tmux set-window-option -g
alternate-screen off` (sticks immediately; only **new** sessions pick up
the history-limit — existing ones keep their creation-time value).

## Step 1 — passive: watch the journal

Every WS handler logs a one-line summary at close:

```
ws closed: session=<name> duration=NNs frames=N bytes_read_pty=N bytes_sent_ws=N bytes_lost=N send_failures=N
```

Stream it while reproducing the symptom:

```bash
journalctl --user -u ccpipe.service -f \
  | grep -E "ws closed|send_bytes\(pty\) failed"
```

You're looking for **either** of these:

- `ws closed: … bytes_lost=N` where `N > 0` — at least one chunk
  failed to land at the client during this connection's lifetime.
- A WARNING line `send_bytes(pty) failed (… bytes lost from this ws…)`
  — the same event in finer detail, with the exception that caused
  it. Always appears immediately before the corresponding close line.

If you see neither while reproducing a "gap", the live forward path
isn't dropping — look at [Step 3](#step-3--regression-the-doctor) and
the [no-loss-but-still-a-gap](#when-the-counters-say-no-loss-but-the-symptom-persists)
section.

## Step 2 — live: query `/api/debug/sessions`

Sometimes you can't wait for a connection to close. The same counters
are available for every open WS via:

```bash
# Log in once, save the cookie jar:
curl -s --cookie-jar /tmp/c.txt -X POST https://<host>/api/auth/login \
     -H 'Content-Type: application/json' \
     -H 'X-Requested-By: ccpipe' \
     -d '{"username":"…","password":"…"}' >/dev/null

# Snapshot:
curl -s -b /tmp/c.txt https://<host>/api/debug/sessions | jq
```

Example response:

```json
{
  "sessions": [
    {
      "session": "ccpipe",
      "duration_s": 142.3,
      "frames_forwarded": 318,
      "bytes_read_pty": 91240,
      "bytes_sent_ws": 91240,
      "bytes_lost": 0,
      "send_failures": 0
    }
  ]
}
```

Refresh the curl while traffic flows; the counters should climb and
the invariant should hold on every snapshot. Drift in `bytes_lost`
between snapshots tells you the *exact* time window the loss
happened. Cross-reference with what was on screen at that moment.

## Step 3 — regression: the doctor

`scripts/scrollback-doctor.py` is the offline regression net. It
doesn't exercise the live WS forward path, but it does pin every
*other* layer — capture-pane, the attach redraw, pyte's replay match
against tmux ground truth. If a "gap" reproduces in real use but
the doctor passes, the issue is in the live forward path (Step 1).

Three modes worth knowing:

```bash
source backend/.venv/bin/activate

# Plain numbered-lines matrix across 32 (rows × cols × line-count) configs.
python scripts/scrollback-doctor.py --matrix

# Comprehensive byte patterns — uses scripts/scrollback-test-generator.sh
# to hammer the session with numbered lines, wrapped lines, full SGR
# coverage (basic + bright + 256-colour + 24-bit), cursor-overwrites,
# erase sequences, UTF-8 + box-drawing, a 2000-line rapid burst, a
# claude-like banner, and edge cases. Each phase has its own
# assertions.
python scripts/scrollback-doctor.py --realistic

# Models a WS reconnect mid-conversation: runs the generator twice in
# the same tmux session and asserts the second capture is a strict
# superset of the first. Catches scrollback-truncation regressions.
python scripts/scrollback-doctor.py --reconnect
```

Add a new phase to the generator (`scripts/scrollback-test-generator.sh`)
+ a corresponding `assert_phase_X` in the doctor whenever you find a
new byte pattern that produces a gap.

The byte-accounting unit suite is a separate net for the forward
path:

```bash
cd backend && pytest tests/test_ws_byte_accounting.py -v
```

Five cases that pin the `read == sent + lost` invariant + the
no-silent-drop contract. If anyone tries to swallow a send exception
again, this is what catches them.

## Reproducer: force a drop

To prove the recovery path end-to-end (and to verify the WARNING
log fires + the client reconnects), induce a brief WS interruption
while traffic is flowing. The simplest way is a one-shot iptables
rule that drops port 8080 for 2 seconds:

```bash
sudo iptables -I INPUT 1 -p tcp --dport 8080 -j DROP
sleep 2
sudo iptables -D INPUT 1
```

During those 2 seconds, claude's PTY output that the pump tries to
forward will hit a stalled WS. The journal should show:

```
WARNING ccpipe.ws: send_bytes(pty) failed (NNN bytes lost from this ws…
INFO    ccpipe.ws: ws closed: session=… bytes_lost=NNN send_failures=1
INFO    uvicorn   : "WebSocket /ws?session=…" [accepted]      ← reconnect
```

The browser should briefly flicker (resetTerminal → capture-pane
replay) and recover the missing bytes from tmux's pane.

## Reading the counters

| State                     | What it means                                             |
| ------------------------- | --------------------------------------------------------- |
| `bytes_lost == 0` everywhere | Live forward path is clean. Any reported gap is elsewhere — see below. |
| `bytes_lost > 0` on close | The fix worked — the user briefly lost content but reconnect recovered it. Investigate *why* the WS stalled (slow client, network blip, nginx timeout). |
| `bytes_read_pty > bytes_sent_ws + bytes_lost` | Accounting drift — bug. The unit suite should have caught this; one of the counter updates was skipped. |
| `frames_forwarded == 0` but `bytes_read_pty > 0` | Every send failed from the first frame. The WS never managed to send anything — usually a client-side bug or an immediate disconnect. |
| `send_failures` high, `bytes_lost / send_failures` small | Many small chunks each lost — typically a slow client that fails one short send at a time rather than a single huge stall. |

## When the counters say "no loss" but the symptom persists

If `bytes_lost == 0` on every connection and a user still reports a
gap, the live forward path is innocent and the bug is downstream.
Order of likelihood:

1. **xterm.js write queue under load.** The client buffers writes
   internally. Under heavy bursts it processes them on microtasks; if
   the page is briefly hidden / throttled, parsing may pause. xterm's
   internal write queue doesn't drop, but if the user is also scrolled
   up, the displayed region may not reflect the latest writes until
   `scrollToBottom` fires. See [`docs/threat-model.md`](threat-model.md)
   for the four xterm scrollback quirks documented in May-2026.

2. **The replay seam.** On a full replay the server sends the pane's
   scrollback, then tmux's attach output erases the client's screen and
   repaints the pane. The replay (`_send_history`) is the **history only**
   (`capture-pane -E -1`) followed by one blank line per client row, so
   all of it is in the client's scrollback before tmux's erase and none
   of it is erased; the screen comes from tmux's own redraw. How it got
   there (2026-11-03):
   - The capture must follow tmux's resize of the window to the new
     client: history reflows on a resize (captured before, a phone
     attaching to a desktop-sized window lost 9 lines). The relay's
     output is held until the replay is sent.
   - Lines that scroll into history between tmux's redraw and the
     capture were in both: the captured history and the held output
     after the redraw (measured: 2-3 per attach at 200 lines/s). tmux's
     history size is read just after the redraw, over the control
     connection (`tmux_control.query`, well under a millisecond; a tmux
     subprocess takes ~5 ms), and again atomically with the capture; the
     rows added in between are dropped from the capture's end, whole
     lines only. The reading waits for the redraw itself (the first held
     output with text in it), not tmux's terminal setup, which comes
     0.3-1 ms earlier: read then, it dropped lines that belonged.
     Left over: one duplicate line on some attaches at very high output
     rates (1000 lines/s), never a lost one.
   - Still open: a phone that resizes the terminal again just after
     connecting (47 → 49 columns, measured) makes tmux redraw the whole
     screen once more, and a line that scrolls while that redraw is
     pending is never sent to the client as a scroll. It's lost from the
     client's scrollback (it stays in tmux's). This predates the replay
     changes.

   Harness: `frontend/test/seam-history-only.mjs` models the seam
   headless; the live measurement prints numbered lines in a pane and
   attaches over and over, checking the client's buffer (debug
   snapshot) around the seam, which is found from the WebSocket frames.

3. **Lifecycle-driven reconnects on focus.** The client kicks the WS
   on focus events if no data was received recently. The threshold is
   in `frontend/src/ws.ts::kickStaleSocket` — raise it if you see
   frequent reconnects (`journalctl … | grep -c "WebSocket.*accepted"`)
   during normal tab-switching.

4. **Compositor / OS pausing the page.** Mobile Safari / Chrome
   suspend WebSocket processing on background tabs. Bytes queue at
   the OS level. When the tab comes forward, they're delivered in
   order — no loss, but a perceptible "catch-up flicker". Not a code
   bug; document for users if it's a recurring complaint.

## Rows cut off with "…" — a width bug or Claude?

Compare the width at each layer before suspecting a resize:

```bash
tmux list-panes -t =<session>: -F '#{pane_width}x#{pane_height} #{pane_tty}'
stty size < /dev/pts/<n>        # the pty Claude itself draws on
tmux capture-pane -p -t =<session>:
```

For a pane attached to a Claude background session, check the background
Claude's own pty too (`readlink /proc/<pid>/fd/0`); the pane only holds
its viewer.

If they all agree, the normal text wraps at that width, and only tables
or code blocks end in "…", nothing is wrong with the size: it's Claude
Code's sideways scrolling (2.1.354 and later, fullscreen mode only). It
lays the table out wider than the pane, crops it, and scrolls it on a
sideways mouse wheel (SGR buttons 66 and 67). ccpipe's touch handler
(`frontend/src/terminal.ts`, `sgrWheel`) only sends 64 and 65, up and
down. `CLAUDE_CODE_HORIZONTAL_SCROLL=0` turns it off; see
[Using a session → Wide tables and code blocks](guide/terminal.md#wide-tables-and-code-blocks).

It doesn't show up in a test Claude with default settings: set
`"tui": "fullscreen"` to reproduce it (measured on 2.1.358, 2027-01-02).

## "It looks crashed" — is it the server or the client?

When the app looks dead (frozen terminal, stuck on "reconnecting"), check
the server first; it is usually fine:

```bash
systemctl --user status ccpipe          # running? since when?
curl -s -o /dev/null -w '%{http_code}\n' -H 'Host: <your-host>' \
     http://localhost:8080/api/health   # 200 = the app answers
```

Then read the connection timeline around the time it happened:

```bash
journalctl --user -u ccpipe --since "<time>" -o short-iso \
  | grep -E '"GET / HTTP|WebSocket /ws|ws closed:'
```

A stretch with **no `WebSocket /ws … [accepted]` lines at all** until the
user's manual reload (`"GET / HTTP`) means the client wasn't reaching the
server — not a server fault. The classic cause is a phone switching
between Wi-Fi and mobile data: a new connection attempt is dialled on the
network that's going away, its packets are black-holed, and the browser
leaves it "connecting" for minutes. The client now handles this
(`frontend/src/ws.ts`): a dial still CONNECTING after 10 s is abandoned and
retried with the normal backoff (capped at 8 s), and resume / `online`
events replace a dial that has been stuck for more than 3 s. If a user
still sees it, confirm they are on the current build (Settings → About
shows the build id; pages update themselves after a deploy, and the About
button reloads by hand).

Short-lived connections closing with `close_code=1005` throughout the day
are normal on a phone — app switches, screen locks and session changes all
close the socket. A client that disappears *during* the attach handshake
is logged at debug level only (it is routine on network handoffs).

## Where to look in code

| Symptom                                      | Start reading at                                         |
| -------------------------------------------- | -------------------------------------------------------- |
| Loss visible in `bytes_lost`                 | `backend/ccpipe/ws.py::forward_pty_to_ws`                |
| Accounting drift / unit-test failure         | `backend/ccpipe/ws.py::WsCounters` + `tests/test_ws_byte_accounting.py` |
| capture-pane returns wrong content           | `backend/ccpipe/ws.py::_capture_session_history`         |
| Wrong content after reconnect (`--reconnect` fails) | `backend/ccpipe/ws.py::_TerminalConnection.run` (hello → relay start, output held → `_send_history` → stream_ready → `_release_pty`) |
| Lines missing or doubled at the history/screen seam | `backend/ccpipe/ws.py::_send_history` + `frontend/test/seam-history-only.mjs` |
| xterm shows stale buffer after reconnect     | `frontend/src/main.ts::onHello` (`resetTerminal` + `bottomOnNextOutput`) |
| Doctor `--realistic` fails on a specific phase | `scripts/scrollback-doctor.py::assert_phase_*` + the matching block in `scripts/scrollback-test-generator.sh` |
| Frequent reconnects on focus                 | `frontend/src/ws.ts::kickStaleSocket` (idle-threshold heuristic) |

## Adding new test coverage

When a new failure mode is identified, the protocol is:

1. **Reproduce it** with `--realistic` or a new doctor phase.
2. **Add a phase** to `scripts/scrollback-test-generator.sh` that
   emits the byte pattern.
3. **Add an `assert_phase_X`** to the doctor with the structural
   property that should hold (content present, attributes preserved,
   order maintained, etc.).
4. **Re-run** — the doctor should fail at the new assertion. *Then*
   fix the code, and verify the doctor goes green again.

For pump / forward bugs that aren't byte-pattern-shaped (e.g., a new
silent-drop branch), add a case to
`backend/tests/test_ws_byte_accounting.py` that drives the `WsCounters`
contract through the failure path you found.
