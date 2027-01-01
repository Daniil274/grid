/**
 * Гонзо А как постоянная регрессия порядка live/hydrate.
 *
 * Те же 16 сценариев, что прогонялись изолированной пробой: перестановки
 * доставки публичных реплик завершившегося исполнителя и шагов основного
 * агента (P0-P8, B0-B3, S1-S3). Для каждого сценария сравниваются три
 * видимые структуры: live (кадры в порядке доставки), stored (apply событий
 * + hydrate по трейсу) и ожидаемая хронология по `at_ms`.
 *
 * Инвариант: live == stored == ожидаемая хронология для ЛЮБОЙ доставки
 * полных кадров, включая перестановки внутри FIFO-потока. Размещение
 * определяется штампами (`at_ms`, при равных временах — номером s<N> из id
 * шага), а не порядком прибытия: сегмент выбирается по интервалу штампа,
 * сообщения вставляются хронологически, терминальный статус не откатывается
 * устаревшим running. Исключений нет ни у одного сценария.
 *
 * Отдельный контроль равных времён при наличии id (EQ1-EQ3) и дублей событий:
 * ничьи по `at_ms` разрешаются порядком в трейсе/доставке, а не потерей или
 * дублированием узлов.
 *
 * Автономен: только fake DOM и реальный activity.js, без временных файлов.
 * Запуск: `node --test tests/web_chat_activity_gonzo.test.mjs`.
 */

import { afterEach, test } from "node:test";
import assert from "node:assert/strict";

import { installFakeDom } from "./fake_dom.mjs";

installFakeDom();
document.addEventListener ??= () => {};
document.removeEventListener ??= () => {};

const { createActivityView } = await import("../apps/web_chat/js/ui/activity.js");

const views = [];
afterEach(() => {
  for (const view of views.splice(0)) view.clear();
});
const createView = () => {
  const view = createActivityView();
  views.push(view);
  return view;
};

/** Один шаг обычным кадром; `at_ms` задаётся явно — хронология сценария. */
const S = (id, fields = {}) => ({
  id, kind: "tool", title: id, status: "done", subtitle: "", detail: "", body: "",
  refs: [], at_ms: 0, duration_ms: 1, tone: "neutral", policy: null, parent_id: null,
  ...fields,
});

/** Одно типизированное событие, как его сериализует observer.py. */
const E = (id, fields = {}) => ({
  v: 1, id, kind: "message", visibility: "public", author: "", author_key: "",
  content: "", status: "done", at: null, at_ms: 0, turn_id: "t1", message_id: "m2",
  step_id: null, parent_id: null, ...fields,
});

const msgStep = (id, parent, text, at, status) => S(id, {
  kind: "message", title: "Message", subtitle: text, body: text, parent_id: parent, at_ms: at, status,
});
const msgEvent = (id, parent, author, text, at) => E(`e-${id}`, {
  step_id: id, parent_id: parent, author, content: text, at_ms: at,
});

/** Реплика как её несёт сервер штатно: step running, step done, событие. */
const replica = (id, parent, author, text, at) => [
  ["step", msgStep(id, parent, text, at, "running")],
  ["step", msgStep(id, parent, text, at, "done")],
  ["event", msgEvent(id, parent, author, text, at)],
];
const evFirst = (id, parent, author, text, at) => [
  ["event", msgEvent(id, parent, author, text, at)],
  ["step", msgStep(id, parent, text, at, "running")],
  ["step", msgStep(id, parent, text, at, "done")],
];
const stepsOnly = (id, parent, _author, text, at) => [
  ["step", msgStep(id, parent, text, at, "running")],
  ["step", msgStep(id, parent, text, at, "done")],
];
const evsOnly = (id, parent, author, text, at) => [["event", msgEvent(id, parent, author, text, at)]];

/** Реальная видимая структура: сегменты с заголовками строк и тексты реплик. */
const visibleStructure = (view) => {
  const timeline = view.el.find("msg__activityTimeline");
  return timeline.childNodes.map((node) => {
    if (node.classList.contains("msg__activityMessage")) {
      const text = (node.find("msg__activityText")?.innerHTML ?? "").replace(/<[^>]+>/g, "");
      return `MSG(${text})`;
    }
    if (node.classList.contains("msg__activityExecution")) {
      const titles = node.findAll("step").map((row) =>
        row.find("step__messageText")?.textContent ?? row.find("step__title")?.textContent ?? "?");
      return `EXEC[${titles.join(",")}]`;
    }
    return "?";
  }).join(" | ") || "(empty)";
};

