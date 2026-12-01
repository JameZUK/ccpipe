// Settings sections for the session lifecycle and the status graphs.
//
// - "status & graphs" (Display tab): per device (localStorage, sysviz.ts) —
//   the landing-page system panel, the session-bar status, per-session RAM
//   and disk, and how often they refresh. Applied immediately.
// - "sessions" (Sessions tab): server-side (/api/session-config,
//   lifecycle.py) — how many of the most recent sticky / other sessions
//   start at boot, and after how long completely idle each kind is stopped.

import { apiJson } from "./api";
import { h } from "./dom";
import { deviceClass } from "./mobile";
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

interface ArchiveItem {
  path: string;
  name: string;
  sessions: string[];
  sticky: boolean;
  last_used: number | null;
  size: number | null;
  archive: { state: string | null; at?: number; bytes?: number | null; freed?: number | null;
    job?: { kind: string; phase: string; pct: number | null; error: string | null; finished: number | null } | null } | null;
  blocked: string | null;
  auto_days: number;
  due: boolean;
}

interface ArchiveOverview { available: boolean; configured: boolean; keep_days: number; items: ArchiveItem[] }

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


// "archive" (Sessions tab): every project folder with its archive state,
// what tonight's pass would take, and Archive / Restore for each. A folder
// that can't be archived says why (something runs in it, another git
// checkout depends on it).
export function buildArchiveSection(): HTMLElement {
  const { sec, rows } = section("archive");
  const intro = h("p", "modal__note", "");
  rows.before(intro);
  const list = h("div", "arch");
  rows.replaceWith(list);
  const status = h("p", "modal__status");
  sec.append(status);
  let timer: number | null = null;

  const act = async (what: string, path: string): Promise<void> => {
    status.classList.remove("modal__status--error");
    status.textContent = "";
    try {
      await apiJson(`/api/archive/${what}`, { method: "POST", body: JSON.stringify({ path }) });
    } catch (err) {
      status.textContent = `${what} failed: ${(err as Error).message}`;
      status.classList.add("modal__status--error");
    }
    void refresh();
  };

  const stateText = (it: ArchiveItem): string => {
    const job = it.archive?.job;
    if (job && !job.finished) {
      return `${job.kind === "archive" ? "archiving" : "restoring"}\u2026 ${job.pct ?? 0}% (${job.phase})`;
    }
    if (job?.error) return `${job.kind === "archive" ? "not archived" : "restore failed"}: ${job.error}`;
    if (it.archive?.state) {
      const when = it.archive.at ? new Date(it.archive.at * 1000).toLocaleDateString() : "";
      return `archived ${when} \u00b7 ${fmtBytes(it.archive.freed ?? it.archive.bytes ?? null)}`;
    }
    if (it.blocked) return `can't be archived: ${it.blocked}`;
    if (it.due) return "tonight's pass will try it";
    return it.auto_days ? `kept until unused for ${it.auto_days} days` : "";
  };

  const render = (data: ArchiveOverview): void => {
    list.replaceChildren();
    if (!data.configured) {
      intro.textContent = "Archiving moves a project you haven't used for a while to another disk or a mounted "
        + "share, and brings it back when its session is opened. It is off: set CCPIPE_ARCHIVE_DIR on the "
        + "server to turn it on (see the configuration guide).";
      return;
    }
    intro.textContent = data.available
      ? "A project's files, and Claude's conversations for it, are packed into the archive directory, checked "
        + "there, and only then removed here. Opening its session restores it first. "
        + `A restored project's copy is kept for ${data.keep_days} days.`
      : "An archive directory is set, but tar or zstd is missing on the server.";
    const items = [...data.items].sort((a, b) => (b.size ?? 0) - (a.size ?? 0));
    for (const it of items) {
      const r = h("div", "arch__row");
      const main = h("div", "arch__main");
      const used = it.last_used ? `used ${new Date(it.last_used * 1000).toLocaleDateString()}` : "no session";
      main.append(
        h("div", "arch__name", it.name + (it.sticky ? " \u00b7 sticky" : "")),
        h("div", "arch__meta", [fmtBytes(it.size), used, stateText(it)].filter((x) => x && x !== "\u2014").join(" \u00b7 ")),
      );
      main.title = it.path;
      r.append(main);
      const job = it.archive?.job;
      const busy = !!job && !job.finished;
      const btn = h("button", "btn btn--ghost", busy ? "cancel" : it.archive?.state ? "restore" : "archive");
      btn.type = "button";
      btn.disabled = !busy && !it.archive?.state && !!it.blocked;
      btn.addEventListener("click", () => {
        void act(busy ? "cancel" : it.archive?.state ? "restore" : "archive", it.path);
      });
      r.append(btn);
      list.append(r);
    }
    const moving = data.items.some((it) => it.archive?.job && !it.archive.job.finished);
    if (moving && timer === null && sec.isConnected) {
      timer = window.setTimeout(() => { timer = null; void refresh(); }, 2000);
    }
  };

  const refresh = async (): Promise<void> => {
    try {
      render(await apiJson<ArchiveOverview>("/api/archive"));
    } catch {
      intro.textContent = "";                    // an older backend: no archive
      sec.hidden = true;
    }
  };
  void refresh();
  return sec;
}
