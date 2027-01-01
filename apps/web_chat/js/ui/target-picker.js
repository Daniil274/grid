/**
 * Where a chat's work happens: this server, or one of the user's computers - and,
 * on a computer, in which folder (web_chat/devices_api.py, core/devices/execution.py).
 *
 * The two chips sit beside the route chip and answer two different questions:
 * *who* works on the message (the route) and *where the tools act* (the target).
 * `Cloud` is the server, its workspace and containers, and needs no second
 * choice; a device brings a folder with it, so the folder chip appears only then.
 *
 * The folder picker walks the device's own disk through
 * `GET /api/devices/{id}/dirs`: the node answers with the folder's path, its
 * subfolders, its parent, the bookmarks and the roots (drives on Windows), so a
 * path is never guessed from the browser's side.
 *
 * A choice is the user's, never a model's: everything here goes through the
 * store and a `change` callback the chat controller sends to the server.
 */

import { debounce, h, icon, replace } from "../lib/dom.js";
import { ICONS } from "./icons.js";
// Where the work happens, and the folder each target was left in: the memory
// that lets `node -> Cloud -> node` come back to the user's folder rather than
// to the one the node booted in (lib/execution.js).
import {
  CLOUD,
  folderName,
  pathSegments,
  resolveWorkdir,
  targetOf,
} from "../lib/execution.js";

/** Two paths name the same folder: case, separator and trailing slash aside. */
const samePath = (a, b) => {
  // Trailing separators go, the root stays: "/" and "C:\" are folders like any
  // other, and stripping their only separator would leave "" - which is "no
  // folder at all" here, so the chat would never see it as the one it is in.
  const clean = (value) => {
    const text = String(value ?? "").trim().replace(/\\/g, "/");
    if (text === "") return "";
    const bare = text.replace(/\/+$/, "");
    return bare === "" ? "/" : bare;
  };
  const left = clean(a);
  return left !== "" && left.toLowerCase() === clean(b).toLowerCase();
};

/** One line that installs the node and pairs it, per platform, *code* included. */
function installers(origin, code) {
  return {
    linux: `curl -fsSL ${origin}/node/install.sh | sh -s -- ${code}`,
    windows: `iwr -UseBasicParsing ${origin}/node/install.ps1?code=${code} | iex`,
    // cmd.exe has no pipe-into-a-shell and its curl is a plain file fetcher:
    // the line downloads the exe itself and runs the same install subcommand.
    windowsCmd: `md "%LOCALAPPDATA%\\grid-node" 2>nul & curl -fsSL -o "%LOCALAPPDATA%\\grid-node\\grid-node.exe" ${origin}/node/bin/grid-node-windows-amd64.exe && "%LOCALAPPDATA%\\grid-node\\grid-node.exe" install --server ${origin} --pair ${code}`,
  };
}

/**
 * A row of the folder list: the name opens the folder, `Use` picks it. The
 * folder the chat already works in says so - its button reads "Using" and is
 * not a second way to ask for what is already true.
 */
function folderRow(entry, { onOpen, onUse, current = false }) {
  const path = entry.path || entry.name;
  return h(
    "div.workdirRow",
    { class: current ? "is-current" : "" },
    h(
      "button.workdirRow__open",
      { type: "button", title: path, on: { click: () => onOpen(path) } },
      icon(ICONS.folder, { size: 14 }),
      h("span.workdirRow__name", { text: entry.name || folderName(path) }),
    ),
    h("button.workdirRow__use", {
      type: "button",
      text: current ? "Using" : "Use",
      class: current ? "is-current" : "",
      disabled: current,
      title: current ? `This chat already works in ${path}` : `Work in ${path}`,
      on: { click: () => onUse(path) },
    }),
  );
}

