/**
 * The lazy agents page's dialogs - native <dialog>s: focus stays inside,
 * Escape closes them.
 *
 * - A task: the form, and as it is filled in, where the task would land in
 *   the plan (POST /api/lazy/preview) - before anything is saved. The same
 *   form edits a planned task (PATCH /api/lazy/tasks/{id}): it opens with what
 *   the task holds and sends only what the user changed.
 * - A deadline: the plan as it is, and as it would be with the new deadline
 *   (POST .../preview), with the effect on the other tasks.
 * - The settings: which subscription, how much of each window, how much to
 *   keep free, and the hours that are yours.
 */

import { debounce, h, icon, replace } from "../lib/dom.js";
import { api } from "../net/api.js";
import { ICONS } from "../ui/icons.js";
import {
  STATES, duration, fromLocalInput, hoursSummary, moment, pointsOf, quickDeadlines, toLocalInput, tokens, waitText,
  windowsOf,
} from "./format.js";
import { MISSED_NOTE, REPEAT_CHOICES, REPEAT_HINT, WEEKDAY_OPTIONS, repeatPayload } from "./repeat.js";
import { taskChanges } from "./edit.js";

const nowOf = (state) => state.now + (Date.now() / 1000 - state.loadedAt);

function chip(stateKey) {
  const info = STATES[stateKey] ?? STATES.flexible;
  return h("span.stateChip", { dataset: { tone: info.tone }, title: info.hint }, info.label);
}

function dialogShell(id, title, ...body) {
  const dialog = document.getElementById(id);
  replace(dialog, h("form.lazyDialog__form", { method: "dialog" },
    h("header.lazyDialog__head", {},
      h("h2", { id: `${id}-title`, text: title }),
      h("button.iconBtn", { type: "button", "aria-label": "Close", on: { click: () => dialog.close() } }, icon(ICONS.close, { size: 16 }))),
    ...body));
  dialog.showModal();
  return dialog;
}

function segmented(name, options, value, onChange) {
  return h("div.segmented", { role: "radiogroup", "aria-label": name },
    options.map(([key, label, hint]) => {
      const button = h("button", {
        type: "button", role: "radio", title: hint ?? "", "aria-checked": String(key === value), dataset: { value: key },
        on: {
          click: () => {
            for (const other of button.parentElement.children) other.setAttribute("aria-checked", String(other === button));
            onChange(key);
          },
        },
      }, label);
      return button;
    }));
}

/** An optional moment (the release): a local date and time, or nothing. */
function momentPicker(initial, onChange, noneLabel) {
  const input = h("input.control", { type: "datetime-local", value: toLocalInput(initial) });
  input.addEventListener("change", () => onChange(fromLocalInput(input.value)));
  const none = h("button.chipBtn", { type: "button", on: { click: () => { input.value = ""; onChange(null); } } }, noneLabel);
  return h("div.deadlinePicker", {}, input, h("div.chipRow", {}, none));
}

const releasePicker = (state, initial, onChange) => momentPicker(initial, onChange, "Any time");

/**
 * The task's own weekly points. Empty is no extra limit (the pool's shares
 * still apply) - not zero: 0 is a real zero, and the service honours it.
 */
function capInput(onChange, initial = null) {
  const input = h("input.control", {
    type: "number", min: "0", step: "0.5", inputmode: "decimal", placeholder: "No own limit",
  });
  if (initial !== null && initial !== undefined) input.value = String(initial);
  input.addEventListener("input", () => {
    const raw = String(input.value).trim();
    if (raw === "") return onChange(null, "");
    const value = Number(raw);
    if (!Number.isFinite(value) || value < 0) return onChange(null, "A budget is points per week: a number, or 0.");
    onChange(value, "");
  });
  return input;
}

function deadlinePicker(state, initial, onChange) {
  const input = h("input.control", { type: "datetime-local", value: toLocalInput(initial) });
  input.addEventListener("change", () => onChange(fromLocalInput(input.value)));
  const quick = quickDeadlines(nowOf(state)).map(({ label, t }) => h("button.chipBtn", {
    type: "button", on: { click: () => { input.value = toLocalInput(t); onChange(t); } },
  }, label));
  const none = h("button.chipBtn", { type: "button", on: { click: () => { input.value = ""; onChange(null); } } }, "No deadline");
  return h("div.deadlinePicker", {}, input, h("div.chipRow", {}, quick, none));
}

