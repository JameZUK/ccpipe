// The landing page's host line, under the system panel: what needs looking
// after on this machine (backend host.py). One line: a disk getting full,
// failed services, a reboot that is due. Pressing it opens the details,
// with what could be given back and the work that exists only here.

import { apiJson } from "./api";
import { problemCard } from "./archive-dialog";
import { h } from "./dom";
import { fmtBytes, loadStatsPrefs, onStatsPrefs } from "./sysviz";

interface Alert { key: string; level: "warn" | "bad"; text: string; detail: string; fix: string; command: string;
  clear?: string; fixed?: boolean }
interface HostState {
  level: "ok" | "warn" | "bad";
  alerts: Alert[];
  grew: { since: number; parts: Array<{ what: string; bytes: number }> } | null;
  ignored: Array<{ key: string; text: string }>;
  measuring: boolean;
  at: number | null;
  reclaim: Array<{ what: string; bytes: number; command: string; note: string }>;
  repos: Array<{ path: string; name: string; changed: number; unpushed: number; remote: boolean }>;
}

const POLL_MS = 60_000;
const SHOWN = 8;

const when = (unix: number): string => new Date(unix * 1000).toLocaleString(undefined,
  { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });

/** What of a checkout exists only on this machine, in words. */
function onlyHere(r: HostState["repos"][number]): string {
  return [r.remote ? "" : "no remote", r.unpushed ? `${r.unpushed} unpushed commit${r.unpushed > 1 ? "s" : ""}` : "",
    r.changed ? `${r.changed} uncommitted change${r.changed > 1 ? "s" : ""}` : ""].filter(Boolean).join(", ");
}

export function mountHostLine(): { el: HTMLElement; dispose(): void } {
  const el = h("section", "host");
  el.setAttribute("aria-label", "This machine");
  el.hidden = true;
  const bar = h("button", "host__bar");
  bar.type = "button";
  bar.setAttribute("aria-expanded", "false");
  const dot = h("span", "host__dot");
  const text = h("span", "host__text");
  bar.append(dot, text, h("span", "host__more", "details"));
  const box = h("div", "host__details");
  box.hidden = true;
  el.append(bar, box);

  let state: HostState | null = null;
  let landing = loadStatsPrefs().landing;
  const more = new Set<string>();                  // lists shown in full

  const post = async (path: string, body: unknown): Promise<void> => {
    paint(await apiJson<HostState>(path, { method: "POST", body: JSON.stringify(body) }));
  };
  const small = (label: string, run: () => Promise<void>): HTMLButtonElement => {
    const b = h("button", "btn btn--ghost host__btn", label);
    b.type = "button";
    b.addEventListener("click", async () => {
      b.disabled = true;
      try { await run(); } catch (err) { b.disabled = false; b.title = (err as Error).message; b.textContent = "didn't work"; }
    });
    return b;
  };
  const listOf = (key: string, title: string, rows: HTMLElement[]): void => {
    if (!rows.length) return;
    const all = more.has(key) || rows.length <= SHOWN + 1;
    box.append(h("h4", "host__title", title), ...(all ? rows : rows.slice(0, SHOWN)));
    if (!all) box.append(small(`show all ${rows.length}`, async () => { more.add(key); if (state) paint(state); }));
  };

  const details = (s: HostState): void => {
    box.replaceChildren();
    const cards = h("ul", "host__alerts");
    for (const a of s.alerts) {
      const card = problemCard({ code: a.key, text: a.text, detail: a.detail, fix: a.fix, command: a.command, level: "note" });
      if (!a.fixed) {
        const foot = h("div", "host__foot");
        foot.append(small("ignore", () => post("/api/host/ignore", { key: a.key, on: true })));
        if (a.clear) foot.append(h("span", "host__dim", "once it is dealt with: "), h("code", "host__cmd", a.clear));
        card.append(foot);
      }
      cards.append(card);
    }
    if (s.alerts.length) box.append(cards);

    if (s.grew?.parts.length) {
      listOf("grew", `grew most since ${when(s.grew.since)}`,
        s.grew.parts.map((p) => h("div", "host__row", `${p.what}: +${fmtBytes(p.bytes)}`)));
    }
    listOf("reclaim", "could be given back", s.reclaim.map((r) => {
      const row = h("div", "host__row");
      row.append(h("span", "host__num", fmtBytes(r.bytes)), h("span", undefined, r.what));
      if (r.command) row.append(h("code", "host__cmd", r.command));
      if (r.note) row.append(h("span", "host__dim", r.note));
      return row;
    }));
    listOf("repos", "work that exists only on this machine", s.repos.map((r) => {
      const row = h("div", "host__row");
      row.title = r.path;
      row.append(h("span", "host__name", r.name), h("span", "host__dim", onlyHere(r)));
      return row;
    }));
    listOf("ignored", "ignored", s.ignored.map((i) => {
      const row = h("div", "host__row");
      row.append(h("span", undefined, i.text), small("show again", () => post("/api/host/ignore", { key: i.key, on: false })));
      return row;
    }));
    const foot = h("div", "host__foot");
    foot.append(h("span", "host__dim", s.at ? `looked at ${when(s.at)}` : "not looked at yet"),
      small(s.measuring ? "checking\u2026" : "check again", () => post("/api/host/check", {})));
    box.append(foot);
  };

  function paint(s: HostState): void {
    state = s;
    el.dataset.level = s.level;
    text.textContent = s.alerts.length ? s.alerts.map((a) => a.text).join(" \u00b7 ") : "host: nothing needs attention";
    // With the system panel turned off on this device, only what can't wait.
    el.hidden = !landing && s.level !== "bad";
    if (!box.hidden) details(s);
  }

  bar.addEventListener("click", () => {
    box.hidden = !box.hidden;
    bar.setAttribute("aria-expanded", String(!box.hidden));
    if (!box.hidden && state) details(state);
  });

  let gone = false;
  const load = async (): Promise<void> => {
    if (document.hidden) return;
    try {
      const s = await apiJson<HostState>("/api/host");
      if (!gone) paint(s);
    } catch { /* an older backend, or offline: keep what is shown */ }
  };
  void load();
  const timer = window.setInterval(() => { void load(); }, POLL_MS);
  const unsub = onStatsPrefs((p) => { landing = p.landing; if (state) paint(state); });
  return { el, dispose() { gone = true; clearInterval(timer); unsub(); } };
}
