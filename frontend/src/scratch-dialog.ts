// Cleaning up scratch space (backend scratch_clean.py), opened from a
// session's menu and from Settings → Sessions. What it offers depends on
// who can judge: with a Claude running in the project, a request put in
// its prompt box (never sent from here); otherwise a list to pick from,
// moved to a trash that is kept for a week, or deleted at once.

import { apiJson } from "./api";
import { h } from "./dom";
import { fmtBytes } from "./sysviz";

interface Item { path: string; kind: string; bytes: number; newest: number | null; blocked: string | null; notes: string[] }
interface Project { project: string; name: string | null; ask: string | null; why: string | null; bytes: number;
  items: Item[]; keep_days: number;
  /** What its tools left among other programs' files. */
  made: Array<{ path: string; bytes: number; count: number; file: string | null }> }
interface LooseGroup { key: string; label: string; count: number; bytes: number; newest: number;
  blocked: string | null; ask: string | null; notes: string[] }
interface Loose { tmp: string; bytes: number; kept: number; days: number; keep_days: number; groups: LooseGroup[] }
interface Done { moved: number; bytes: number; failed: string[]; deleted: boolean }

const day = (unix: number | null): string => unix
  ? new Date(unix * 1000).toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" }) : "";

interface Dialog { body: HTMLElement; foot: HTMLElement; close(): void; say(msg: string): void }

function dialog(titleText: string): Dialog {
  const ov = h("div", "modal-overlay");
  const box = h("div", "modal arch-dialog");
  box.setAttribute("role", "dialog");
  box.setAttribute("aria-modal", "true");
  const body = h("div", "arch-dialog__body");
  const foot = h("div", "arch-dialog__foot");
  const error = h("p", "error");
  error.setAttribute("role", "alert");
  box.append(h("h2", "arch-dialog__title", titleText), body, error, foot);
  ov.append(box);
  let closed = false;
  const close = (): void => {
    if (closed) return;
    closed = true;
    window.removeEventListener("keydown", onKey, true);
    ov.remove();
  };
  function onKey(e: KeyboardEvent): void {
    if (e.key !== "Escape") return;
    // On the window, so before Settings (below this one) sees it.
    e.preventDefault();
    e.stopPropagation();
    close();
  }
  ov.addEventListener("click", (e) => { if (e.target === ov) close(); });
  window.addEventListener("keydown", onKey, true);
  document.body.append(ov);
  return { body, foot, close, say: (msg) => { error.textContent = msg; } };
}

function button(label: string, cls: string, run: () => Promise<void> | void, d: Dialog): HTMLButtonElement {
  const b = h("button", `btn ${cls}`.trim(), label);
  b.type = "button";
  b.addEventListener("click", async () => {
    d.say("");
    const all = [...d.foot.querySelectorAll("button")];
    const was = all.map((x) => x.disabled);
    all.forEach((x) => { x.disabled = true; });
    try { await run(); } catch (err) { d.say((err as Error).message); }
    all.forEach((x, i) => { x.disabled = was[i]; });
  });
  return b;
}

/** Trash or delete: the same two buttons for a pick list and for loose
 *  files. Deleting for good takes a second press. */
function takeButtons(d: Dialog, keepDays: number, take: (del: boolean) => Promise<Done>, onDone: () => void): HTMLButtonElement[] {
  const finish = (r: Done): void => {
    d.body.replaceChildren(h("p", "arch-dialog__lead", r.deleted
      ? `${fmtBytes(r.bytes)} is being deleted. That can take a few minutes.`
      : `${fmtBytes(r.bytes)} is in the trash for ${keepDays} days. The space is free when it is deleted: `
        + "then, or earlier from Settings \u2192 Sessions \u2192 scratch space, where you can also restore it."));
    if (r.failed.length) d.body.append(h("p", "arch-dialog__dim", `Left where it was: ${r.failed.join("; ")}`));
    const ok = h("button", "btn btn--primary", "Close");
    ok.type = "button";
    ok.addEventListener("click", d.close);
    d.foot.replaceChildren(ok);
    onDone();
  };
  const trash = button("Move to trash", "btn--primary", async () => finish(await take(false)), d);
  let armed = false;
  const del = button("Delete now", "", async () => {
    if (!armed) {
      armed = true;
      del.textContent = "Delete for good?";
      del.classList.add("btn--danger");
      return;
    }
    finish(await take(true));
  }, d);
  return [del, trash];
}