function planSummary(state, planned, steps, placements, account = null) {
  const now = nowOf(state);
  if (!planned) return h("p.preview__muted", { text: "Fill in the task to see where it lands." });
  const windows = windowsOf(state, account);
  const rows = (placements || []).map((placement) => {
    const step = steps?.find((s) => s.kind === placement.kind);
    return h("li", {},
      h("span.preview__when", { text: moment(placement.start, now) }),
      h("span.preview__what", { text: step?.title ?? placement.kind }),
      h("span.preview__cost", { text: `${pointsOf(placement.cost, windows)} pts` }));
  });
  const finish = planned.finish_at ? `Ready ${moment(planned.finish_at, now)} (${duration(planned.finish_at - now)} from now)` : "No time found in the next two weeks";
  const release = planned.scheduled_release && planned.scheduled_release > now + 60
    ? h("p.preview__wait", { text: `Released ${moment(planned.scheduled_release, now)} - no step starts before it` })
    : null;
  return h("div.preview__plan", {},
    h("div.preview__head", {}, chip(planned.state), h("strong", { text: finish })),
    release,
    planned.wait ? h("p.preview__wait", { text: waitText(planned.wait, now) }) : null,
    rows.length ? h("ol.preview__steps", {}, rows) : null,
    planned.options?.length
      ? h("div.preview__ways", {}, h("p", { text: "To make the deadline:" }),
        h("ul", {}, planned.options.map((option) => h("li", {
          text: option.kind === "deadline" ? `Move it to ${moment(option.change.task.deadline, now)}` : option.text,
        }))))
      : null,
  );
}

function othersSummary(state, others) {
  if (!others?.length) return null;
  const now = nowOf(state);
  return h("div.preview__others", {},
    h("p", { text: "Other tasks change too:" }),
    h("ul", {}, others.map((other) => h("li", {},
      h("strong", { text: other.title }), ": ",
      chip(other.before.state), " → ", chip(other.after.state),
      other.after.finish_at ? ` · ready ${moment(other.after.finish_at, now)}` : ""))));
}