/** Live: кадры в порядке доставки, как их ведёт chat.js. */
const runLive = (frames) => {
  const view = createView();
  view.start();
  for (const [type, frame] of frames) {
    if (type === "step") {
      view.upsert(frame);
      view.observeStep(frame);
    } else {
      view.add(frame);
    }
  }
  view.finish(1000, true);
  return visibleStructure(view);
};

/** Stored: события применены, затем hydrate финального трейса — путь transcript.js. */
const runStored = (frames) => {
  const steps = new Map();
  const events = [];
  for (const [type, frame] of frames) {
    if (type === "step") {
      // Трейс сервера хранит одну финальную запись на шаг: терминальная
      // версия бьёт устаревший running независимо от порядка доставки.
      const prev = steps.get(frame.id);
      if (!prev || !(prev.status === "done" || prev.status === "error") || frame.status !== "running") {
        if (!(prev && (prev.status === "done" || prev.status === "error") && frame.status === "running")) steps.set(frame.id, frame);
      }
    }
    else if (frame.kind === "message" || frame.kind === "status") events.push(frame);
  }
  const view = createView();
  view.apply(events);
  view.hydrate([...steps.values()]);
  return visibleStructure(view);
};

// --- Базовые кадры: содержимое одинаково во всех перестановках одного сценария ---

const singleHead = () => [
  ["step", S("a1", { kind: "agent", title: "Kid", status: "running", at_ms: 0 })],
  ["step", S("c1", { title: "read", parent_id: "a1", at_ms: 10 })],
];
const singleTail = () => [
  ["step", S("a1", { kind: "agent", title: "Kid", status: "done", at_ms: 0 })],
  ["step", S("t1", { title: "main-1", at_ms: 50 })],
  ["step", S("t2", { title: "main-2", at_ms: 60 })],
];
const kidReplicas = (mode) => ["mc1", "mc2", "mc3"].map((id, i) =>
  mode(id, "a1", "kid", `kid-${i + 1}`, 20 + i * 10)).flat();

const batchHead = () => [
  ["step", S("b1", { kind: "agent", tool: "parallel", title: "Batch", status: "running", at_ms: 0 })],
  ["step", S("x1", { kind: "agent", title: "one", status: "running", parent_id: "b1", at_ms: 10 })],
  ["step", S("x2", { kind: "agent", title: "two", status: "running", parent_id: "b1", at_ms: 20 })],
  ["step", S("cx1", { title: "read-x", parent_id: "x1", at_ms: 30 })],
];
const batchTail = () => [
  ["step", S("x2", { kind: "agent", title: "two", status: "done", parent_id: "b1", at_ms: 20 })],
  ["step", S("b1", { kind: "agent", tool: "parallel", title: "Batch", status: "done", at_ms: 0 })],
  ["step", S("t1", { title: "main-1", at_ms: 90 })],
];
const oneReplicas = (mode) => ["mc1", "mc2", "mc3"].map((id, i) =>
  mode(id, "x1", "one", `one-${i + 1}`, 50 + i * 10)).flat();

const aScenario = (c3At) => [
  ["step", S("a1", { kind: "agent", title: "Kid", status: "running", at_ms: 0 })],
  ["step", S("c1", { title: "read", parent_id: "a1", at_ms: 10 })],
  ...replica("mc1", "a1", "kid", "kid-1", 20),
  ["step", S("c2", { title: "more", parent_id: "a1", at_ms: 30 })],
  ...replica("mt1", null, "main", "main-1", 40),
  ["step", S("s2", { title: "after", at_ms: 50 })],
  ["step", S("c3", { title: "kid-late", parent_id: "a1", at_ms: c3At })],
  ["step", S("a1", { kind: "agent", title: "Kid", status: "done", at_ms: 0 })],
];

