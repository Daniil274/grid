/**
 * The active project: the one the rail is filtered to and the one a new chat
 * is created in (web_chat/js/chat.js reads it for `project_id`).
 *
 * The choice is remembered in localStorage and mirrored into `?project=<id>`,
 * so a reload - or a link from the tracker page - lands on the same project.
 * Clearing it (the rail's "No project") forgets it again.
 */

import { h, icon, replace } from "../lib/dom.js";
import { ICONS } from "./icons.js";
import { openProjectShareDialog } from "./project-share-dialog.js";
import { swatchOf } from "./sidebar.js";

/** Where the last active project is remembered, across reloads. */
export const ACTIVE_PROJECT_KEY = "grid:activeProject";

/** The project id remembered from the last visit, or null. */
export function storedProject() {
  try {
    return localStorage.getItem(ACTIVE_PROJECT_KEY) || null;
  } catch {
    return null; // private mode: nothing would survive a reload anyway
  }
}

/** Remember the active project; null forgets it. */
export function rememberProject(id) {
  try {
    if (id) localStorage.setItem(ACTIVE_PROJECT_KEY, id);
    else localStorage.removeItem(ACTIVE_PROJECT_KEY);
  } catch {
    /* private mode: the choice just does not survive a reload */
  }
}

/** Point the address bar at the project, keeping the other query keys. */
export function syncProjectUrl(id) {
  if (typeof history === "undefined" || !history.replaceState || typeof location === "undefined") return;
  const params = new URLSearchParams(location.search);
  if (id) params.set("project", id);
  else params.delete("project");
  const query = params.toString();
  history.replaceState(null, "", query ? `${location.pathname}?${query}` : location.pathname);
}

/** Select a project (`null` = no project). The store's watchers persist it. */
export function setActiveProject(store, id) {
  store.set({ activeProject: id || null });
}

/**
 * "Share project…": publish the active project at its own link, or edit the
 * link it already has (ui/project-share-dialog.js).
 *
 * One place the rest of the app reaches it through, beside the actions that
 * already live here: the rail's menu, and whatever else names a project later.
 * @param {{id: string, title?: string}} project
 * @returns {HTMLDialogElement} the open dialog
 */
export function openProjectShare(project) {
  return openProjectShareDialog({ project });
}

/** Mirror the active project into localStorage and the URL as it changes. */
export function trackActiveProject(store) {
  store.watch(["activeProject"], ({ activeProject }) => {
    rememberProject(activeProject);
    syncProjectUrl(activeProject);
  });
}

/**
 * The line under "New chat" that says where a new chat starts: "in <project>",
 * with the project's swatch and a button to start outside any project instead.
 *
 * @param {{node: HTMLElement, store: object}} options
 * @returns {{render: Function}}
 */
export function createProjectContext({ node, store }) {
  const render = ({ activeProject, projects = [] }) => {
    const project = projects.find((candidate) => candidate.id === activeProject);
    if (!project) {
      node.hidden = true;
      replace(node, "");
      return;
    }
    node.hidden = false;
    replace(
      node,
      h("span.railProject__swatch", { class: `railSwatch--${swatchOf(project.id)}`, "aria-hidden": "true" }),
      h(
        "span.railTarget__text",
        { title: `New chats start in ${project.title}` },
        "in ",
        h("strong", { text: project.title }),
      ),
      h(
        "button.railTarget__clear",
        {
          type: "button",
          title: "Start new chats outside any project",
          "aria-label": "Clear the active project",
          on: { click: () => setActiveProject(store, null) },
        },
        icon(ICONS.close, { size: 12 }),
      ),
    );
  };
  store.watch(["activeProject", "projects"], render);
  return { render };
}