// -- a task: new, or an edit of the planned one --------------------------------------------------
export function openTaskDialog(state, act, task = null) {
  state.loadedAt ??= Date.now() / 1000;
  const editing = Boolean(task);
  // The subscriptions come from the server, which reads them from the configured
  // providers: the page keeps no vendor list of its own, and offers every one the
  // server has - open, or closed with the reason. The settings' subscription first.
  const subscriptions = state.subscriptions ?? [];
  const agentsOf = (key) => state.agents.filter((choice) => choice.account === key && !choice.problem);
  const withAgents = (subscription) => agentsOf(subscription.key).length > 0;
  const offered = [...subscriptions].sort((a, b) =>
    Number(b.key === state.account.key) - Number(a.key === state.account.key)
    || Number(withAgents(b)) - Number(withAgents(a)));
  // An edit opens with what the task holds. Its agent, subscription and the
  // optional part are not editable - the service fixes the first two when the
  // task is planned, and the third belongs to the plan's steps.
  const draft = editing ? {
    title: task.title, brief: task.brief ?? "", acceptance: task.acceptance ?? "",
    deadline: task.deadline ?? null, size: task.size, priority: task.priority,
    system: task.system, agent: task.agent, account: task.account ?? null, cap: task.cap ?? null,
    repeat_hours: 0, repeat: null, not_before: task.not_before ?? null,
  } : {
    title: "", brief: "", acceptance: "", optional: "", deadline: null, size: "M", priority: "normal",
    system: null, agent: null, account: null, cap: null,
    repeat_hours: 0, repeat: null, not_before: null,
  };
  const pick = (subscription) => {
    draft.account = subscription?.key ?? null;
    const first = subscription ? agentsOf(subscription.key)[0] : null;
    draft.system = first?.system ?? null;
    draft.agent = first?.agent ?? null;
  };
  if (!editing) pick(offered.find(withAgents) ?? offered[0] ?? null);
  const preview = h("aside.preview", { "aria-live": "polite" }, h("p.preview__muted", { text: "Fill in the task to see where it lands." }));
  const error = h("p.lazyDialog__error", { role: "alert" });
  const refresh = debounce(async () => {
    if (!draft.system) return;
    const changes = editing ? taskChanges(draft, task) : null;
    if (editing && !Object.keys(changes).length) {
      replace(preview, h("p.preview__muted", { text: "Nothing changed yet." }));
      return;
    }
    try {
      error.textContent = "";
      if (editing) {
        const result = await api.lazyPreview(task.id, changes);
        replace(preview,
          h("h3", { text: "Where it lands after this change" }),
          planSummary(state, result.after, [], [], task.account),
          othersSummary(state, result.others));
        return;
      }
      const result = await api.lazyPreviewNew(draft);
      replace(preview,
        h("h3", { text: "Where it lands" }),
        planSummary(state, result.plan, result.steps, result.placements, draft.account),
        h("p.preview__total", {
          text: `Estimate: ${result.steps.map((step) => `${step.title} ~${tokens(step.tokens)}`).join(" · ")}`,
        }),
        othersSummary(state, result.others));
    } catch (problem) {
      replace(preview, h("p.preview__muted", { text: problem.message }));
    }
  }, 350);
  const field = (label, control, hint) => h("label.field", {}, h("span.field__label", { text: label }), control, hint ? h("span.field__hint", { text: hint }) : null);
  const text = (key, placeholder, area = false) => {
    const control = h(area ? "textarea.control.control--area.control--prose" : "input.control", { placeholder, value: area ? undefined : draft[key] });
    if (area) control.value = draft[key] ?? "";
    control.addEventListener("input", () => { draft[key] = control.value; refresh(); });
    return control;
  };
  const agentSelect = h("select.control", {});
  const agentHint = h("span.field__hint");
  const renderAgents = () => {
    const agents = agentsOf(draft.account);
    replace(agentSelect, ...(agents.length
      ? agents.map((choice) => h("option", {
        value: `${choice.system}/${choice.agent}`,
        selected: choice.system === draft.system && choice.agent === draft.agent,
      }, `${choice.label} · ${choice.system_label}`))
      : [h("option", { value: "", disabled: true, selected: true }, "No agent on this subscription")]));
    const subscription = subscriptions.find((candidate) => candidate.key === draft.account);
    agentHint.textContent = subscription
      ? `Spends your ${subscription.label}${subscription.available ? "" : " - not available now"}.`
      : "Pick a subscription first.";
  };
  renderAgents();
  agentSelect.addEventListener("change", () => {
    [draft.system, draft.agent] = agentSelect.value.split("/");
    renderAgents();
    refresh();
  });
  const subscriptionCards = h("div.accountCards", { role: "radiogroup", "aria-label": "Subscription" },
    ...(offered.length ? offered.map((subscription) => {
      const agents = agentsOf(subscription.key);
      const reason = subscription.problem
        ?? (subscription.available ? null : "No credential for it on this server now.")
        ?? (agents.length ? null : "None of your agents runs on it.");
      const card = h("button.accountCard", {
        type: "button", role: "radio", "aria-checked": String(subscription.key === draft.account),
        disabled: Boolean(reason),
        on: {
          click: () => {
            pick(subscription);
            for (const other of subscriptionCards.children) other.setAttribute("aria-checked", String(other === card));
            renderAgents();
            refresh();
          },
        },
      }, h("strong", { text: subscription.label }),
      h("span", { text: subscription.detail }),
      h("span.accountCard__count", {
        text: reason ?? `${agents.length} agent${agents.length === 1 ? "" : "s"} of yours run on it`,
      }));
      return card;
    }) : [h("p.field__hint", { text: "This server has no subscription a lazy agent can spend." })]));
  const sizes = state.sizes;
  const sizeHint = (size) => {
    const total = Object.entries(sizes[size]).filter(([kind]) => ["scout", "work", "verify"].includes(kind))
      .reduce((sum, [, value]) => sum + value.tokens, 0);
    return `~${tokens(total)} tokens`;
  };

  // How often the task repeats: a period between rounds (an interval, in hours)
  // or a wall time on a local day (daily/weekly) in the user's own zone. They
  // are different rules and the form keeps them apart; a missed slot is skipped.
  // The task's rule as the form's one choice: a calendar rule as stored, an
  // interval in the hours the form speaks (the service keeps seconds), or a
  // single run. An edit opens on the rule it already has.
  const storedRule = task?.repeat_calendar ?? null;
  const storedHours = task && Number(task.repeat) > 0 ? String(Number(task.repeat) / 3600) : "";
  const repeat = {
    choice: storedRule ? storedRule.kind : (storedHours ? "interval" : "once"),
    hours: storedHours,
    time: storedRule?.time ?? "04:00",
    weekday: storedRule?.weekday ?? "mon",
    timezone: storedRule?.timezone || state.settings?.routine?.timezone || Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC",
  };
  const repeatProblem = h("span.field__problem", { role: "alert" });
  const budgetProblem = h("span.field__problem", { role: "alert" });
  const hoursInput = h("input.control", {
    type: "number", min: "1", step: "1", inputmode: "numeric", placeholder: "Hours, for example 36",
  });
  const timeInput = h("input.control", { type: "time", value: repeat.time });
  timeInput.value = repeat.time;
  const weekdaySelect = h("select.control", {},
    WEEKDAY_OPTIONS.map(([key, label]) => h("option", { value: key, selected: key === repeat.weekday }, label)));
  const zoneInput = h("input.control", { value: repeat.timezone, spellcheck: "false", placeholder: "Europe/Moscow" });
  zoneInput.value = repeat.timezone;
  const calendarFields = h("div.repeatPicker__calendar", {},
    h("label.field", {}, h("span.field__label", { text: "At" }), timeInput),
    h("label.field", {}, h("span.field__label", { text: "On" }), weekdaySelect),
    h("label.field", {}, h("span.field__label", { text: "Time zone" }), zoneInput));
  const missedNote = h("span.field__hint", { text: MISSED_NOTE });
  const applyRepeat = () => {
    const chosen = repeatPayload(repeat);
    draft.repeat_hours = chosen.repeat_hours;
    draft.repeat = chosen.repeat;
    hoursInput.hidden = repeat.choice !== "interval";
    calendarFields.hidden = repeat.choice !== "daily" && repeat.choice !== "weekly";
    weekdaySelect.parentElement.hidden = repeat.choice !== "weekly";
    missedNote.hidden = calendarFields.hidden;
    repeatProblem.textContent = chosen.problem;
    refresh();
  };
  for (const control of [hoursInput, timeInput, zoneInput]) {
    control.addEventListener("input", () => {
      repeat.hours = hoursInput.value;
      repeat.time = timeInput.value || "04:00";
      repeat.timezone = zoneInput.value;
      applyRepeat();
    });
  }
  weekdaySelect.addEventListener("change", () => { repeat.weekday = weekdaySelect.value; applyRepeat(); });
  applyRepeat();

  const dialog = dialogShell("task-dialog", editing ? `Edit · ${task.title}` : "New lazy task",
    h("div.lazyDialog__grid", {},
      h("div.lazyDialog__fields", {},
        field("Title", text("title", "Weekly report on the API errors")),
        field("What to do", text("brief", "What the result is, where to look, what to keep in mind", true)),
        field("Done when", text("acceptance", "How to check it: tests pass, the report covers A and B", true),
          "Verification checks exactly this, and its budget is set aside up front."),
        // The agent, the subscription and the optional part are fixed when a
        // task is planned: an edit says what they are instead of pretending to
        // change them.
        editing
          ? h("div.field", {}, h("span.field__label", { text: "Agent" }),
            h("span.field__hint", {
              text: `${task.account_label ?? task.account ?? "Its subscription"} · ${task.agent} · ${task.system}. `
                + "The agent and the subscription are fixed when a task is planned - start a new task to change them.",
            }))
          : [
            field("Optional part", text("optional", "Charts, extra examples - first to go when time runs short"),
              "Kept as a step of its own, dropped first when the deadline is near."),
            h("div.field", {},
              h("span.field__label", { text: "Subscription" }),
              subscriptionCards,
              h("span.field__hint", {
                text: "Every subscription this server has. The task spends only the one picked, planned in its own pool.",
              })),
            h("label.field", {}, h("span.field__label", { text: "Agent" }), agentSelect, agentHint),
          ],
        field("Deadline", deadlinePicker(state, draft.deadline, (t) => { draft.deadline = t; refresh(); }),
          "Leave it open and the task runs whenever there is room."),
        field("Repeat", h("div.repeatPicker", {},
          segmented("Repeat", REPEAT_CHOICES, repeat.choice, (value) => { repeat.choice = value; applyRepeat(); }),
          hoursInput, calendarFields, missedNote, repeatProblem), REPEAT_HINT),
        field("Start no earlier than", releasePicker(state, draft.not_before, (t) => { draft.not_before = t; refresh(); }),
          "A release: no step starts before it, even with room. The deadline says when it must be done."),
        field("Own weekly budget", h("div", {}, capInput((value, problem) => {
          draft.cap = value;
          budgetProblem.textContent = problem;
          refresh();
        }, draft.cap), budgetProblem), "Leave it empty for no extra limit; 0 is a real zero: nothing runs."),
        h("div.field__pair", {},
          field("Size", segmented("Size", [
            ["S", "Small", sizeHint("S")], ["M", "Medium", sizeHint("M")], ["L", "Large", sizeHint("L")],
          ], draft.size, (value) => { draft.size = value; refresh(); }), "The scout corrects it."),
          field("Priority", segmented("Priority", [["low", "Low"], ["normal", "Normal"], ["high", "High"]], draft.priority,
            (value) => { draft.priority = value; refresh(); })))),
      preview),
    error,
    h("footer.lazyDialog__actions", {},
      h("button.btn.btn--ghost", { type: "button", on: { click: () => dialog.close() } }, "Cancel"),
      h("button.btn.btn--primary", {
        type: "button",
        on: {
          click: async () => {
            if (!draft.title.trim()) {
              error.textContent = "Give the task a title.";
              return;
            }
            const chosen = repeatPayload(repeat);
            if (chosen.problem) {
              error.textContent = chosen.problem;
              repeatProblem.textContent = chosen.problem;
              return;
            }
            if (budgetProblem.textContent) {
              error.textContent = budgetProblem.textContent;
              return;
            }
            draft.repeat_hours = chosen.repeat_hours;
            draft.repeat = chosen.repeat;
            if (editing) {
              const changes = taskChanges(draft, task);
              if (!Object.keys(changes).length) {
                error.textContent = "Nothing to change.";
                return;
              }
              // The version the dialog opened on: a step that ran meanwhile
              // must not be overwritten by an edit that did not see it.
              const saved = await act(api.lazyUpdate(task.id, { ...changes, expected_version: task.version }), "Saved");
              if (saved) dialog.close();
              return;
            }
            const next = await act(api.lazyCreate(draft), "Planned");
            if (next) dialog.close();
          },
        },
      }, icon(editing ? ICONS.check : ICONS.plus, { size: 14 }), editing ? "Save" : "Plan it")),
  );
  dialog.querySelector("input")?.focus();
  refresh();
}