const SINGLE = "EXEC[Kid,read] | MSG(kid-1) | MSG(kid-2) | MSG(kid-3) | EXEC[main-1,main-2]";
const BATCH = "EXEC[Batch,two,one,read-x] | MSG(one-1) | MSG(one-2) | MSG(one-3) | EXEC[main-1]";

const scenarios = [
  {
    name: "P0 хронологические пары step+event (single)",
    frames: [...singleHead(), ...kidReplicas(replica), ...singleTail()],
    expected: SINGLE,
  },
  {
    name: "P1 событие раньше step-кадров реплик (single)",
    frames: [...singleHead(), ...kidReplicas(evFirst), ...singleTail()],
    expected: SINGLE,
  },
  {
    name: "P2 все шаги, затем все события (single)",
    frames: [
      ...singleHead(),
      ...kidReplicas(stepsOnly),
      ["step", S("a1", { kind: "agent", title: "Kid", status: "done", at_ms: 0 })],
      ["step", S("t1", { title: "main-1", at_ms: 50 })],
      ["step", S("t2", { title: "main-2", at_ms: 60 })],
      ...kidReplicas(evsOnly),
    ],
    expected: SINGLE,
  },
  {
    name: "P3 все события раньше всех шагов (single)",
    frames: [
      ...kidReplicas(evsOnly),
      ...singleHead(),
      ...kidReplicas(stepsOnly),
      ...singleTail(),
    ],
    expected: SINGLE,
  },
  {
    name: "P4 события реплик позже шагов основного агента (single)",
    frames: [
      ...singleHead(),
      ...kidReplicas(stepsOnly),
      ...singleTail(),
      ...kidReplicas(evsOnly),
    ],
    expected: SINGLE,
  },
  {
    name: "P5 step-кадры реплик позже событий и шагов основного (single)",
    frames: [
      ...singleHead(),
      ...kidReplicas(evsOnly),
      ...singleTail(),
      ...kidReplicas(stepsOnly),
    ],
    expected: SINGLE,
  },
  {
    name: "P6 события реплик в обратном порядке",
    frames: [
      ...singleHead(),
      ...kidReplicas(stepsOnly),
      ["step", S("a1", { kind: "agent", title: "Kid", status: "done", at_ms: 0 })],
      msgEvent("mc3", "a1", "kid", "kid-3", 40), msgEvent("mc2", "a1", "kid", "kid-2", 30), msgEvent("mc1", "a1", "kid", "kid-1", 20),
    ].flatMap((f) => Array.isArray(f) ? [f] : [["event", f]]).concat([
      ["step", S("t1", { title: "main-1", at_ms: 50 })],
      ["step", S("t2", { title: "main-2", at_ms: 60 })],
    ]),
    expected: SINGLE,
  },
  {
    name: "P7 дублирование кадров целиком (single)",
    frames: (() => {
      const base = [...singleHead(), ...kidReplicas(replica), ...singleTail()];
      return [...base, ...base.slice(2)];
    })(),
    expected: SINGLE,
  },
  {
    name: "P8 child-шаг раньше родительского кадра",
    frames: [
      ["step", S("c1", { title: "read", parent_id: "a1", at_ms: 10 })],
      ["step", S("a1", { kind: "agent", title: "Kid", status: "running", at_ms: 0 })],
      ...replica("mc1", "a1", "kid", "kid-1", 20),
      ["step", S("t1", { title: "main-1", at_ms: 50 })],
    ],
    expected: "EXEC[Kid,read] | MSG(kid-1) | EXEC[main-1]",
  },
  {
    name: "B0 хронологические пары step+event (batch)",
    frames: [...batchHead(), ...oneReplicas(replica), ...batchTail()],
    expected: BATCH,
  },
  {
    name: "B1 события реплик позже шага основного агента (batch)",
    frames: [
      ...batchHead(),
      ...oneReplicas(stepsOnly),
      ["step", S("x2", { kind: "agent", title: "two", status: "done", parent_id: "b1", at_ms: 20 })],
      ["step", S("b1", { kind: "agent", tool: "parallel", title: "Batch", status: "done", at_ms: 0 })],
      ["step", S("t1", { title: "main-1", at_ms: 90 })],
      ...oneReplicas(evsOnly),
    ],
    expected: BATCH,
  },
  {
    name: "B2 все шаги, затем все события (batch)",
    frames: [
      ...batchHead(),
      ...oneReplicas(stepsOnly),
      ...oneReplicas(evsOnly),
      ...batchTail(),
    ],
    expected: BATCH,
  },
  {
    name: "B3 события реплик в обратном порядке (batch)",
    frames: [
      ...batchHead(),
      ...oneReplicas(stepsOnly),
      ["event", msgEvent("mc3", "x1", "one", "one-3", 70)],
      ["event", msgEvent("mc2", "x1", "one", "one-2", 60)],
      ["event", msgEvent("mc1", "x1", "one", "one-1", 50)],
      ...batchTail(),
    ],
    expected: BATCH,
  },
  {
    name: "S1 шаг субагента @60 после шага основного @50 (post-boundary)",
    frames: aScenario(60),
    // Владение по parent_id важнее штамповой нарезки: все шаги Kid — в его
    // панели, реплики снаружи подряд, продолжение основного агента ниже.
    expected: "EXEC[Kid,read,more,kid-late] | MSG(kid-1) | MSG(main-1) | EXEC[after]",
  },
  {
    name: "S2 шаг субагента @15 после кадра @50 (true-late, до границы сегмента)",
    frames: aScenario(15),
    expected: "EXEC[Kid,read,kid-late,more] | MSG(kid-1) | MSG(main-1) | EXEC[after]",
  },
  {
    name: "S3 шаг субагента @25 после кадра @50 (между сегментами)",
    frames: aScenario(25),
    expected: "EXEC[Kid,read,kid-late,more] | MSG(kid-1) | MSG(main-1) | EXEC[after]",
  },
  {
    name: "EQ1 равные at_ms у двух шагов с id: порядок трейса/доставки, дубль кадра",
    frames: [
      ["step", S("s1", { title: "first", at_ms: 50 })],
      ["step", S("s2", { title: "second", at_ms: 50 })],
      ["step", S("s1", { title: "first", at_ms: 50 })],
    ],
    expected: "EXEC[first,second]",
  },
  {
    name: "EQ2 равные at_ms у child-шага и закрывающей его реплики",
    frames: [
      ["step", S("a1", { kind: "agent", title: "Kid", status: "running", at_ms: 0 })],
      ["step", S("c1", { title: "read", parent_id: "a1", at_ms: 20 })],
      ...replica("mc1", "a1", "kid", "kid-1", 20),
      ["step", S("t1", { title: "main-1", at_ms: 30 })],
    ],
    expected: "EXEC[Kid,read] | MSG(kid-1) | EXEC[main-1]",
  },
  {
    name: "EQ3 дубль события реплики не плодит вторую реплику",
    frames: [
      ...singleHead(),
      ...replica("mc1", "a1", "kid", "kid-1", 20),
      ["event", msgEvent("mc1", "a1", "kid", "kid-1", 20)],
      ["step", S("t1", { title: "main-1", at_ms: 50 })],
    ],
    expected: "EXEC[Kid,read] | MSG(kid-1) | EXEC[main-1]",
  },
];