/** Puts the request in the session's prompt box. Not sent. */
async function askClaude(session: string): Promise<void> {
  await apiJson(`/api/sessions/${encodeURIComponent(session)}/scratch-ask`, { method: "POST", body: "{}" });
}

/** One project's scratch files. *onOpen* opens a session. */
export function openScratchDialog(of: { project?: string; cwd?: string; name: string },
                                  onOpen: (session: string) => void, onDone: () => void): void {
  const d = dialog(`Scratch files of ${of.name}`);
  d.body.append(h("p", "arch-dialog__dim", "looking\u2026"));
  const cancel = h("button", "btn", "Cancel");
  cancel.type = "button";
  cancel.addEventListener("click", d.close);
  d.foot.append(cancel);

  const paint = (p: Project): void => {
    d.body.replaceChildren();
    const picks = new Map<string, HTMLInputElement>();
    const sum = h("p", "arch-dialog__dim");
    let act: HTMLButtonElement[] = [];
    const recount = (): void => {
      const chosen = p.items.filter((i) => picks.get(i.path)?.checked);
      sum.textContent = `${fmtBytes(chosen.reduce((n, i) => n + i.bytes, 0))} chosen`;
      act.forEach((b) => { b.disabled = !chosen.length; });
    };
    if (p.ask) {
      d.body.append(h("p", "arch-dialog__lead", `${fmtBytes(p.bytes + p.made.reduce((n, m) => n + m.bytes, 0))}. Claude is running in ${p.ask}, and only it knows what it `
        + "still needs. ccpipe can put a request in its prompt box: list what could go, with sizes, and wait for your OK. "
        + "You send it, and nothing is deleted until you agree."));
    } else if (p.why) {
      d.body.append(h("p", "arch-dialog__lead", `${fmtBytes(p.bytes)}. ${p.why}`));
    } else {
      d.body.append(h("p", "arch-dialog__lead", `${fmtBytes(p.bytes)}. No Claude is running here. Pick what can go; the project's `
        + "own files aren't touched."));
    }
    const list = h("ul", "scratch-pick");
    for (const i of p.items) {
      const li = h("li", "scratch-pick__item");
      const label = h("label", "scratch-pick__row");
      if (!p.why) {
        const box = h("input", "checkbox");
        box.type = "checkbox";
        box.disabled = !!i.blocked;
        // Picked for you only when there is nothing to know about it.
        box.checked = !i.blocked && !i.notes.length;
        box.addEventListener("change", recount);
        picks.set(i.path, box);
        label.append(box);
      }
      const text = h("span", "scratch-pick__text");
      text.append(h("span", undefined, `${fmtBytes(i.bytes)}${i.newest ? ` \u00b7 last changed ${day(i.newest)}` : ""}`),
        h("code", "scratch__path", i.path));
      if (!p.why && i.blocked) text.append(h("span", "scratch-pick__no", i.blocked));
      if (!p.why) for (const n of i.notes) text.append(h("span", "scratch-pick__note", n));
      label.append(text);
      li.append(label);
      list.append(li);
    }
    for (const m of p.made) {
      const li = h("li", "scratch-pick__item scratch-pick__text");
      li.append(h("span", undefined, `${fmtBytes(m.bytes)}${m.count > 1 ? ` in ${m.count.toLocaleString()}` : ""}`),
        h("code", "scratch__path", m.path), h("span", "scratch-pick__note", `Left by ${m.file ?? "one of its tools"}.`));
      list.append(li);
    }
    d.body.append(list);
    if (p.ask) {
      const session = p.ask;
      d.foot.replaceChildren(cancel, button("Ask Claude\u2026", "btn--primary", async () => {
        await askClaude(session);
        d.close();
        onOpen(session);
      }, d));
    } else if (!p.why) {
      d.body.append(sum);
      act = takeButtons(d, p.keep_days, (del) => apiJson<Done>("/api/scratch/clean", {
        method: "POST",
        body: JSON.stringify({ project: p.project, delete: del,
          paths: p.items.filter((i) => picks.get(i.path)?.checked).map((i) => i.path) }),
      }), onDone);
      d.foot.replaceChildren(cancel, ...act);
      recount();
    }
  };
  const q = of.project !== undefined ? `project=${encodeURIComponent(of.project)}` : `cwd=${encodeURIComponent(of.cwd ?? "")}`;
  void apiJson<Project>(`/api/scratch/project?${q}`).then(paint)
    .catch((err) => { d.body.replaceChildren(h("p", "arch-dialog__lead", (err as Error).message)); });
}