// -- a deadline -----------------------------------------------------------------------------------
export function openDeadlineDialog(task, planned, state, act) {
  state.loadedAt ??= Date.now() / 1000;
  const now = nowOf(state);
  let deadline = task.deadline ?? null;
  const before = h("div.compare__side", {},
    h("h3", { text: "Now" }),
    h("p", { text: task.deadline ? `Deadline ${moment(task.deadline, now)}` : "No deadline" }),
    planned ? chip(planned.state) : null,
    planned?.finish_at ? h("p", { text: `Ready ${moment(planned.finish_at, now)}` }) : null);
  const after = h("div.compare__side.compare__side--after", {}, h("h3", { text: "With the change" }), h("p.preview__muted", { text: "Pick a new deadline." }));
  const others = h("div");
  const refresh = debounce(async () => {
    try {
      const result = await api.lazyPreview(task.id, { deadline });
      const next = result.after;
      replace(after,
        h("h3", { text: "With the change" }),
        h("p", { text: deadline ? `Deadline ${moment(deadline, now)}` : "No deadline" }),
        next ? chip(next.state) : null,
        next?.finish_at ? h("p", { text: `Ready ${moment(next.finish_at, now)}` }) : h("p", { text: "No time found in the next two weeks" }),
        next?.late_by ? h("p.compare__late", { text: `${duration(next.late_by)} late` }) : null,
        next?.options?.length
          ? h("ul.compare__ways", {}, next.options.map((option) => h("li", {
            text: option.kind === "deadline" ? `or move it to ${moment(option.change.task.deadline, now)}` : `or: ${option.text.toLowerCase()}`,
          })))
          : null);
      replace(others, othersSummary(state, result.others));
    } catch (problem) {
      replace(after, h("p.preview__muted", { text: problem.message }));
    }
  }, 250);
  const dialog = dialogShell("deadline-dialog", `Deadline · ${task.title}`,
    h("p.lazyDialog__lead", { text: "Changing it replans everything at once; nothing runs any sooner than the budget allows." }),
    deadlinePicker(state, deadline, (t) => { deadline = t; refresh(); }),
    h("div.compare", {}, before, h("span.compare__arrow", { "aria-hidden": "true" }, "→"), after),
    others,
    h("footer.lazyDialog__actions", {},
      h("button.btn.btn--ghost", { type: "button", on: { click: () => dialog.close() } }, "Keep it"),
      h("button.btn.btn--primary", {
        type: "button",
        on: { click: async () => { if (await act(api.lazyUpdate(task.id, { deadline }), "Deadline changed")) dialog.close(); } },
      }, "Change the deadline")));
  if (task.deadline) refresh();
}