for (const scenario of scenarios) {
  test(`Гонзо ${scenario.name}`, () => {
    const stored = runStored(scenario.frames);
    assert.equal(
      stored, scenario.expected,
      `stored ≠ хронология\nstored:   ${stored}\nexpected: ${scenario.expected}`,
    );
    const live = runLive(scenario.frames);
    assert.equal(
      live, scenario.expected,
      `live ≠ хронология\nlive:     ${live}\nstored:   ${stored}\nexpected: ${scenario.expected}`,
    );
    assert.equal(live, stored, `live ≠ stored\nlive:   ${live}\nstored: ${stored}`);
  });
}

// --- Перемешивания с фиксированным seed: произвольная доставка полных кадров ---

/** Детерминированный PRNG (mulberry32): перестановки воспроизводимы по seed. */
const mulberry32 = (seed) => () => {
  seed |= 0;
  seed = seed + 0x6D2B79F5 | 0;
  let t = Math.imul(seed ^ seed >>> 15, 1 | seed);
  t = t + Math.imul(t ^ t >>> 7, 61 | t) ^ t;
  return ((t ^ t >>> 14) >>> 0) / 4294967296;
};
const shuffled = (frames, seed) => {
  const rnd = mulberry32(seed);
  const copy = [...frames];
  for (let i = copy.length - 1; i > 0; i -= 1) {
    const j = Math.floor(rnd() * (i + 1));
    [copy[i], copy[j]] = [copy[j], copy[i]];
  }
  return copy;
};