/** What other programs left in the temp directory, by what made it. */
export function openLooseDialog(tmp: string, onOpen: (session: string) => void, onDone: () => void): void {
  const d = dialog("Other temporary files");
  d.body.append(h("p", "arch-dialog__dim", "looking\u2026"));
  const cancel = h("button", "btn", "Cancel");
  cancel.type = "button";
  cancel.addEventListener("click", d.close);
  d.foot.append(cancel);
  void apiJson<Loose>(`/api/scratch/loose?tmp=${encodeURIComponent(tmp)}`).then((l) => {
    d.body.replaceChildren();
    if (!l.groups.length) {
      d.body.append(h("p", "arch-dialog__lead", `Nothing in ${l.tmp} has been left alone for ${l.days} days.`));
      return;
    }
    d.body.append(
      h("p", "arch-dialog__lead", `Files and folders in ${l.tmp} that haven't changed for ${l.days} days and aren't in use: `
        + `${fmtBytes(l.bytes)}. Pick what can go.`),
      h("p", "arch-dialog__dim", `Not listed: ${fmtBytes(l.kept)} that is newer, in use, or named in a running conversation.`));
    const picks = new Map<string, HTMLInputElement>();
    const sum = h("p", "arch-dialog__dim");
    const list = h("ul", "scratch-pick");
    const chosen = (): LooseGroup[] => l.groups.filter((g) => picks.get(g.key)?.checked);
    const act = takeButtons(d, l.keep_days, (del) => apiJson<Done>("/api/scratch/clean-loose", {
      method: "POST", body: JSON.stringify({ tmp, groups: chosen().map((g) => g.key), delete: del }),
    }), onDone);
    const recount = (): void => {
      sum.textContent = `${fmtBytes(chosen().reduce((n, g) => n + g.bytes, 0))} chosen`;
      act.forEach((b) => { b.disabled = !chosen().length; });
    };
    for (const g of l.groups) {
      const li = h("li", "scratch-pick__item");
      const label = h("label", "scratch-pick__row");
      const box = h("input", "checkbox");
      box.type = "checkbox";
      box.disabled = !!g.blocked;
      box.addEventListener("change", recount);
      picks.set(g.key, box);
      const text = h("span", "scratch-pick__text");
      text.append(h("span", undefined, `${fmtBytes(g.bytes)}${g.count > 1 ? ` in ${g.count.toLocaleString()}` : ""}`
        + ` \u00b7 last changed ${day(g.newest)}`), h("code", "scratch__path", g.label));
      if (g.blocked) text.append(h("span", "scratch-pick__no", g.blocked));
      for (const n of g.notes) text.append(h("span", "scratch-pick__note", n));
      label.append(box, text);
      li.append(label);
      if (g.ask) {
        const session = g.ask;
        const ask = h("button", "btn btn--ghost scratch-pick__ask", `Ask Claude in ${session}\u2026`);
        ask.type = "button";
        ask.addEventListener("click", () => {
          ask.disabled = true;
          askClaude(session).then(() => { d.close(); onOpen(session); })
            .catch((err) => { ask.disabled = false; d.say((err as Error).message); });
        });
        li.append(ask);
      }
      list.append(li);
    }
    d.body.append(list, sum);
    d.foot.replaceChildren(cancel, ...act);
    recount();
  }).catch((err) => { d.body.replaceChildren(h("p", "arch-dialog__lead", (err as Error).message)); });
}
