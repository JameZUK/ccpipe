// The command a session is started with: claude, or one of your own (a
// shell function such as `gemini-code` that runs Claude Code on another
// model). One picker for the new-session panel and for an existing
// session's "start command" dialog; the server checks the command exists
// (backend harness.py).

import { apiJson } from "./api";
import { h } from "./dom";

interface Known { default: string; items: Array<{ command: string; sessions: string[] }> }

const OTHER = "\u0000other";

export interface HarnessPicker {
  el: HTMLElement;
  /** The command; "" = claude. */
  value(): string;
  set(command: string | null | undefined): void;
  focus(): void;
}

/** A menu of the known commands, and a text field for another one. */
export function harnessPicker(id: string): HarnessPicker {
  const el = h("div", "harness");
  const sel = h("select", "select");
  sel.id = id;
  const text = h("input", "input");
  text.type = "text";
  text.placeholder = "a command your shell knows, e.g. gemini-code";
  text.spellcheck = false;
  text.autocapitalize = "none";
  text.autocomplete = "off";
  text.maxLength = 200;
  text.setAttribute("aria-label", "Start command");
  text.hidden = true;
  el.append(sel, text);

  let commands: string[] = [];
  let wanted = "";
  const fill = (): void => {
    const option = (value: string, label: string): HTMLOptionElement => {
      const o = h("option", undefined, label);
      o.value = value;
      return o;
    };
    const all = wanted && !commands.includes(wanted) ? [...commands, wanted] : commands;
    sel.replaceChildren(option("", "claude (default)"), ...all.map((c) => option(c, c)), option(OTHER, "another command…"));
    sel.value = wanted;
  };
  fill();
  sel.addEventListener("change", () => {
    text.hidden = sel.value !== OTHER;
    if (!text.hidden) text.focus();
  });
  void apiJson<Known>("/api/harnesses").then((k) => {
    commands = k.items.map((i) => i.command);
    // Not under someone's fingers: keep what has been chosen meanwhile.
    const now = sel.value;
    fill();
    if (now !== wanted && [...sel.options].some((o) => o.value === now)) sel.value = now;
  }).catch(() => { /* an older backend: claude, or typed in */ });

  return {
    el,
    value: () => (sel.value === OTHER ? text.value.trim() : sel.value),
    set(command) {
      wanted = command ?? "";
      text.hidden = true;
      text.value = "";
      fill();
    },
    focus: () => sel.focus(),
  };
}

/** Change what an existing session is started with. */
export function openHarnessDialog(name: string, current: string | null | undefined,
                                  opts: { running: boolean; elsewhere?: string | null }, onDone: () => void): void {
  const ov = h("div", "modal-overlay");
  const box = h("div", "modal arch-dialog");
  box.setAttribute("role", "dialog");
  box.setAttribute("aria-modal", "true");
  const title = h("h2", "arch-dialog__title", `Start ${name} with`);
  const body = h("div", "arch-dialog__body");
  const foot = h("div", "arch-dialog__foot");
  const pick = harnessPicker("harness-dialog");
  pick.set(current);
  const error = h("p", "error");
  error.setAttribute("role", "alert");

  if (opts.elsewhere) {
    body.append(h("p", "arch-dialog__lead", `It is running on another model service (${opts.elsewhere}), started by hand. `
      + "Save the command you used: without it, it would come back as plain claude, so ccpipe won't stop or "
      + "restart it by itself."));
  }
  body.append(pick.el,
    h("p", "arch-dialog__dim", "A command, script or shell function that runs Claude Code and passes its arguments on. "
      + "ccpipe adds --resume or --continue when it opens the session again."),
    error);
  if (opts.running) {
    body.append(h("p", "arch-dialog__dim", "The running Claude isn't touched. To switch now, save, then stop the session "
      + "and open it again."));
  }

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

  const cancel = h("button", "btn", "Cancel");
  cancel.type = "button";
  cancel.addEventListener("click", close);
  const save = h("button", "btn btn--primary", "Save");
  save.type = "button";
  const submit = async (): Promise<void> => {
    save.disabled = true;
    error.textContent = "";
    try {
      await apiJson(`/api/sessions/${encodeURIComponent(name)}/harness`,
        { method: "POST", body: JSON.stringify({ command: pick.value() }) });
      close();
      onDone();
    } catch (err) {
      error.textContent = (err as Error).message;
      save.disabled = false;
    }
  };
  save.addEventListener("click", () => { void submit(); });
  pick.el.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && (e.target as HTMLElement).tagName === "INPUT") { e.preventDefault(); void submit(); }
  });
  foot.append(cancel, save);
  box.append(title, body, foot);
  ov.append(box);
  document.body.append(ov);
  pick.focus();
}