/** One choice of the target list, in the route picker's own shape. */
function option({ iconPath, title, description, meta, active, onPick }) {
  return h(
    "button.routeOption",
    {
      type: "button",
      class: active ? "is-active" : "",
      title: description || null,
      on: { click: onPick },
    },
    h(
      "span.routeOption__top",
      {},
      h(
        "span.routeOption__head",
        {},
        iconPath ? icon(iconPath, { size: 14, className: "routeOption__icon" }) : null,
        h("span.routeOption__title", { text: title }),
      ),
      active ? icon(ICONS.check, { size: 14, className: "routeOption__check" }) : null,
    ),
    description ? h("span.routeOption__desc", { text: description }) : null,
    meta ? h("span.routeOption__meta", { text: meta }) : null,
  );
}

/**
 * @param {object} nodes the chips and popovers this picker drives
 * @param {object} store the app store (`executionTarget`, `executionWorkdir`, `devices`)
 * @param {object} api the REST client (devices, deviceDirs)
 * @param {(selection: {target: string, workdir: string}) => void} onChange the user moved the target
 * @param {(message: string) => void} [onCopied] say that a command was copied
 */
export function createTargetPicker({ nodes, store, api, onChange, onCopied }) {
  const { button, nameNode, metaNode, popover, list, folder } = nodes;
  // The chip's own glyph: a cloud on the server, a screen on a computer. The
  // first render paints it from the state itself - `paintIcons` in js/main.js
  // has already filled the markup in, and that glyph is simply replaced.
  const iconNode = button.querySelector(".routeChip__icon");
  let chipMode = "";

  // The chip drives the popover: it names it (aria-controls) and reports its
  // state (aria-expanded), the popover itself is focusable and holds the menu.
  button.setAttribute("aria-controls", popover.id);
  button.setAttribute("aria-expanded", "false");
  popover.setAttribute("tabindex", "-1");
  folder.button.setAttribute("aria-controls", folder.popover.id);
  folder.button.setAttribute("aria-expanded", "false");
  folder.popover.setAttribute("tabindex", "-1");

  const origin = `${location.protocol}//${location.host}`;

  /** Open one popover, closing the other: two open menus make no sense. */
  function menu(chip, panel, { onOpen, onClose } = {}) {
    const options = () => [...panel.querySelectorAll(".routeOption, .workdirRow__open, .workdirBookmark")];
    const focusFirst = () => (options()[0] ?? panel).focus();
    return {
      panel,
      chip,
      isOpen: () => panel.classList.contains("is-open"),
      open() {
        this.closeOther?.();
        panel.classList.add("is-open");
        chip.setAttribute("aria-expanded", "true");
        onOpen?.();
        focusFirst();
      },
      close({ restoreFocus = panel.contains(document.activeElement) } = {}) {
        if (!panel.classList.contains("is-open")) return;
        panel.classList.remove("is-open");
        chip.setAttribute("aria-expanded", "false");
        onClose?.();
        if (restoreFocus) chip.focus();
      },
      toggle() {
        if (this.isOpen()) this.close({ restoreFocus: true });
        else this.open();
      },
    };
  }

  // -- connecting a computer from right here ---------------------------------
  // A pairing code lives ten minutes and is spent once, so a fresh one is
  // asked for every time the popover opens and filled into the one line
  // itself; the code never has to be fetched anywhere else.
  async function offerPairingCode() {
    nodes.connectLinux.textContent = "Loading…";
    nodes.connectWindows.textContent = "Loading…";
    nodes.connectWindowsCmd.textContent = "Loading…";
    try {
      const { code } = await api.newPairing();
      const lines = installers(origin, code);
      nodes.connectLinux.textContent = lines.linux;
      nodes.connectWindows.textContent = lines.windows;
      nodes.connectWindowsCmd.textContent = lines.windowsCmd;
    } catch (error) {
      const text = error.message || "Pairing is unavailable on this server.";
      nodes.connectLinux.textContent = text;
      nodes.connectWindows.textContent = text;
      nodes.connectWindowsCmd.textContent = text;
    }
  }

  // The list is read while the popover is open, so a computer that connects
  // while the user watches appears in it at once (web_chat/devices_api.py).
  let devicesPoll = null;

  async function readDevices() {
    try {
      const answer = await api.devices();
      if (nodes.connectSection) nodes.connectSection.hidden = answer.pairing === false;
      const devices = Array.isArray(answer.devices) ? answer.devices : [];
      // A quiet poll must not rebuild the list under the user's fingers.
      if (JSON.stringify(devices) !== JSON.stringify(store.get().devices)) store.set({ devices });
    } catch {
      // The server was out of reach this tick; the next one tries again.
    }
  }

  function watchDevices(start) {
    if (start) {
      void readDevices();
      devicesPoll = setInterval(() => void readDevices(), 3000);
    } else if (devicesPoll !== null) {
      clearInterval(devicesPoll);
      devicesPoll = null;
    }
  }

  const targetMenu = menu(button, popover, {
    onOpen: () => {
      void offerPairingCode();
      watchDevices(true);
    },
    onClose: () => watchDevices(false),
  });
  const folderMenu = menu(folder.button, folder.popover);
  targetMenu.closeOther = () => folderMenu.close({ restoreFocus: false });
  folderMenu.closeOther = () => targetMenu.close({ restoreFocus: false });

  function closeAll() {
    targetMenu.close({ restoreFocus: false });
    folderMenu.close({ restoreFocus: false });
  }

  const deviceIn = (state) =>
    (state.devices || []).find((device) => targetOf(device) === state.executionTarget) ?? null;

  // -- the target chip and its list -----------------------------------------

  /**
   * A name is written whole or not at all: a chip that cuts it in the middle
   * names nothing, so the text goes and the glyph stays, with the name in the
   * title. The measurement happens while the name is still shown - hidden text
   * measures zero - so the class is dropped first and laid on again after.
   */
  function fitName() {
    button.classList.remove("is-compact");
    if (nameNode.scrollWidth > nameNode.clientWidth + 1) button.classList.add("is-compact");
  }

  // The folder's name follows the same rule as the device's: written whole
  // or not at all - a clipped name names nothing, the glyph stays a button.
  function fitFolderName() {
    folder.button.classList.remove("is-compact");
    if (folder.nameNode.scrollWidth > folder.nameNode.clientWidth + 1) folder.button.classList.add("is-compact");
  }

  function renderChip(state) {
    const device = deviceIn(state);
    const mode = device ? "device" : "cloud";
    if (mode !== chipMode) {
      chipMode = mode;
      if (iconNode) replace(iconNode, icon(device ? ICONS.monitor : ICONS.cloud, { size: 16 }));
    }
    const folderPath = device ? resolveWorkdir(state, targetOf(device)) : "";
    const folderLabel = folderPath ? folderName(folderPath) : "";
    // The bar does not spell a path. The one a device reports is the folder it
    // started in - `/root/GridWorkspace` for a node run as a service - so it
    // read as somebody else's machine; printed beside the chip's name it also
    // pushed both chips into their glyphs (is-compact below). The folder's own
    // name is what the chip is for; the full path lives in the picker it opens.
    const title = device
      ? `The tools act on ${device.name}`
      : "The tools act on this server, in the chat's workspace";
    if (device) {
      nameNode.textContent = device.name;
      metaNode.textContent = device.platform || device.kind || "device";
      button.dataset.mode = "device";
    } else {
      nameNode.textContent = "Cloud";
      metaNode.textContent = "Tools act on this server";
      button.dataset.mode = "cloud";
    }
    // The title is also the chip's name while the text is hidden.
    button.title = title;
    button.setAttribute("aria-label", `Where this chat's tools act: ${title}`);
    // A folder is a device's folder: on the server the workspace says it.
    folder.button.hidden = !device;
    if (device) {
      folder.nameNode.textContent = folderLabel || "Choose a folder";
      folder.button.title = folderLabel
        ? `This chat works in ${folderLabel} on ${device.name}`
        : `Choose the folder this chat works in on ${device.name}`;
    }
    // Compacting one chip frees width for the other: fit both until they
    // settle, or a long route name would compact a chip that would fit.
    for (let round = 0; round < 3; round++) {
      const was = [button.classList.contains("is-compact"), folder.button.classList.contains("is-compact")];
      fitName();
      fitFolderName();
      if (was[0] === button.classList.contains("is-compact") && was[1] === folder.button.classList.contains("is-compact")) break;
    }
  }

  function renderList(state) {
    const devices = state.devices || [];
    const options = [
      option({
        iconPath: ICONS.cloud,
        title: "Cloud",
        description: "Files, search and commands run on this Grid server, in the chat's workspace.",
        meta: "the server · its workspace",
        active: !deviceIn(state),
        // Only the target moves: the folder the chat worked in on its device is
        // kept (web_chat/space.set_execution_target), so bringing the chat back
        // to the server never erases where it was, and returning restores it.
        onPick: () => pick({ target: CLOUD }),
      }),
      ...devices.map((device) =>
        option({
          iconPath: ICONS.monitor,
          title: device.name,
          description: `Files, search and commands run on this device (${device.kind || "device"}). Anything outside its folder is put to you first.`,
          // No folder here either: it is the one the node started in, and the
          // folder this chat works in is the chip's to say once it is chosen.
          meta: [device.platform, device.kind, (device.capabilities || []).join(", ")]
            .filter(Boolean)
            .join(" · "),
          active: targetOf(device) === state.executionTarget,
          // Nor does a device carry the folder of another one: this machine
          // opens where *it* was left. A POSIX path sent to a Windows node is
          // no folder at all, and the user's own folder must not be replaced by
          // the one the node booted in.
          onPick: () => pick({ target: targetOf(device) }),
        }),
      ),
    ];
    if (!devices.length) {
      options.push(
        h("p.routeHint", {
          text: "No computer is connected yet. Run one line from below on the computer; it appears here as soon as it connects.",
        }),
      );
    }
    replace(list, options);
  }

  function pick(selection) {
    closeAll();
    onChange(selection);
  }

  // -- the folder popover ----------------------------------------------------
  /** What the device last answered about one folder (web_chat/devices_api.py). */
  let listing = null;
  let loading = 0;
  // Which device the listing on screen belongs to, and the folder the chat had
  // there when it was read: a tick of the device poll, a resize or a rename must
  // not pull the user out of the folder they are browsing, while another device
  // - or the same one, pointed elsewhere - is another read.
  let shownTarget = "";
  let shownWorkdir = "";
  // The folder the crumbs name: what was asked for, which is the chat's own
  // folder before the node has answered as well. The list may still be on its
  // way, but where the chat works is never a mystery.
  let shownPath = "";

  const status = (text, tone = "") => {
    folder.status.textContent = text;
    folder.status.dataset.tone = tone;
    folder.status.hidden = !text;
  };

  /**
   * Why a folder could not be read, in the user's words.
   *
   * 409 is the node being busy with a chat - a lease of a few minutes that a
   * running turn keeps renewing (core/devices/hub.py). The picker borrows the
   * device instead of asking for a lease of its own, so this should not be
   * seen any more; saying what it means beats a bare refusal either way.
   */
  const readError = (error) => {
    const text = error?.message || "The folders could not be read.";
    return error?.status === 409
      ? `The computer is busy with a chat right now (${text}). Try Refresh in a moment.`
      : text;
  };

  /**
   * The path as crumbs that wrap, never as a line that is cut off.
   *
   * The bar used to be one flex row: Up, the path with `text-overflow: ellipsis`
   * and `min-width: 0`, Refresh and "Use this folder". On a phone the buttons
   * took all but ~100px, and the ellipsis cut the *end* - the part a person
   * reads to know where they are - so the bar said "/root/Gri…". Here the path
   * owns its row, wraps, shows every segment whole, and each segment is a jump:
   * click "GridWorkspace" and the picker reads that folder.
   */
  function renderCrumbs(path) {
    const crumbs = pathSegments(path);
    folder.path.title = path || "";
    folder.path.dataset.path = path || "";
    if (!crumbs.length) {
      replace(folder.path, h("span.workdirPath__none", { text: "…" }));
      return;
    }
    replace(
      folder.path,
      crumbs.map((crumb, index) => {
        const current = index === crumbs.length - 1;
        return h(
          "span.workdirPath__crumb",
          {},
          index ? h("span.workdirPath__sep", { text: "▸", "aria-hidden": "true" }) : null,
          current
            ? h("span.workdirPath__seg.is-current", { text: crumb.label, title: crumb.path })
            : h("button.workdirPath__seg", {
                type: "button",
                text: crumb.label,
                title: `Open ${crumb.path}`,
                class: crumb.root ? "workdirPath__seg--root" : "",
                on: { click: () => void load(crumb.path) },
              }),
        );
      }),
    );
  }

  /** The folder the chat works in on the device on screen, as the chat has it. */
  function activeWorkdir(state = store.get()) {
    const device = deviceIn(state);
    return device ? resolveWorkdir(state, targetOf(device)) : "";
  }

  /**
   * Say, before the click, whether the folder being browsed is already the
   * chat's - the main button says what it will do ("Use this folder") or what
   * is true ("Using this folder"), and a line above it names the folder the
   * chat really works in, so browsing and working are never confused.
   */
  function renderActive(state = store.get()) {
    const active = activeWorkdir(state);
    const browsing = listing?.path || shownPath || listing?.workdir || "";
    const here = Boolean(browsing) && samePath(browsing, active);
    folder.path.dataset.active = String(here);
    if (folder.use) {
      folder.use.dataset.active = String(here);
      folder.use.disabled = here;
      folder.use.textContent = here ? "Using this folder" : "Use this folder";
      folder.use.title = here
        ? "This chat already works in this folder"
        : "Have this chat work in the folder shown";
    }
    if (folder.hint) {
      const device = deviceIn(state);
      folder.hint.textContent = !device
        ? "Choose a device first."
        : here
          ? "This chat works here."
          : active
            ? `This chat works in ${folderName(active) || active} — browse freely, then use the folder you want.`
            : "This chat works in the folder the device started in.";
      folder.hint.title = active;
      folder.hint.dataset.active = String(here);
    }
  }

  function renderListing() {
    const answer = listing;
    if (!answer) {
      // The path is known before the list is: the chat's folder, or the one
      // just asked for. "Choose a device first" is only true without a device.
      replace(folder.list, h("p.routeHint", {
        text: deviceIn(store.get()) ? "Reading the folders…" : "Choose a device first.",
      }));
      renderCrumbs(shownPath);
      renderActive();
      return;
    }
    renderCrumbs(answer.path || shownPath || answer.workdir || "");
    renderActive();
    replace(
      folder.list,
      answer.detail
        ? h("p.routeHint", { text: answer.detail })
        : answer.dirs?.length
          ? answer.dirs.map((entry) =>
              folderRow(entry, {
                onOpen: (path) => void load(path),
                onUse: (path) => use(path),
                current: samePath(entry.path, activeWorkdir()),
              }),
            )
          : h("p.routeHint", { text: "No subfolder here. Create one below, or type a path." }),
    );
    replace(folder.bookmarks, [
      ...(answer.workdir
        ? [
            h("button.workdirBookmark", {
              type: "button",
              text: "Device folder",
              title: answer.workdir,
              on: { click: () => void load(answer.workdir) },
            }),
          ]
        : []),
      ...(answer.bookmarks || []).map((bookmark) =>
        h("button.workdirBookmark", {
          type: "button",
          text: bookmark.name || folderName(bookmark.path),
          title: bookmark.path || "",
          on: { click: () => void load(bookmark.path) },
        }),
      ),
      ...(answer.roots || []).map((root) =>
        h("button.workdirBookmark.workdirBookmark--root", {
          type: "button",
          text: root.name || root.path || String(root),
          title: root.path || "",
          on: { click: () => void load(root.path || String(root)) },
        }),
      ),
    ]);
  }

  /**
   * Read one folder of the device. Answers are matched to the last request, so
   * a slow listing of a folder the user already left cannot draw over it.
   */
  async function load(path) {
    const device = deviceIn(store.get());
    if (!device) return;
    const asked = ++loading;
    // The folder is named at once - the chat's own, or the one the user just
    // asked for - so the bar never shows "…" while the node is answering, and
    // "Use this folder" already has a folder to use.
    shownPath = String(path || "").trim() || shownWorkdir;
    // A folder that was never read has no rows: the last one's must not pass
    // for this one's (they are another folder, and possibly another device).
    if (!listing || !samePath(listing.path, shownPath)) listing = null;
    status("Reading the folders…");
    renderCrumbs(shownPath);
    renderActive();
    renderListing();
    try {
      const answer = await api.deviceDirs(device.device, shownPath || "");
      if (asked !== loading) return;
      listing = answer;
      shownPath = answer.path || shownPath;
      status("");
      renderListing();
    } catch (error) {
      if (asked !== loading) return;
      // Nothing of the previous folder stays on screen as if it were this one:
      // an empty popover is a folder with no subfolders, a failed read is not.
      listing = null;
      const text = readError(error);
      replace(folder.list, h("p.routeHint", { text }));
      renderCrumbs(shownPath);
      renderActive();
      status(text, "error");
    }
  }

  /** Point the chat at *path* on the device it is already on. */
  function use(path) {
    const state = store.get();
    const device = deviceIn(state);
    const chosen = String(path || "").trim();
    // A press that does nothing is a broken button: say what is missing.
    if (!device) {
      status("Choose a computer first.", "error");
      return;
    }
    if (!chosen) {
      status("Choose a folder first, or type its path below.", "error");
      return;
    }
    status("");
    closeAll();
    onChange({ target: targetOf(device), workdir: chosen });
  }

  // -- wiring ----------------------------------------------------------------
  button.addEventListener("click", (event) => {
    event.stopPropagation();
    if (targetMenu.isOpen()) targetMenu.close({ restoreFocus: true });
    else {
      renderList(store.get());
      targetMenu.open();
    }
  });
  folder.button.addEventListener("click", (event) => {
    event.stopPropagation();
    if (folderMenu.isOpen()) {
      folderMenu.close({ restoreFocus: true });
      return;
    }
    folderMenu.open();
    const state = store.get();
    // The popover opens where the chat works, not at the root: the folder the
    // user chose on this device, or the one the node started in. The path is
    // named before the first row arrives (see load), so the bar and "Use this
    // folder" are never an empty "…" while the node answers.
    shownTarget = state.executionTarget;
    shownWorkdir = activeWorkdir(state);
    shownPath = shownWorkdir;
    renderCrumbs(shownPath);
    renderActive(state);
    void load(shownWorkdir);
  });

  for (const panel of [popover, folder.popover]) {
    panel.addEventListener("click", (event) => event.stopPropagation());
    panel.addEventListener("keydown", (event) => {
      if (event.key === "Escape") {
        event.stopPropagation();
        closeAll();
        return;
      }
      if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) return;
      const items = [...panel.querySelectorAll(".routeOption, .workdirRow__open, .workdirBookmark")];
      if (!items.length) return;
      event.preventDefault();
      if (event.key === "Home") return items[0].focus();
      if (event.key === "End") return items[items.length - 1].focus();
      const at = items.indexOf(document.activeElement);
      items[(at + (event.key === "ArrowDown" ? 1 : -1) + items.length) % items.length].focus();
    });
  }

  folder.up.addEventListener("click", () => {
    const here = listing?.path || shownPath;
    if (listing?.parent) void load(listing.parent);
    else if (here) {
      // A node that names no parent still has one: ask for its folder's own.
      const path = String(here).replace(/[\\/]+$/, "");
      const parent = path.replace(/[\\/][^\\/]+$/, "");
      if (parent && parent !== path) void load(parent);
    }
  });
  folder.reload.addEventListener("click", () => void load(listing?.path || shownPath || shownWorkdir));
  // The folder on screen, whether or not its list has arrived: the chat's own
  // folder is already known when the popover opens.
  folder.use.addEventListener("click", () => use(listing?.path || shownPath || shownWorkdir));
  folder.newForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const device = deviceIn(store.get());
    const name = folder.newInput.value.trim();
    if (!device) {
      status("Choose a computer first.", "error");
      return;
    }
    if (!name) {
      status("Name the folder first.", "error");
      return;
    }
    try {
      // The node makes the folder and answers with the listing it is in.
      listing = await api.makeDeviceDir(device.device, listing?.path || shownPath || shownWorkdir || "", name);
      folder.newInput.value = "";
      shownPath = listing.path || shownPath;
      status("");
      renderListing();
    } catch (error) {
      status(readError(error), "error");
    }
  });
  folder.pathForm.addEventListener("submit", (event) => {
    event.preventDefault();
    const path = folder.pathInput.value.trim();
    if (path) void load(path);
  });

  // The copy buttons copy what the lines say now: the code in them is fresh
  // from the server, not the one a page load once brought.
  for (const [line, copy] of [
    [nodes.connectLinux, nodes.copyLinux],
    [nodes.connectWindows, nodes.copyWindows],
    [nodes.connectWindowsCmd, nodes.copyWindowsCmd],
  ]) {
    copy.addEventListener("click", async () => {
      const text = line.textContent;
      if (!text || text === "Loading…") return;
      try {
        await navigator.clipboard.writeText(line.textContent);
        onCopied?.("Installer command copied");
      } catch {
        onCopied?.("Select the command and copy it");
      }
    });
  }

  // The path is the one thing a person needs in another window - a terminal, a
  // chat - and a path cut to "/root/Gri…" is not it: the crumbs wrap instead,
  // and this copies the whole of it.
  folder.copy?.addEventListener("click", async () => {
    const path = listing?.path || shownPath || listing?.workdir || "";
    if (!path) return;
    try {
      await navigator.clipboard.writeText(path);
      onCopied?.("Folder path copied");
    } catch {
      status("Select the path and copy it", "error");
    }
  });

  document.addEventListener("click", () => closeAll());
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && (targetMenu.isOpen() || folderMenu.isOpen())) closeAll();
  });

  store.watch(["executionTarget", "executionWorkdir", "executionWorkdirs", "devices"], (state) => {
    renderChip(state);
    renderList(state);
    const device = deviceIn(state);
    if (!device) {
      // No device, no folder: the popover has nothing to browse.
      listing = null;
      shownTarget = "";
      shownWorkdir = "";
      shownPath = "";
      return;
    }
    // A listing is about one device and the folder the chat had there: another
    // target, or the same one pointed somewhere else, is another read.
    const target = targetOf(device);
    const wanted = resolveWorkdir(state, target);
    const moved = target !== shownTarget || wanted !== shownWorkdir;
    shownTarget = target;
    shownWorkdir = wanted;
    // Closed, the popover follows the chat; open, it stays where the user is
    // browsing, and only a real move pulls it back (load below).
    if (!folderMenu.isOpen()) shownPath = wanted;
    if (moved && folderMenu.isOpen()) void load(wanted);
  });

  // The chip is only as wide as the viewport allows (`max-width: 46vw` in
  // styles/layout.css), so a resize can make a name that fitted stop fitting.
  window.addEventListener("resize", debounce(() => renderChip(store.get()), 120));
  // A name measured in the fallback font may stop fitting once the real one
  // lands, so the check runs again when the fonts are ready.
  document.fonts?.ready.then(() => renderChip(store.get())).catch(() => {});

  return { close: closeAll, refresh: () => renderList(store.get()) };
}
