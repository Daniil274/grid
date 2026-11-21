/**
 * What an edit of a lazy task actually changes.
 *
 * The dialog edits a draft; the task on the server has what was saved when it
 * was planned. Sending the whole draft back would rewrite fields nobody
 * touched - and some of them have side effects on the service (a repeat rule
 * re-opens a series, a deadline is a change note in the task's history). So the
 * dialog sends only what differs, and this module says what that is.
 *
 * Agent, subscription and the optional part are not here on purpose: the
 * service fixes the agent and the account when the task is planned
 * (web_chat/lazy/service.py, `_edited`), and the optional part belongs to the
 * plan's steps. A change of those is a new task, not an edit.
 *
 * Nothing here calls the network or the DOM: the same answers always give the
 * same changes, which is what tests/lazy_task_edit.test.mjs pins.
 */

/** A number of points (or hours) as a number, or null for "no limit". */
function numberOrNull(value) {
  if (value === null || value === undefined || value === "") return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
}

function sameMoment(a, b) {
  const left = a === null || a === undefined ? null : Number(a);
  const right = b === null || b === undefined ? null : Number(b);
  return left === right;
}

/**
 * Whether the draft's repeat rule is the one the task already has.
 *
 * The service keeps an interval in seconds (`Task.repeat`) and a calendar rule
 * in `Task.repeat_calendar`; the form keeps one choice of the two. They are
 * compared by what they mean, not by how they are spelled, so opening the
 * dialog and saving without touching it changes nothing.
 */
function sameSchedule(draft, task) {
  const rule = task.repeat_calendar ?? null;
  const wanted = draft.repeat && draft.repeat.kind ? draft.repeat : null;
  if (wanted) {
    if (!rule || rule.kind !== wanted.kind) return false;
    if (wanted.kind === "weekly" && rule.weekday !== wanted.weekday) return false;
    return rule.time === wanted.time && rule.timezone === wanted.timezone;
  }
  if (rule) return false;
  const hours = numberOrNull(draft.repeat_hours) ?? 0;
  const current = Number(task.repeat || 0) / 3600;
  return Math.abs(hours - current) < 1e-9;
}

/**
 * The `PATCH /api/lazy/tasks/{id}` body for *draft*, or `{}` when nothing moved.
 *
 * Only the fields the service accepts on an edit (`EDITABLE` in
 * web_chat/lazy/service.py) can appear: title, brief, acceptance, deadline,
 * release, size, priority, the task's own budget and its repeat rule.
 */
export function taskChanges(draft, task) {
  const changes = {};
  const title = String(draft.title ?? "").trim();
  if (title && title !== task.title) changes.title = title;
  for (const key of ["brief", "acceptance"]) {
    if (String(draft[key] ?? "") !== String(task[key] ?? "")) changes[key] = String(draft[key] ?? "");
  }
  if (!sameMoment(draft.deadline, task.deadline)) changes.deadline = draft.deadline ?? null;
  if (!sameMoment(draft.not_before, task.not_before)) changes.not_before = draft.not_before ?? null;
  if (draft.size !== task.size) changes.size = draft.size;
  if (draft.priority !== task.priority) changes.priority = draft.priority;
  if (numberOrNull(draft.cap) !== numberOrNull(task.cap)) changes.cap = numberOrNull(draft.cap);
  if (!sameSchedule(draft, task)) {
    changes.repeat_hours = numberOrNull(draft.repeat_hours) ?? 0;
    changes.repeat = draft.repeat ?? null;
  }
  return changes;
}