const seededBases = [
  {
    label: "single",
    frames: [...singleHead(), ...kidReplicas(replica), ...singleTail()],
    expected: SINGLE,
  },
  {
    label: "batch",
    frames: [...batchHead(), ...oneReplicas(replica), ...batchTail()],
    expected: BATCH,
  },
  {
    label: "stale-step",
    frames: aScenario(60),
    expected: "EXEC[Kid,read,more,kid-late] | MSG(kid-1) | MSG(main-1) | EXEC[after]",
  },
];

for (const base of seededBases) {
  for (const seed of [1, 2, 3, 4, 5, 6, 7, 8]) {
    test(`Гонзо SEED${seed} перемешивание кадров (${base.label}): live == stored == хронология`, () => {
      const frames = shuffled(base.frames, seed);
      const stored = runStored(frames);
      const live = runLive(frames);
      assert.equal(stored, base.expected, `stored ≠ хронология (seed ${seed})\nstored:   ${stored}\nexpected: ${base.expected}`);
      assert.equal(live, base.expected, `live ≠ хронология (seed ${seed})\nlive:     ${live}\nstored:   ${stored}\nexpected: ${base.expected}`);
    });
  }
}

test("Гонзо TERM терминальный статус не откатывается устаревшим running", () => {
  const view = createView();
  view.start();
  view.upsert(S("s1", { title: "main-1", status: "running", at_ms: 10 }));
  view.upsert(S("s1", { title: "main-1", status: "done", at_ms: 10, duration_ms: 5 }));
  // Устаревший кадр: тот же шаг снова running — строка обязана остаться done.
  view.upsert(S("s1", { title: "main-1", status: "running", at_ms: 10 }));
  view.upsert(S("s2", { title: "main-2", at_ms: 20 }));
  view.finish();
  const rows = view.el.findAll("step");
  assert.equal(rows[0].dataset.status, "done");
  assert.equal(visibleStructure(view), "EXEC[main-1,main-2]");
});

test("Гонзо SEQ равные at_ms при обратной доставке упорядочены номером s<N>", () => {
  const frames = [
    ["step", S("s2", { title: "second", at_ms: 50 })],
    ["step", S("s1", { title: "first", at_ms: 50 })],
  ];
  assert.equal(runLive(frames), "EXEC[first,second]");
  assert.equal(runStored(frames), "EXEC[first,second]");
});

// --- Минимальные примеры находок приёмки 89 (stress89, минимизатор) ---
// Два набора кадров, выжатых минимизатором до предела: именно на них live
// расходился с каноном. Здесь они закреплены как постоянные регрессии:
// live == stored == каноническая структура, включая вложенность (глубина
// строк) и статусы. Автономно: только относительные импорты этого файла.

/** Сигнатура как в харнессе приёмки: сегменты, сообщения, строки с глубиной вложенности. */
const sigOf = (view) => {
  const out = [];
  const walk = (node, depth) => {
    if (!node.classList) return;
    if (node.classList.contains("msg__activityMessage")) {
      out.push("M" + depth + ":" + (node.find("msg__activityText")?.innerHTML ?? ""));
      return;
    }
    if (node.classList.contains("msg__activityExecution")) out.push("E" + depth);
    if (node.classList.contains("step")) {
      const title = node.find("step__title")?.textContent ?? "?";
      out.push("S" + depth + ":" + node.dataset.kind + "/" + node.dataset.status + ":" + title);
    }
    const nextDepth = (node.classList.contains("agent__steps") || node.classList.contains("reasoning__steps"))
      ? depth + 1 : depth;
    for (const child of node.childNodes) walk(child, nextDepth);
  };
  for (const child of view.el.find("msg__activityTimeline").childNodes) walk(child, 0);
  return out.join(" ");
};
const liveSig = (frames) => {
  const view = createView();
  view.start();
  for (const [type, frame] of frames) {
    if (type === "step") {
      view.upsert(frame);
      view.observeStep(frame);
    } else view.add(frame);
  }
  view.finish(1000, true);
  return sigOf(view);
};
const storedSig = (frames) => {
  const steps = new Map();
  const events = [];
  for (const [type, frame] of frames) {
    if (type === "step") {
      const prev = steps.get(frame.id);
      if (!(prev && (prev.status === "done" || prev.status === "error") && frame.status === "running")) steps.set(frame.id, frame);
    } else if (frame.kind === "message" || frame.kind === "status") events.push(frame);
  }
  const view = createView();
  view.apply(events);
  view.hydrate([...steps.values()]);
  return sigOf(view);
};