// -- the settings ---------------------------------------------------------------------------------
const WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];

/** Hour cells (7 x 24) from minute ranges, and back. */
export function cellsOf(hours) {
  const cells = Array.from({ length: 7 }, () => Array(24).fill(false));
  for (const [day, ranges] of Object.entries(hours || {})) {
    for (const [a, b] of ranges) {
      for (let hour = 0; hour < 24; hour += 1) {
        if (a < (hour + 1) * 60 && b > hour * 60) cells[Number(day)][hour] = true;
      }
    }
  }
  return cells;
}

export function hoursOf(cells) {
  const hours = {};
  cells.forEach((row, day) => {
    const ranges = [];
    let start = null;
    row.forEach((on, hour) => {
      if (on && start === null) start = hour;
      if (!on && start !== null) { ranges.push([start * 60, hour * 60]); start = null; }
    });
    if (start !== null) ranges.push([start * 60, 1440]);
    if (ranges.length) hours[day] = ranges;
  });
  return hours;
}

function hoursGrid(cells, onChange) {
  let painting = null;
  const grid = h("div.hoursGrid", { role: "grid", "aria-label": "Your hours: click or drag to mark them" },
    h("div.hoursGrid__corner"),
    Array.from({ length: 24 }, (_, hour) => h("div.hoursGrid__hour", { text: hour % 3 === 0 ? String(hour).padStart(2, "0") : "" })),
    cells.flatMap((row, day) => [
      h("div.hoursGrid__day", { text: WEEKDAYS[day] }),
      ...row.map((on, hour) => h("button.hoursGrid__cell", {
        type: "button", "aria-pressed": String(on), title: `${WEEKDAYS[day]} ${String(hour).padStart(2, "0")}:00`,
        dataset: { day, hour },
      })),
    ]));
  const set = (cell, value) => {
    cells[Number(cell.dataset.day)][Number(cell.dataset.hour)] = value;
    cell.setAttribute("aria-pressed", String(value));
  };
  grid.addEventListener("pointerdown", (event) => {
    const cell = event.target.closest(".hoursGrid__cell");
    if (!cell) return;
    event.preventDefault();
    painting = cell.getAttribute("aria-pressed") !== "true";
    set(cell, painting);
    grid.setPointerCapture?.(event.pointerId);
  });
  grid.addEventListener("pointermove", (event) => {
    if (painting === null) return;
    const cell = document.elementFromPoint(event.clientX, event.clientY)?.closest?.(".hoursGrid__cell");
    if (cell && grid.contains(cell)) set(cell, painting);
  });
  const stop = () => {
    if (painting !== null) onChange();
    painting = null;
  };
  grid.addEventListener("pointerup", stop);
  grid.addEventListener("pointercancel", stop);
  grid.addEventListener("keydown", (event) => {
    const cell = event.target.closest(".hoursGrid__cell");
    if (cell && (event.key === " " || event.key === "Enter")) {
      event.preventDefault();
      set(cell, cell.getAttribute("aria-pressed") !== "true");
      onChange();
    }
  });
  return grid;
}

