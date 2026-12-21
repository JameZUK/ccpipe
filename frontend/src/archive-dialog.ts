// The dialog every "archive" button opens (session list, Settings →
// Sessions). It asks the server to look at the folder first, then either
// offers to archive it (what moves, where to, what that costs) or says
// what has to be dealt with first: one short line each, the evidence
// under it, and the exact command with a copy button where there is one.
// A refusal used to be one paragraph in the page's error line.

import { ApiError, apiJson } from "./api";
import { h } from "./dom";
import { fmtBytes } from "./sysviz";

export interface ArchiveProblem {
  code: string;
  /** One short sentence. */
  text: string;
  /** What to do, in a few words. */
  fix: string;
  /** The evidence: which files, which process. */
  detail?: string;
  /** The exact command, when there is one. */
  command?: string;
  level?: string;
}

interface Preflight {
  path: string;
  name: string;
  can: boolean;
  bytes: number | null;
  files: number | null;
  /** `shared_with`: other folders whose conversations are in the same
   *  Claude folder, which therefore stays here (absent: an older backend). */
  conversations: { count: number; bytes: number; shared_with?: string[] };
  destination: { ok: boolean; text: string; fix: string };
  blockers: ArchiveProblem[];
  notes: ArchiveProblem[];
}

async function copy(text: string, from: HTMLElement): Promise<boolean> {
  try {
    if (window.isSecureContext && navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch { /* fall through */ }
  // No clipboard here: select it, so a long press / Ctrl+C takes it.
  window.getSelection()?.selectAllChildren(from);
  return false;
}

/** One problem or note, laid out: sentence, evidence, fix, command. */
export function problemCard(p: ArchiveProblem): HTMLElement {
  const card = h("li", `arch-item${p.level === "note" ? " arch-item--note" : ""}`);
  card.append(h("div", "arch-item__text", p.text));
  if (p.detail) card.append(h("div", "arch-item__detail", p.detail));
  if (p.fix) card.append(h("div", "arch-item__fix", p.fix));
  if (p.command) {
    const row = h("div", "arch-item__cmd");
    const code = h("code", "arch-item__code", p.command);
    const btn = h("button", "btn btn--ghost arch-item__copy", "copy");
    btn.type = "button";
    btn.addEventListener("click", async () => {
      btn.textContent = (await copy(p.command ?? "", code)) ? "copied" : "selected";
      window.setTimeout(() => { btn.textContent = "copy"; }, 1600);
    });
    row.append(code, btn);
    card.append(row);
  }
  return card;
}

export function problemCards(items: ArchiveProblem[]): HTMLElement {
  const ul = h("ul", "arch-items");
  for (const p of items) ul.append(problemCard(p));
  return ul;
}

/** Look at the folder, then offer to archive it or say what is in the
 *  way. `onDone` runs after an archive was started (refresh the list). */
export function openArchiveDialog(path: string, name: string, onDone: () => void): void {
  const ov = h("div", "modal-overlay");
  const box = h("div", "modal arch-dialog");
  box.setAttribute("role", "dialog");
  box.setAttribute("aria-modal", "true");
  const title = h("h2", "arch-dialog__title", `Looking at ${name}…`);
  const body = h("div", "arch-dialog__body");
  const foot = h("div", "arch-dialog__foot");
  box.append(title, body, foot);
  ov.append(box);

  let closed = false;
  const close = (): void => {
    if (closed) return;
    closed = true;
    document.removeEventListener("keydown", onKey, true);
    ov.remove();
  };
  function onKey(e: KeyboardEvent): void {
    if (e.key === "Escape") { e.preventDefault(); close(); }
  }
  ov.addEventListener("click", (e) => { if (e.target === ov) close(); });
  document.addEventListener("keydown", onKey, true);

  const button = (label: string, cls: string, run: () => void): HTMLButtonElement => {
    const b = h("button", `btn ${cls}`.trim(), label);
    b.type = "button";
    b.addEventListener("click", run);
    return b;
  };

  const fail = (msg: string): void => {
    title.textContent = `${name} couldn't be looked at`;
    body.replaceChildren(h("p", "arch-dialog__lead", msg));
    foot.replaceChildren(button("Close", "", close));
  };

  const render = (d: Preflight, again = false): void => {
    body.replaceChildren();
    foot.replaceChildren();
    const size = d.bytes !== null ? `${fmtBytes(d.bytes)} in ${(d.files ?? 0).toLocaleString()} files` : "";
    const convo = d.conversations.bytes
      ? `, with ${fmtBytes(d.conversations.bytes)} of Claude's conversations for it` : "";
    if (!d.can) {
      title.textContent = `${name} can't be archived yet`;
      body.append(h("p", "arch-dialog__lead",
        d.blockers.length === 1 ? "One thing has to be dealt with first:"
          : `${d.blockers.length} things have to be dealt with first:`));
      body.append(problemCards(d.blockers));
      if (size) body.append(h("p", "arch-dialog__dim", `It is ${size}${convo}.`));
      foot.append(button("Check again", "", () => { void look(); }), button("Close", "btn--primary", close));
      return;
    }
    title.textContent = `Archive ${name}?`;
    body.append(h("p", "arch-dialog__lead", `${size}${convo} will move to ${d.destination.text}.`));
    body.append(h("p", "arch-dialog__dim", "The copy is checked there before anything is removed here. "
      + "It comes back when you open its session."));
    const shared = d.conversations.shared_with ?? [];
    if (shared.length) {
      body.append(h("p", "arch-dialog__dim", `Claude's conversations for it stay here: Claude keeps them in one folder with those of ${shared.join(", ")}.`));
    }
    if (d.notes.length) {
      body.append(h("p", "arch-dialog__lead", again ? "Something has come up since. Good to know first:"
        : "Good to know first:"), problemCards(d.notes));
    }
    const go = button(d.notes.length ? "Archive anyway" : "Archive", "btn--primary", async () => {
      go.disabled = true;
      go.textContent = "starting…";
      try {
        // Only what is on the screen is accepted. The server looks again; a
        // cost that has turned up since comes back as needs_ok, to be shown.
        await apiJson("/api/archive/archive",
          { method: "POST", body: JSON.stringify({ path, accept: d.notes.length > 0, seen: d.notes.map((n) => n.text) }) });
        close();
        onDone();
      } catch (err) {
        // Something changed since the look: show what the server found now.
        const b = err instanceof ApiError
          ? err.body as { blockers?: ArchiveProblem[]; notes?: ArchiveProblem[]; needs_ok?: boolean } | undefined : undefined;
        if (b?.blockers?.length) render({ ...d, can: false, blockers: b.blockers });
        else if (b?.needs_ok && b.notes?.length) render({ ...d, notes: b.notes }, true);
        else fail((err as Error).message);
      }
    });
    foot.append(button("Cancel", "", close), go);
  };

  const look = async (): Promise<void> => {
    title.textContent = `Looking at ${name}…`;
    body.replaceChildren(h("p", "arch-dialog__dim", "Checking its files and what is using it."));
    foot.replaceChildren(button("Cancel", "", close));
    try {
      const d = await apiJson<Preflight>("/api/archive/check", { method: "POST", body: JSON.stringify({ path }) });
      if (!closed) render(d);
    } catch (err) {
      if (!closed) fail((err as Error).message);
    }
  };

  document.body.append(ov);
  void look();
}
