// Settings sections for the session lifecycle and the status graphs.
//
// - "status & graphs" (Display tab): per device (localStorage, sysviz.ts) —
//   the landing-page system panel, the session-bar status, per-session RAM
//   and disk, and how often they refresh. Applied immediately.
// - "sessions" (Sessions tab): server-side (/api/session-config,
//   lifecycle.py) — how many of the most recent sticky / other sessions
//   start at boot, and after how long completely idle each kind is stopped.

import { apiJson } from "./api";
import { openArchiveDialog, problemCards, type ArchiveProblem } from "./archive-dialog";
import { h } from "./dom";
import { deviceClass } from "./mobile";
import { openLooseDialog, openScratchDialog } from "./scratch-dialog";
import { STATS_INTERVALS, fmtBytes, loadStatsPrefs, saveStatsPrefs, type StatsPrefs } from "./sysviz";

interface SessionsConfig {
  boot_sticky: number;
  boot_other: number;
  idle_stop_sticky_min: number;
  idle_stop_other_min: number;
  /** Absent from an older backend. */
  auto_update?: boolean;
  archive_sticky_days?: number;
  archive_other_days?: number;
  archive_folders?: boolean;
  archive_hour?: number;
}

interface ArchiveJob { kind: string; phase: string; pct: number | null; error: string | null;
  finished: number | null; problems?: ArchiveProblem[] }
interface ArchiveState { state: string | null; at?: number; by?: string; bytes?: number | null;
  files?: number | null; freed?: number | null; job?: ArchiveJob | null }
interface ArchiveItem {
  path: string;
  name: string;
  sessions: string[];
  sticky: boolean;
  running: boolean;
  last_used: number | null;
  size: number | null;
  files: number | null;
  /** When a file in it was last read or changed. */
  newest: number | null;
  /** The check of its files is done (until then only the quick reasons are known). */
  checked: boolean;
  archive: ArchiveState | null;
  /** What stands in the way. */
  problems: ArchiveProblem[];
  /** What archiving it would cost: it can be done by hand, once seen. */
  notes?: ArchiveProblem[];
  auto_days: number;
  due: boolean;
}
interface ArchiveDestination { ok: boolean; state: string; dir: string | null; text: string; fix: string }
interface ArchiveEvent { at: number; name: string; path: string; kind: string; by: string; ok: boolean;
  error: string | null; seconds: number; files?: number; bytes?: number; archive_bytes?: number;
  convo_bytes?: number; freed?: number | null }
interface ArchiveOverview { available: boolean; configured: boolean; destination: ArchiveDestination;
  keep_days: number; items: ArchiveItem[]; recent: ArchiveEvent[] }
interface ScratchPlace { path: string; kind: string; owner: string | null; bytes: number; newest: number | null }
interface ScratchProject { project: string; path: string | null; name: string | null; sessions: string[];
  bytes: number; newest: number | null; places: ScratchPlace[]; ask?: string | null }
interface ScratchOverview { measured_at: number | null; total: number; projects: ScratchProject[];
  loose: Array<{ path: string; bytes: number }>;
  trash?: Array<{ id: string; label: string; at: number; until: number; bytes: number | null; deleting: boolean }> }
interface GitInfo { head: string | null; branch: string | null; uncommitted: boolean;
  remotes: Record<string, string>; last_commit: string | null }
interface ArchiveDetails {
  path: string;
  sessions: Array<{ name: string; sticky: boolean; running: boolean; last_used: number | null }>;
  destination: ArchiveDestination;
  history: ArchiveEvent[];
  project?: { files: number | null; bytes: number | null; newest: number | null;
    biggest: Array<[string, number]>; problems: ArchiveProblem[]; notes?: ArchiveProblem[]; git: GitInfo | null;
    conversations: { count: number; bytes: number } };
  archived?: { state: string; at: number; by: string; host: string; files: number; folders: number;
    links: number; bytes: number; freed: number | null; left_behind?: number | null; where: string;
    project_file: string; project_bytes: number; sha256: string;
    conversations: { bytes: number; plain_bytes: number | null; count: number } | null;
    archive_bytes: number; top: string[]; git: GitInfo | null;
    tools: { tar?: string; zstd?: string; level?: number } | null; restore_needs: number; free_here: number };
}