function slider(label, value, max, onChange, hint) {
  const output = h("output.slider__value", { text: `${value}%` });
  const input = h("input.slider__input", { type: "range", min: "0", max: String(max), step: "0.5", value: String(value) });
  input.addEventListener("input", () => {
    output.textContent = `${input.value}%`;
    onChange(Number(input.value));
  });
  return h("label.slider", {}, h("span.slider__label", { text: label }), input, output, hint ? h("span.field__hint", { text: hint }) : null);
}

export function openSettingsDialog(state, act) {
  const settings = structuredClone(state.settings);
  const cells = cellsOf(settings.routine.hours);
  // The subscriptions are the server's, not a list kept here: a provider it has
  // open for this user appears by itself, and one it lacks never does.
  const offered = state.subscriptions ?? [];
  const countOf = (key) => state.agents.filter((choice) => choice.account === key && !choice.problem).length;
  if (offered.length && !offered.some((subscription) => subscription.key === settings.account)) {
    settings.account = offered[0].key;
  }
  const selected = () => offered.find((subscription) => subscription.key === settings.account);
  const summary = h("p.field__hint", { text: hoursSummary(settings.routine.hours) });
  // Capacity fields follow the windows the subscriptions name themselves: a
  // subscription with three windows gets three, and none keeps a fixed pair.
  const quietWindows = () => {
    const seen = new Map();
    for (const subscription of offered) {
      if (subscription.reports_windows !== false) continue;
      for (const window of subscription.windows ?? []) seen.set(window.name, window.label);
    }
    return [...seen].map(([name, label]) => ({ name, label }));
  };
  const capacityInputs = () => quietWindows().map(({ name, label }) => {
    const input = h("input.control", {
      type: "number", min: "100000", step: "100000", value: String(settings.capacity_tokens[name] ?? 6_000_000),
    });
    input.addEventListener("change", () => {
      settings.capacity_tokens[name] = Number(input.value) || settings.capacity_tokens[name];
    });
    return h("label.field", {}, h("span.field__label", { text: `${label}, tokens` }), input);
  });
  const capacity = h("div.capacity", { hidden: selected()?.reports_windows !== false || !quietWindows().length },
    h("p.field__hint", {
      text: "This subscription reports nothing about its limits. Say how many tokens fill each window, and use is counted against that.",
    }),
    h("div.field__pair", {}, capacityInputs()));
  const accountCards = h("div.accountCards", { role: "radiogroup", "aria-label": "Subscription" },
    ...(offered.length ? offered.map((subscription) => {
      const count = countOf(subscription.key);
      const card = h("button.accountCard", {
        type: "button", role: "radio", "aria-checked": String(settings.account === subscription.key),
        disabled: !subscription.available && settings.account !== subscription.key,
        on: {
          click: () => {
            settings.account = subscription.key;
            for (const other of accountCards.children) other.setAttribute("aria-checked", String(other === card));
            capacity.hidden = subscription.reports_windows;
            paintAllowances();
          },
        },
      }, h("strong", { text: subscription.label }), h("span", { text: subscription.detail }),
      h("span.accountCard__count", {
        text: subscription.problem ?? (count ? `${count} agent${count === 1 ? "" : "s"} of yours run on it` : "None of your agents runs on it"),
      }));
      return card;
    }) : [h("p.field__hint", { text: "This server has no subscription a lazy agent can spend." })]));
  // The sliders follow the windows the chosen subscription names itself - two,
  // three or one. A window the state reports brings its own share and safety,
  // so nothing here knows a window by name.
  const allowance = (name, label) => {
    const known = state.windows?.[name] ?? {};
    settings.allowances[name] ??= { share: known.share ?? 10, safety: known.safety ?? 5 };
    const value = settings.allowances[name];
    return h("fieldset.allowance", {},
      h("legend", { text: label }),
      slider("Agents may use", value.share, 50, (next) => { value.share = next; },
        "Of each period, for all lazy tasks together."),
      slider("Keep free for you", value.safety, 40, (next) => { value.safety = next; },
        "On top of what you are expected to use."));
  };
  // Redrawn when another subscription is picked: its windows are its own.
  const allowancesHost = h("div.field__pair");
  const paintAllowances = () => {
    const windows = windowsOf(state, settings.account);
    replace(allowancesHost, ...(windows.length
      ? windows.map(({ name, label }) => allowance(name, label))
      : [h("p.field__hint", { text: "This subscription names no window for the agents to share." })]));
  };
  paintAllowances();
  const toggle = (key, label, hint) => {
    const input = h("input", { type: "checkbox", checked: settings[key] });
    input.addEventListener("change", () => { settings[key] = input.checked; });
    return h("label.toggle", {}, input, h("span.toggle__track"), h("span.toggle__text", {}, h("strong", { text: label }), h("span", { text: hint })));
  };
  const tz = h("input.control", { value: settings.routine.timezone, spellcheck: "false" });
  const preset = (label, hours) => h("button.chipBtn", {
    type: "button",
    on: {
      click: () => {
        const fresh = cellsOf(hours);
        fresh.forEach((row, day) => row.forEach((on, hour) => { cells[day][hour] = on; }));
        replace(gridHost, hoursGrid(cells, changed));
        changed();
      },
    },
  }, label);
  const changed = () => { summary.textContent = hoursSummary(hoursOf(cells)); };
  const gridHost = h("div.hoursGrid__host", {}, hoursGrid(cells, changed));

  const dialog = dialogShell("settings-dialog", "Lazy agents · settings",
    h("section.settingsBlock", {}, h("h3", { text: "Subscription" }), accountCards, capacity),
    h("section.settingsBlock", {},
      h("h3", { text: "How much the agents may take" }),
      allowancesHost),
    h("section.settingsBlock", {},
      h("h3", { text: "Your hours" }),
      h("p.field__hint", { text: "When the subscription is yours: no step starts in them, and each step ends before they begin." }),
      h("div.chipRow", {},
        preset("Work days 10–19", Object.fromEntries([0, 1, 2, 3, 4].map((day) => [day, [[600, 1140]]]))),
        preset("Every day 9–23", Object.fromEntries([0, 1, 2, 3, 4, 5, 6].map((day) => [day, [[540, 1380]]]))),
        preset("None", {})),
      gridHost, summary,
      h("label.field", {}, h("span.field__label", { text: "Time zone" }), tz)),
    h("section.settingsBlock", {},
      toggle("yield_to_user", "Yield when I start working", "A running step stops at a safe point when you start a turn of your own; it continues later.")),
    h("footer.lazyDialog__actions", {},
      h("button.btn.btn--ghost", { type: "button", on: { click: () => dialog.close() } }, "Cancel"),
      h("button.btn.btn--primary", {
        type: "button",
        on: {
          click: async () => {
            settings.routine = { timezone: tz.value.trim() || "UTC", hours: hoursOf(cells) };
            if (await act(api.lazySettings(settings), "Settings saved")) dialog.close();
          },
        },
      }, "Save")),
  );
}