test("Гонзо MIN-A позднее сообщение s4 после s5 при равном времени (находка 89-A)", () => {
  // Минимум из ties: кадр s5 (tool, running) доставлен раньше кадра сообщения
  // s4, у обоих at_ms=10. По штампам и номерам s4 < s5: сообщение раньше
  // шага. Раньше live оставлял s5 внутри сегмента перед сообщением.
  const frames = [
    ["step", S("s5", { status: "running", duration_ms: null, at_ms: 10 })],
    ["step", S("s4", { kind: "message", title: "Message", subtitle: "TIE-MSG", body: "TIE-MSG", status: "running", duration_ms: null, at_ms: 10 })],
  ];
  const expected = "M0:<p>TIE-MSG</p> E0 S1:tool/running:s5";
  assert.equal(storedSig(frames), expected);
  assert.equal(liveSig(frames), expected);
  assert.equal(runLive(frames), "MSG(TIE-MSG) | EXEC[s5]");
  assert.equal(runStored(frames), "MSG(TIE-MSG) | EXEC[s5]");
});

test("Гонзо MIN-B s7 до сообщения соседней ветки и родителей (находка 89-B)", () => {
  // Минимум из batch: s7 (шаг ветки s3) и событие соседней реплики s6
  // приходят раньше обоих родителей s2/s1. Канон: реплика не разрезает
  // batch-панель, а s7 вложен в блок two внутри Parallel calls — несмотря
  // на доставку до родителей. Раньше live уносил s7 в сегмент после реплики.
  const frames = [
    ["step", S("s7", { parent_id: "s3", at_ms: 60 })],
    ["event", E("e-s6", { step_id: "s6", parent_id: "s2", author: "one", content: "SIB", at_ms: 50 })],
    ["step", S("s1", { kind: "agent", title: "Parallel calls", tool: "parallel", status: "running", duration_ms: null, at_ms: 0 })],
    ["step", S("s3", { kind: "agent", title: "two", status: "running", duration_ms: null, parent_id: "s1", at_ms: 20 })],
  ];
  const expected = "E0 S1:agent/running:Parallel calls S2:agent/running:two S3:tool/done:s7 M0:<p>SIB</p>";
  assert.equal(storedSig(frames), expected);
  assert.equal(liveSig(frames), expected);
  assert.equal(runLive(frames), "EXEC[Parallel calls,two,s7] | MSG(SIB)");
  assert.equal(runStored(frames), "EXEC[Parallel calls,two,s7] | MSG(SIB)");
});