/** "today", "3 days ago", "5 weeks ago", "7 months ago". */
function since(unix: number | null | undefined): string {
  if (!unix) return "";
  const days = Math.floor((Date.now() / 1000 - unix) / 86400);
  if (days <= 0) return "today";
  if (days === 1) return "yesterday";
  if (days < 21) return `${days} days ago`;
  if (days < 90) return `${Math.round(days / 7)} weeks ago`;
  return `${Math.round(days / 30)} months ago`;
}

function when(unix: number | null | undefined): string {
  return unix ? new Date(unix * 1000).toLocaleString(undefined,
    { day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit" }) : "";
}

function took(seconds: number): string {
  return seconds < 90 ? `${seconds} s` : `${Math.floor(seconds / 60)} min ${seconds % 60} s`;
}

const ARCHIVE_DAYS: Array<[string, string]> = [["0", "never"], ["14", "2 weeks"], ["30", "30 days"],
  ["60", "60 days"], ["90", "90 days"], ["180", "6 months"], ["365", "1 year"]];


function section(title: string): { sec: HTMLElement; rows: HTMLElement } {
  const sec = h("section", "modal__section");
  sec.append(h("h3", "modal__section-title", title));
  const rows = h("div", "modal__rows");
  sec.append(rows);
  return { sec, rows };
}

function row(label: string, hint: string, control: HTMLElement): HTMLLabelElement {
  const r = h("label", "row");
  const l = h("span", "row__label", label);
  if (hint) l.append(h("span", "row__hint", hint));
  r.append(l, control);
  return r;
}

function checkbox(checked: boolean): HTMLInputElement {
  const c = h("input", "checkbox");
  c.type = "checkbox";
  c.checked = checked;
  return c;
}

function select(options: Array<[string, string]>, value: string): HTMLSelectElement {
  const s = h("select", "select");
  for (const [v, label] of options) {
    const o = h("option", undefined, label);
    o.value = v;
    s.append(o);
  }
  if (!options.some(([v]) => v === value)) {
    const o = h("option", undefined, value);
    o.value = value;
    s.append(o);
  }
  s.value = value;
  return s;
}

const fmtMinutes = (m: number): string => {
  if (m <= 0) return "never";
  if (m < 60) return `${m} min`;
  if (m < 24 * 60) return `${m / 60} h`.replace(".5 h", "½ h");
  return `${m / (24 * 60)} day${m === 1440 ? "" : "s"}`;
};

export function buildStatsSection(): HTMLElement {
  const { sec, rows } = section("status & graphs");
  const p = loadStatsPrefs();
  const landing = checkbox(p.landing);
  const bar = checkbox(p.sessionBar);
  const per = checkbox(p.perSession);
  const plan = checkbox(p.plan);
  const every = select(STATS_INTERVALS.map((s) => [String(s), `${s} s`]), String(p.interval));
  const only = `this ${deviceClass()} only`;
  rows.append(
    row("System panel on the landing page", `${only} · CPU, memory and disk graphs`, landing),
    row("Status in a session's top bar", `${only} · beside the ping; tap it for details`, bar),
    row("Memory & disk per session", `${only} · on the landing page`, per),
    row("Claude plan usage", `${only} · how much of your subscription's limits is used, `
      + "and each session's context fill", plan),
    row("Refresh every", "", every),
  );
  const save = (): void => {
    const next: StatsPrefs = {
      landing: landing.checked, sessionBar: bar.checked, perSession: per.checked, plan: plan.checked,
      interval: parseInt(every.value, 10) || 5,
    };
    saveStatsPrefs(next);
  };
  for (const c of [landing, bar, per, plan, every]) c.addEventListener("change", save);
  return sec;
}

export function buildSessionsSection(): HTMLElement {
  const { sec, rows } = section("sessions");
  const intro = h("p", "modal__note",
    "Every session is remembered. A stopped one is listed on the landing page and resumes "
    + "— same directory, same Claude conversation — when you open it.");
  rows.before(intro);

  const num = (): HTMLInputElement => {
    const i = h("input", "input");
    i.type = "number";
    i.min = "0";
    i.max = "32";
    i.step = "1";
    i.inputMode = "numeric";
    return i;
  };
  const bootSticky = num();
  const bootOther = num();
  const stickyIdle = select([["0", "never"], ["60", "1 h"], ["120", "2 h"], ["240", "4 h"], ["480", "8 h"],
    ["720", "12 h"], ["1440", "1 day"], ["2880", "2 days"], ["10080", "7 days"]], "1440");
  const otherIdle = select([["0", "never"], ["15", "15 min"], ["30", "30 min"], ["60", "1 h"], ["120", "2 h"],
    ["240", "4 h"], ["480", "8 h"], ["1440", "1 day"]], "120");
  const autoUpdate = checkbox(false);
  const archSticky = select(ARCHIVE_DAYS, "0");
  const archOther = select(ARCHIVE_DAYS, "0");
  const archFolders = checkbox(false);
  const archHour = select(Array.from({ length: 24 }, (_, i): [string, string] =>
    [String(i), `${String(i).padStart(2, "0")}:00`]), "2");
  rows.append(
    row("Start at boot · sticky", "the most recently used sticky sessions; the rest resume when opened", bootSticky),
    row("Start at boot · other", "the most recently used non-sticky sessions", bootOther),
    row("Stop sticky sessions idle for", "", stickyIdle),
    row("Stop other sessions idle for", "", otherIdle),
    row("Keep Claude Code up to date",
      "restart an idle session whose Claude is older than the installed version, on the same conversation",
      autoUpdate),
    row("Archive sticky projects unused for", "moved to the archive directory; restored when the session is opened",
      archSticky),
    row("Archive other projects unused for", "", archOther),
    row("Archive folders without a session too", "the other folders next to your projects, by when a file in "
      + "them was last read or changed", archFolders),
    row("Archive at", "the server's clock; one project at a time", archHour),
  );
  sec.append(h("p", "modal__note",
    "Idle means completely idle: no terminal attached, no output or input, Claude not working, "
    + "no command or background task running, no CPU use, and no question waiting for you. "
    + "Anything running keeps the session running."));
  sec.append(h("p", "modal__note",
    "An update restart waits until Claude has been idle for 10 minutes with nothing running, no terminal "
    + "open on it and a single pane. It can't see a wake-up or loop Claude has scheduled for later: "
    + "that would be lost. A session that is behind shows \u201cupdate\u201d in the list either way, "
    + "and its menu can restart it."));

  const actions = h("div", "modal__row-actions");
  const status = h("span", "modal__status");
  const saveBtn = h("button", "btn btn--primary", "Save sessions");
  saveBtn.type = "button";
  // Not until the current values are in: saving the empty inputs would set
  // both boot counts to 0 and the idle limits to the menus' defaults.
  saveBtn.disabled = true;
  let loaded = false;
  actions.append(status, saveBtn);
  sec.append(actions);

  const setStatus = (msg: string, error = false): void => {
    status.textContent = msg;
    status.classList.toggle("modal__status--error", error);
  };
  const fill = (cfg: SessionsConfig): void => {
    bootSticky.value = String(cfg.boot_sticky);
    bootOther.value = String(cfg.boot_other);
    autoUpdate.checked = cfg.auto_update === true;
    const setDays = (sel: HTMLSelectElement, days: number | undefined): void => {
      const v = String(days ?? 0);
      if (![...sel.options].some((o) => o.value === v)) {
        const o = h("option", undefined, `${v} days`);
        o.value = v;
        sel.append(o);
      }
      sel.value = v;
    };
    setDays(archSticky, cfg.archive_sticky_days);
    setDays(archOther, cfg.archive_other_days);
    archFolders.checked = cfg.archive_folders === true;
    archHour.value = String(cfg.archive_hour ?? 2);
    const setSel = (s: HTMLSelectElement, minutes: number): void => {
      const v = String(minutes);
      if (![...s.options].some((o) => o.value === v)) {
        const o = h("option", undefined, fmtMinutes(minutes));
        o.value = v;
        s.append(o);
      }
      s.value = v;
    };
    setSel(stickyIdle, cfg.idle_stop_sticky_min);
    setSel(otherIdle, cfg.idle_stop_other_min);
  };
  setStatus("loading…");
  void apiJson<SessionsConfig>("/api/session-config").then((cfg) => {
    fill(cfg);
    loaded = true;
    saveBtn.disabled = false;
    setStatus("");
  }).catch((err) => setStatus(`failed to load: ${(err as Error).message}`, true));

  saveBtn.addEventListener("click", async () => {
    if (!loaded) return;
    const clamp = (v: string): number => Math.max(0, Math.min(32, parseInt(v, 10) || 0));
    setStatus("saving…");
    saveBtn.disabled = true;
    try {
      const next = await apiJson<SessionsConfig>("/api/session-config", {
        method: "POST",
        body: JSON.stringify({
          boot_sticky: clamp(bootSticky.value),
          boot_other: clamp(bootOther.value),
          idle_stop_sticky_min: parseInt(stickyIdle.value, 10) || 0,
          idle_stop_other_min: parseInt(otherIdle.value, 10) || 0,
          auto_update: autoUpdate.checked,
          archive_sticky_days: parseInt(archSticky.value, 10) || 0,
          archive_other_days: parseInt(archOther.value, 10) || 0,
          archive_folders: archFolders.checked,
          archive_hour: parseInt(archHour.value, 10) || 0,
        }),
      });
      fill(next);
      setStatus("saved");
      setTimeout(() => setStatus(""), 1500);
    } catch (err) {
      setStatus(`save failed: ${(err as Error).message}`, true);
    } finally {
      saveBtn.disabled = false;
    }
  });
  return sec;
}


// "archive" (Sessions tab): where archives go and whether that is ready,
// then every project folder: what is in it, when it was last used, whether
// it is archived, and if it can't be, every reason with what to do about
// it. "details" opens the full picture of one folder; "recently" lists
// what was done, by hand and by the nightly pass.
export function buildArchiveSection(): HTMLElement {
  const { sec, rows } = section("archive");
  const dest = h("div", "arch__dest");
  const summary = h("p", "modal__note");
  const list = h("div", "arch");
  const recentBox = h("div", "arch__recent");
  rows.replaceWith(dest, summary, list, recentBox);
  const status = h("p", "modal__status");
  sec.append(status);
  let timer: number | null = null;
  const open = new Set<string>();            // folders whose details are shown
  const details = new Map<string, ArchiveDetails>();

  const say = (msg: string, error = false): void => {
    status.textContent = msg;
    status.classList.toggle("modal__status--error", error);
  };

  const act = async (what: string, it: ArchiveItem): Promise<void> => {
    say("");
    try {
      await apiJson(`/api/archive/${what}`, { method: "POST", body: JSON.stringify({ path: it.path }) });
      details.delete(it.path);
    } catch (err) {
      say(`${it.name} was not ${what === "restore" ? "restored" : what === "cancel" ? "cancelled" : "archived"}. `
        + (err as Error).message, true);
    }
    void refresh();
  };

  const line = (cls: string, label: string, value: string | HTMLElement): HTMLElement => {
    const r = h("div", cls);
    r.append(h("span", "arch__k", label));
    if (typeof value === "string") r.append(h("span", "arch__v", value));
    else r.append(value);
    return r;
  };

  const gitText = (g: GitInfo | null): string => {
    if (!g || !g.head) return "not a git repository";
    const remotes = Object.values(g.remotes ?? {});
    return [`${g.branch ?? "?"} at ${g.head.slice(0, 10)}`,
      g.uncommitted ? "with uncommitted changes" : "nothing uncommitted",
      g.last_commit ? `last commit ${g.last_commit.slice(0, 10)}` : "",
      remotes.length ? `remote ${remotes[0]}` : "no remote: this is the only copy of its history"]
      .filter(Boolean).join(" \u00b7 ");
  };

  const eventText = (e: ArchiveEvent, withName: boolean): string => {
    const who = e.by === "auto" ? "nightly pass" : "by hand";
    const what = e.kind === "archive" ? "archived" : "restored";
    const name = withName ? `${e.name}: ` : "";
    if (!e.ok) return `${when(e.at)} \u00b7 ${name}not ${what} (${who}). ${e.error ?? ""}`;
    const sizes = e.kind === "archive"
      ? `${fmtBytes(e.bytes ?? null)} in ${e.files ?? "?"} files`
        + (e.convo_bytes ? ` + ${fmtBytes(e.convo_bytes)} of conversations` : "")
        + ` \u2192 ${fmtBytes(e.archive_bytes ?? null)}`
        + (e.freed ? `, ${fmtBytes(e.freed)} freed here` : "")
      : `${fmtBytes(e.bytes ?? null)} in ${e.files ?? "?"} files back`;
    return `${when(e.at)} \u00b7 ${name}${what} (${who}): ${sizes}, in ${took(e.seconds)}`;
  };

  const detailsPanel = (it: ArchiveItem): HTMLElement => {
    const box = h("div", "arch__details");
    const d = details.get(it.path);
    if (!d) {
      box.append(h("div", "arch__meta", "looking\u2026"));
      return box;
    }
    box.append(line("arch__line", "folder", d.path));
    box.append(line("arch__line", "sessions", d.sessions.length
      ? d.sessions.map((x) => `${x.name}${x.sticky ? " (sticky)" : ""}: ${x.running ? "running"
        : `stopped, last used ${since(x.last_used) || "unknown"}`}`).join("; ")
      : "none: a folder next to your projects"));
    const a = d.archived;
    if (a) {
      const ratio = a.bytes ? Math.round(100 * a.project_bytes / a.bytes) : null;
      box.append(
        line("arch__line", "archived", `${when(a.at)} ${a.by === "auto" ? "by the nightly pass" : "by hand"}`
          + (a.state !== "archived" ? ` (state: ${a.state})` : "")),
        line("arch__line", "contents", `${a.files} files, ${a.folders} folders, ${a.links} links; `
          + `${fmtBytes(a.bytes)} before` + (a.freed ? `; ${fmtBytes(a.freed)} freed on this disk` : "")),
        line("arch__line", "archive", `${a.where}/${a.project_file}: ${fmtBytes(a.project_bytes)}`
          + (ratio !== null ? ` (${ratio}% of the original)` : "")),
        line("arch__line", "conversations", a.conversations
          ? `${fmtBytes(a.conversations.plain_bytes)} of Claude's transcripts, archived next to it `
            + `(${fmtBytes(a.conversations.bytes)})`
          : "none were found for it"),
        line("arch__line", "sha-256", a.sha256),
        line("arch__line", "git", gitText(a.git)),
        line("arch__line", "to restore", `needs about ${fmtBytes(a.restore_needs)} here; `
          + `${fmtBytes(a.free_here)} is free` + (a.free_here < a.restore_needs ? " \u2014 not enough yet" : "")),
        line("arch__line", "was in it", a.top.join(", ")),
      );
      if (a.left_behind) {
        box.append(line("arch__line", "note", `${a.left_behind} entries could not be removed and are still here`));
      }
      if (!d.destination.ok) {
        box.append(problemCards([{ code: "destination",
          text: `Its archive can't be reached right now. ${d.destination.text}`, fix: d.destination.fix }]));
      }
    } else if (d.project) {
      const p = d.project;
      box.append(
        line("arch__line", "contents", `${fmtBytes(p.bytes)} in ${p.files ?? "?"} files`
          + (p.biggest.length ? `; mostly ${p.biggest.slice(0, 4).map(([n, b]) => `${n} (${fmtBytes(b)})`).join(", ")}` : "")),
        line("arch__line", "last touched", p.newest ? `a file in it was read or changed ${since(p.newest)} (${when(p.newest)})` : "unknown"),
        line("arch__line", "git", gitText(p.git)),
        line("arch__line", "conversations", p.conversations.count
          ? `${fmtBytes(p.conversations.bytes)} of Claude's transcripts would be archived with it`
          : "none for this folder"),
      );
      if (p.problems.length) {
        box.append(h("div", "arch__why", p.problems.length === 1 ? "One thing has to be dealt with before it can be archived:"
          : `${p.problems.length} things have to be dealt with before it can be archived:`), problemCards(p.problems));
      } else if (!d.destination.ok) {
        box.append(h("div", "arch__why", "Nothing in the folder stands in the way, but:"),
          problemCards([{ code: "destination", text: d.destination.text, fix: d.destination.fix }]));
      } else {
        box.append(line("arch__line", "archiving it", `moves about ${fmtBytes(p.bytes)} to ${d.destination.text}; `
          + "it is checked there before anything is removed here, and comes back when its session is opened"));
      }
      if (p.notes?.length && !p.problems.length) {
        box.append(h("div", "arch__why", "Good to know first (it is archived by hand only):"), problemCards(p.notes));
      }
    }
    if (d.history.length) {
      const hist = h("div", "arch__history");
      for (const e of d.history) hist.append(h("div", "arch__meta", eventText(e, false)));
      box.append(line("arch__line", "history", hist));
    }
    return box;
  };

  const rowStatus = (it: ArchiveItem, ready: boolean): { text: string; bad: boolean } => {
    const job = it.archive?.job;
    if (job && !job.finished) {
      return { text: `${job.kind === "archive" ? "archiving" : "restoring"}\u2026 ${job.pct ?? 0}% (${job.phase})`, bad: false };
    }
    if (it.archive?.state) {
      const size = it.archive.freed ? `${fmtBytes(it.archive.freed)} freed` : fmtBytes(it.archive.bytes ?? null);
      return { text: `archived ${since(it.archive.at)} \u00b7 ${size} \u00b7 restored when its session is opened`, bad: false };
    }
    if (job?.error && job.error !== "cancelled") {
      const more = (job.problems?.length ?? 1) - 1;
      return { text: `Last attempt failed. ${job.problems?.[0]?.text ?? job.error}`
        + (more > 0 ? ` (+${more} more: see details)` : ""), bad: true };
    }
    if (it.problems.length) {
      const more = it.problems.length - 1;
      return { text: `Can't be archived yet. ${it.problems[0].text}` + (more > 0 ? ` (+${more} more)` : ""), bad: true };
    }
    if (it.notes?.length && ready) {
      return { text: `can be archived by hand \u00b7 ${it.notes.length === 1 ? "one thing" : `${it.notes.length} things`} to know first`, bad: false };
    }
    if (!it.checked) return { text: "checking its files\u2026", bad: false };
    if (!ready) return { text: "could be archived once the archive directory is ready", bad: false };
    if (it.due) return { text: "can be archived \u00b7 tonight's pass will take it", bad: false };
    return { text: it.auto_days ? `can be archived \u00b7 by itself once unused for ${it.auto_days} days` : "can be archived", bad: false };
  };

  const render = (data: ArchiveOverview): void => {
    const d = data.destination;
    dest.replaceChildren();
    dest.classList.toggle("arch__dest--bad", !d.ok);
    if (!data.configured) {
      dest.append(h("div", "arch__dest-text", "Archiving is off. It moves a project you haven't used for a while "
        + "to another disk or a mounted share, and brings it back when its session is opened."),
        h("div", "arch__dest-fix", d.fix));
      summary.textContent = "";
      list.replaceChildren();
      recentBox.replaceChildren();
      return;
    }
    dest.append(h("div", "arch__dest-text", d.ok ? `Archives go to ${d.text}.` : `Archiving can't work yet. ${d.text}`));
    if (d.fix) dest.append(h("div", "arch__dest-fix", d.fix));

    const archived = data.items.filter((i) => i.archive?.state);
    const able = data.items.filter((i) => !i.archive?.state && i.checked && !i.problems.length);
    const blocked = data.items.filter((i) => !i.archive?.state && i.problems.length);
    const checking = data.items.filter((i) => !i.checked).length;
    const sum = (xs: ArchiveItem[], f: (i: ArchiveItem) => number | null | undefined): number =>
      xs.reduce((n, i) => n + (f(i) ?? 0), 0);
    summary.textContent = [
      `${data.items.length} project folders`,
      `${archived.length} archived` + (archived.length ? ` (${fmtBytes(sum(archived, (i) => i.archive?.freed ?? i.archive?.bytes))})` : ""),
      `${able.length} can be archived (${fmtBytes(sum(able, (i) => i.size))})`,
      `${blocked.length} can't as they are`,
      checking ? `${checking} still being checked` : "",
    ].filter(Boolean).join(" \u00b7 ")
      + `. A project's files and Claude's conversations for it are packed into the archive, checked there, and `
      + `only then removed here; a restored project's copy is kept for ${data.keep_days} days.`;

    const rank = (i: ArchiveItem): number => (i.archive?.job && !i.archive.job.finished ? 0
      : i.archive?.state ? 1 : !i.checked ? 2 : i.problems.length ? 4 : 3);
    const items = [...data.items].sort((a, b) => rank(a) - rank(b) || (b.size ?? 0) - (a.size ?? 0)
      || a.name.localeCompare(b.name));
    list.replaceChildren();
    for (const it of items) {
      const r = h("div", "arch__row");
      const main = h("div", "arch__main");
      const name = h("div", "arch__name", it.name);
      if (it.sticky) name.append(h("span", "arch__chip", "sticky"));
      if (it.running) name.append(h("span", "arch__chip", "running"));
      if (it.archive?.state) name.append(h("span", "arch__chip arch__chip--on", "archived"));
      const meta = [
        it.archive?.state ? "" : fmtBytes(it.size),
        it.files !== null && !it.archive?.state ? `${it.files.toLocaleString()} files` : "",
        it.sessions.length ? `session ${it.sessions.join(", ")}` : "no session",
        it.last_used ? `used ${since(it.last_used)}` : "",
        it.newest && !it.archive?.state ? `files last touched ${since(it.newest)}` : "",
      ].filter((x) => x && x !== "\u2014").join(" \u00b7 ");
      const st = rowStatus(it, d.ok);
      const stEl = h("div", `arch__status${st.bad ? " arch__status--bad" : ""}`, st.text);
      main.append(name, h("div", "arch__meta", meta), stEl);
      main.title = it.path;
      const buttons = h("div", "arch__buttons");
      const more = h("button", "btn btn--ghost", open.has(it.path) ? "hide" : "details");
      more.type = "button";
      more.addEventListener("click", () => {
        if (open.has(it.path)) open.delete(it.path);
        else {
          open.add(it.path);
          void apiJson<ArchiveDetails>(`/api/archive/details?path=${encodeURIComponent(it.path)}`)
            .then((x) => { details.set(it.path, x); void refresh(); })
            .catch((err) => say(`couldn't look at ${it.name}: ${(err as Error).message}`, true));
        }
        void refresh();
      });
      const job = it.archive?.job;
      const busy = !!job && !job.finished;
      const what = busy ? "cancel" : it.archive?.state ? "restore" : "archive";
      const btn = h("button", "btn btn--ghost", what);
      btn.type = "button";
      btn.addEventListener("click", () => {
        // Archiving goes through the dialog: it looks at the folder, then
        // offers it or says what has to be dealt with first.
        if (what === "archive") openArchiveDialog(it.path, it.name, () => { details.delete(it.path); void refresh(); });
        else void act(what, it);
      });
      buttons.append(more, btn);
      r.append(main, buttons);
      list.append(r);
      if (open.has(it.path)) list.append(detailsPanel(it));
    }

    recentBox.replaceChildren();
    if (data.recent.length) {
      recentBox.append(h("h4", "arch__recent-title", "recently"));
      for (const e of data.recent.slice(0, 8)) {
        recentBox.append(h("div", `arch__meta${e.ok ? "" : " arch__status--bad"}`, eventText(e, true)));
      }
    }
    const moving = data.items.some((it) => (it.archive?.job && !it.archive.job.finished) || !it.checked);
    if (moving && timer === null && sec.isConnected) {
      timer = window.setTimeout(() => { timer = null; void refresh(); }, 2000);
    }
  };

  const refresh = async (): Promise<void> => {
    try {
      render(await apiJson<ArchiveOverview>("/api/archive"));
    } catch {
      sec.hidden = true;                         // an older backend: no archive
    }
  };
  void refresh();
  return sec;
}

// "scratch space" (Sessions tab): how much disk Claude's temporary files
// take, per project, where the biggest of them are, and cleaning them up
// (scratch-dialog.ts); then what is in the trash.
export function buildScratchSection(): HTMLElement {
  const { sec, rows } = section("scratch space");
  const summary = h("p", "modal__note", "loading\u2026");
  const list = h("div", "arch");
  const trash = h("div", "arch__recent");
  const status = h("p", "modal__status");
  // To a session from here: the landing page's own address for it.
  const openSession = (name: string): void => { location.assign(`/?open=${encodeURIComponent(name)}`); };
  const btn = (label: string, run: () => void): HTMLButtonElement => {
    const b = h("button", "btn", label);
    b.type = "button";
    b.addEventListener("click", run);
    return b;
  };
  rows.replaceWith(h("p", "modal__note",
    "What Claude put in its temporary folders while working on a project: outside the project's own directory, "
    + "and not part of its \u201cdisk\u201d figure."), summary, list, trash, status);

  const entry = (name: string, chips: string[], meta: string, bytes: number, places: ScratchPlace[],
                 action: HTMLButtonElement | null): HTMLElement => {
    const el = h("div", "arch__item");
    const line = h("div", "arch__row");
    const main = h("div", "arch__main");
    const title = h("div", "arch__name");
    title.append(h("span", undefined, name), ...chips.map((c) => h("span", "arch__chip", c)));
    main.append(title, h("div", "arch__meta", meta));
    line.append(main, h("span", "scratch__size", fmtBytes(bytes)));
    if (action) line.append(action);
    el.append(line);
    if (places.length) {
      const more = h("details", "scratch__more");
      more.append(h("summary", undefined, places.length > 1 ? `the ${places.length} biggest folders` : "its folder"));
      for (const p of places) {
        const changed = p.newest ? `, changed ${when(p.newest)}` : "";
        more.append(h("div", "arch__meta", `${fmtBytes(p.bytes)}${changed}`), h("code", "scratch__path", p.path));
      }
      el.append(more);
    }
    return el;
  };

  const act = async (id: string, what: "restore" | "delete"): Promise<void> => {
    status.textContent = "";
    status.classList.remove("modal__status--error");
    try {
      const r = await apiJson<{ left?: string[] }>(`/api/scratch/trash/${id}/${what}`, { method: "POST", body: "{}" });
      if (r.left?.length) status.textContent = `Still in the trash, as something new has its place: ${r.left.join(", ")}`;
    } catch (err) {
      status.textContent = (err as Error).message;
      status.classList.add("modal__status--error");
    }
    await refresh();
  };
  const refresh = async (): Promise<void> => {
    let o: ScratchOverview;
    try { o = await apiJson<ScratchOverview>("/api/scratch"); } catch { sec.hidden = true; return; }   // an older backend
    list.replaceChildren();
    trash.replaceChildren();
    summary.textContent = o.measured_at === null
      ? "Not measured yet: that happens every 15 minutes while the session list is open."
      : `${fmtBytes(o.total)} in all, measured ${when(o.measured_at)}.`;
    for (const p of o.projects) {
      const meta = [p.path ?? "", p.newest ? `last changed ${when(p.newest)}` : ""].filter(Boolean).join(" \u00b7 ");
      const name = p.name ?? "conversations that are no longer here";
      list.append(entry(name, p.sessions, meta, p.bytes, p.places, p.bytes < 2 ** 20 ? null
        : btn(p.ask ? "ask Claude\u2026" : "clean up\u2026", () => {
          openScratchDialog({ project: p.project, name }, openSession, () => { void refresh(); });
        })));
    }
    for (const l of o.loose) {
      list.append(entry("other temporary files", [], `${l.path} \u00b7 left by programs, not in a Claude folder`, l.bytes, [],
        btn("clean up\u2026", () => openLooseDialog(l.path, openSession, () => { void refresh(); }))));
    }
    if (o.trash?.length) {
      trash.append(h("h4", "arch__recent-title", "trash"));
      for (const t of o.trash) {
        const line = h("div", "arch__row");
        const main = h("div", "arch__main");
        main.append(h("div", "arch__name", t.label),
          h("div", "arch__meta", t.deleting ? "being deleted" : `deleted for good ${when(t.until)}`));
        line.append(main, h("span", "scratch__size", fmtBytes(t.bytes ?? 0)));
        if (!t.deleting) {
          const buttons = h("div", "arch__buttons");
          const del = btn("delete now", () => {
            if (del.classList.contains("btn--danger")) { void act(t.id, "delete"); return; }
            del.classList.add("btn--danger");
            del.textContent = "delete for good?";
          });
          buttons.append(btn("restore", () => { void act(t.id, "restore"); }), del);
          line.append(buttons);
        }
        trash.append(line);
      }
    }
  };
  void refresh();
  return sec;
}