test("Гонзо SHOT скриншот: шаги исполнителя в его панели, реплики подряд снаружи, подпись — полный заголовок", () => {
  // Сценарий со скриншота приёмки: один Executor между двумя своими репликами
  // делает Parallel calls, ловит ошибки модели, анализирует impact и правит
  // файл. Всё его — внутри его панели; реплики подряд после панели; дальше
  // продолжение координатора.
  const fullTitle = "Executor · prj-fd2a1edf-88 [strong]";
  const authorKey = "grid:31c104fa8d8a41569017f082935d1ac1/exec-shot";
  const say = (id, text, at) => [
    ["step", msgStep(id, "s2", text, at, "running")],
    ["step", msgStep(id, "s2", text, at, "done")],
    ["event", E(`e-${id}`, { step_id: id, parent_id: "s2", author: "Executor", author_key: authorKey, content: text, at_ms: at })],
  ];
  const frames = [
    ["step", S("s1", { title: "Sequential calls", status: "running", at_ms: 0 })],
    ["step", S("s2", { kind: "agent", title: fullTitle, status: "running", at_ms: 10 })],
    ["step", S("s3", { title: "beads_show", parent_id: "s2", at_ms: 20 })],
    ...say("s4", "Сначала смотрю маршрутизацию.", 30),
    ["step", S("s5", { kind: "agent", tool: "parallel", title: "Parallel calls", status: "running", parent_id: "s2", at_ms: 40 })],
    ["step", S("s6", { title: "file_read", parent_id: "s5", at_ms: 50 })],
    ["step", S("s7", { title: "file_read", parent_id: "s5", at_ms: 60 })],
    ["step", S("s8", { title: "file_read", parent_id: "s5", at_ms: 70 })],
    ["step", S("s5", { kind: "agent", tool: "parallel", title: "Parallel calls", status: "done", parent_id: "s2", at_ms: 40 })],
    ["step", S("s9", { kind: "error", title: "1 model failed before this answer", parent_id: "s2", at_ms: 80 })],
    ["step", S("s10", { kind: "error", title: "1 model failed before this answer", parent_id: "s2", at_ms: 90 })],
    ["step", S("s11", { title: "Impact analysis", parent_id: "s2", at_ms: 100 })],
    ["step", S("s12", { title: "Impact analysis", parent_id: "s2", at_ms: 110 })],
    ["step", S("s13", { title: "Edit file", parent_id: "s2", at_ms: 120 })],
    ...say("s14", "Impact ясен: правки минимальны.", 130),
    ["step", S("s2", { kind: "agent", title: fullTitle, status: "done", at_ms: 10 })],
    ["step", S("s15", { title: "coordinator continues", at_ms: 140 })],
  ];

  const liveStructure = runLive(frames);
  assert.equal(liveStructure, runStored(frames));
  assert.match(liveStructure, /MSG\(Сначала смотрю маршрутизацию\.\) \| MSG\(Impact ясен: правки минимальны\.\) \| EXEC\[coordinator continues\]$/);
  const firstExec = liveStructure.split(" | ")[0];
  for (const title of ["beads_show", "Parallel calls", "file_read", "1 model failed before this answer", "Impact analysis", "Edit file"]) {
    assert.ok(firstExec.includes(title), `первая панель содержит ${title}: ${firstExec}`);
  }
  assert.ok(!firstExec.includes("coordinator continues"));

  // Плашки обеих реплик — полный заголовок родительского агента, ключ автора
  // (цвет) сохранён из события; название инструмента автором не становится.
  const view = createView();
  view.start();
  for (const [type, frame] of frames) {
    if (type === "step") {
      view.upsert(frame);
      view.observeStep(frame);
    } else view.add(frame);
  }
  view.finish(1000, true);
  const badges = view.el.findAll("msg__activityAuthor");
  assert.equal(badges.length, 2);
  for (const badge of badges) {
    assert.equal(badge.textContent, fullTitle);
    assert.equal(badge.dataset.authorKey, authorKey);
  }
});

// --- Минимумы из 8g: один финальный done родителя и полностью обратный порядок ---
// Вложенный Parallel calls уже завершён и нарисован фрагментом; родитель
// приходит единственным done в самом конце (без running-кадра). Переселение
// потомков обязано завершиться за этот один приход: внуки file_read не
// теряются, пустой сегмент между репликами не остаётся.
const shotFrames = () => {
  const full = "Executor · prj-fd2a1edf-88 [strong]";
  const sayShot = (id, text, at) => [
    ["step", msgStep(id, "s2", text, at, "running")],
    ["step", msgStep(id, "s2", text, at, "done")],
    ["event", E(`e-${id}`, { step_id: id, parent_id: "s2", author: "Executor", author_key: "ctx-exec88", content: text, at_ms: at })],
  ];
  return [
    ["step", S("s1", { title: "Sequential calls", status: "running", at_ms: 0 })],
    ["step", S("s2", { kind: "agent", title: full, status: "running", at_ms: 10 })],
    ["step", S("s3", { title: "beads_show", parent_id: "s2", at_ms: 20 })],
    ...sayShot("s4", "Сначала смотрю маршрутизацию.", 30),
    ["step", S("s5", { kind: "agent", tool: "parallel", title: "Parallel calls", status: "running", parent_id: "s2", at_ms: 40 })],
    ["step", S("s6", { title: "file_read", parent_id: "s5", at_ms: 50 })],
    ["step", S("s7", { title: "file_read", parent_id: "s5", at_ms: 60 })],
    ["step", S("s8", { title: "file_read", parent_id: "s5", at_ms: 70 })],
    ["step", S("s5", { kind: "agent", tool: "parallel", title: "Parallel calls", status: "done", parent_id: "s2", at_ms: 40 })],
    ["step", S("s9", { kind: "error", title: "1 model failed before this answer", parent_id: "s2", at_ms: 80 })],
    ["step", S("s10", { kind: "error", title: "1 model failed before this answer", parent_id: "s2", at_ms: 90 })],
    ["step", S("s11", { title: "Impact analysis", parent_id: "s2", at_ms: 100 })],
    ["step", S("s12", { title: "Impact analysis", parent_id: "s2", at_ms: 110 })],
    ["step", S("s13", { title: "Edit file", parent_id: "s2", at_ms: 120 })],
    ...sayShot("s14", "Impact ясен: правки минимальны.", 130),
    ["step", S("s2", { kind: "agent", title: full, status: "done", at_ms: 10 })],
    ["step", S("s15", { title: "coordinator continues", at_ms: 140 })],
  ];
};
const shotLiveView = (frames) => {
  const view = createView();
  view.start();
  for (const [type, frame] of frames) {
    if (type === "step") {
      view.upsert(frame);
      view.observeStep(frame);
    } else view.add(frame);
  }
  view.finish(1000, true);
  return view;
};
const shotStoredView = (frames) => {
  const steps = new Map();
  const events = [];
  for (const [type, frame] of frames) {
    if (type === "step") {
      const prev = steps.get(frame.id);
      if (!(prev && (prev.status === "done" || prev.status === "error") && frame.status === "running")) steps.set(frame.id, frame);
    } else if (frame.kind === "message" || frame.kind === "status") events.push(frame);
  }
  const view = createView();
  view.apply(events);
  view.hydrate([...steps.values()]);
  return view;
};
const assertShotView = (view, label) => {
  const parts = visibleStructure(view).split(" | ");
  assert.equal(parts.length, 4, `${label}: ровно одна панель исполнителя, две реплики, панель координатора: ${parts.join(" | ")}`);
  assert.ok(parts[0].startsWith("EXEC["), label);
  for (const title of ["Sequential calls", "Executor · prj-fd2a1edf-88 [strong]", "beads_show", "Parallel calls", "file_read", "1 model failed before this answer", "Impact analysis", "Edit file"]) {
    assert.ok(parts[0].includes(title), `${label}: первая панель содержит ${title}`);
  }
  assert.ok(!parts[0].includes("coordinator continues"), label);
  assert.equal(parts[1], "MSG(Сначала смотрю маршрутизацию.)", label);
  assert.equal(parts[2], "MSG(Impact ясен: правки минимальны.)", label);
  assert.equal(parts[3], "EXEC[coordinator continues]", label);
  const badges = view.el.findAll("msg__activityAuthor");
  assert.equal(badges.length, 2, label);
  for (const badge of badges) {
    assert.equal(badge.textContent, "Executor · prj-fd2a1edf-88 [strong]", label);
    assert.equal(badge.dataset.authorKey, "ctx-exec88", label);
  }
};

test("Гонзо MIN-C единственный финальный done родителя переселяет вложенный Parallel calls за один приход", () => {
  // Канон скриншота без running-кадра s2: родитель приходит только done,
  // когда его Parallel calls с тремя file_read давно завершён фрагментом.
  const frames = shotFrames().filter(([type, frame]) => !(type === "step" && frame.id === "s2" && frame.status === "running"));
  assertShotView(shotLiveView(frames), "live");
  assertShotView(shotStoredView(frames), "stored");
  assert.equal(visibleStructure(shotLiveView(frames)), visibleStructure(shotStoredView(frames)));
});

test("Гонзо MIN-D полностью обратный порядок финальных кадров даёт ту же структуру", () => {
  const frames = [...shotFrames()].reverse();
  assertShotView(shotLiveView(frames), "live");
  assertShotView(shotStoredView(frames), "stored");
  assert.equal(visibleStructure(shotLiveView(frames)), visibleStructure(shotStoredView(frames)));
});
