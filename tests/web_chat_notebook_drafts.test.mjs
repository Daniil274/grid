/**
 * Черновик блокнота (web_chat/js/lib/notebook-drafts.js): изоляция scope и
 * контекстов, порядок записей/удаления в очереди, защита от устаревших
 * операций и fallback в RAM при ошибках хранилища.
 *
 * Браузерного IndexedDB в Node нет, поэтому здесь минимальный фейк с тем же
 * поверхностным API (open/upgrade, transaction, get/put/delete). Операции
 * фейка завершаются по таймеру; `control.delay` позволяет одной операции
 * «отстать» от другой. Данные живут только в памяти фейка и переживают
 * «перезагрузку» (новый экземпляр стора на том же фейке).
 */

import { test } from "node:test";
import assert from "node:assert/strict";

import { createNotebookDraftStore } from "../apps/web_chat/js/lib/notebook-drafts.js";

function storageError(name = "QuotaExceededError") {
  const error = new Error(`fake ${name}`);
  error.name = name;
  return error;
}

const clone = (value) => (value === undefined ? undefined : structuredClone(value));

function createFakeIndexedDB() {
  const databases = new Map();
  const control = {
    failOpen: false,
    failNextGet: false,
    failNextPut: false,
    failNextDelete: false,
    // (operation, value, key) => миллисекунды задержки конкретной операции.
    delay: null,
  };

  // Цепочка readwrite-транзакций: следующая ждёт конца предыдущей.
  let rwChain = Promise.resolve();

  function database(name) {
    let record = databases.get(name);
    if (!record) {
      record = { version: 0, stores: new Map() };
      databases.set(name, record);
    }
    return record;
  }

  function settleTx(tx) {
    tx._pending -= 1;
    if (tx._pending === 0 && !tx._finished) {
      queueMicrotask(() => {
        if (tx._pending !== 0 || tx._finished) return;
        tx._finished = true;
        if (tx._failed) tx.onerror?.({ target: tx });
        else tx.oncomplete?.({ target: tx });
        tx._releaseTurn?.();
      });
    }
  }

  function makeRequest(tx, operation, value, key, produce) {
    const request = { result: undefined, error: null, onsuccess: null, onerror: null, onupgradeneeded: null };
    let failure = null;
    if (operation === "get" && control.failNextGet) {
      control.failNextGet = false;
      failure = storageError();
    } else if (operation === "put" && control.failNextPut) {
      control.failNextPut = false;
      failure = storageError();
    } else if (operation === "delete" && control.failNextDelete) {
      control.failNextDelete = false;
      failure = storageError();
    }
    let delay = 0;
    try {
      delay = Number(control.delay?.(operation, value, key)) || 0;
    } catch {
      delay = 0;
    }
    tx._pending += 1;
    const execute = () => {
      setTimeout(() => {
        if (!failure) {
          try {
            request.result = produce();
          } catch (error) {
            failure = error;
          }
        }
        if (failure) {
          request.error = failure;
          tx._failed = true;
          tx.error = failure;
          request.onerror?.({ target: request });
        } else {
          request.onsuccess?.({ target: request });
        }
        settleTx(tx);
      }, delay);
    };
    if (tx._turnReady) tx._turnReady.then(execute, execute);
    else execute();
    return request;
  }

  function makeStore(tx, dbRecord, storeName) {
    const records = dbRecord.stores.get(storeName);
    return {
      get: (key) => makeRequest(tx, "get", undefined, key, () => clone(records.get(key))),
      put: (value, key) =>
        makeRequest(tx, "put", value, key, () => {
          records.set(key, clone(value));
          return key;
        }),
      delete: (key) =>
        makeRequest(tx, "delete", undefined, key, () => {
          records.delete(key);
          return undefined;
        }),
    };
  }

  function makeTx(dbRecord, storeName, mode) {
    const tx = {
      error: null,
      oncomplete: null,
      onerror: null,
      onabort: null,
      _pending: 0,
      _finished: false,
      _failed: false,
      objectStore(name) {
        if (!dbRecord.stores.has(name)) throw storageError("NotFoundError");
        return makeStore(tx, dbRecord, name);
      },
    };
    if (mode === "readwrite") {
      tx._turnReady = rwChain;
      rwChain = new Promise((resolve) => {
        tx._releaseTurn = resolve;
      });
    }
    return tx;
  }

  function makeDb(dbRecord) {
    return {
      objectStoreNames: { contains: (name) => dbRecord.stores.has(name) },
      createObjectStore(name) {
        if (dbRecord.stores.has(name)) throw storageError("ConstraintError");
        dbRecord.stores.set(name, new Map());
        return {};
      },
      transaction(storeName, mode) {
        if (!dbRecord.stores.has(storeName)) throw storageError("NotFoundError");
        return makeTx(dbRecord, storeName, mode);
      },
      close() {},
    };
  }

  const indexedDB = {
    open(name, version = 1) {
      const request = { result: undefined, error: null, onsuccess: null, onerror: null, onupgradeneeded: null };
      setTimeout(() => {
        if (control.failOpen) {
          request.error = storageError("SecurityError");
          request.onerror?.({ target: request });
          return;
        }
        const dbRecord = database(name);
        const needsUpgrade = dbRecord.version < version;
        const db = makeDb(dbRecord);
        request.result = db;
        if (needsUpgrade) {
          try {
            request.onupgradeneeded?.({ target: request });
            dbRecord.version = version;
          } catch (error) {
            request.error = error;
            request.onerror?.({ target: request });
            return;
          }
        }
        request.onsuccess?.({ target: request });
      }, 0);
      return request;
    },
  };

  return {
    indexedDB,
    control,
    databaseCount: () => databases.size,
    // Живые записи хранилища drafts (для проверки и намеренной порчи).
    records: () => [...databases.values()].flatMap((db) => [...(db.stores.get("drafts")?.values() ?? [])]),
  };
}

function makeStore(fake, { scope = "alice", errors = [], now } = {}) {
  return createNotebookDraftStore({
    scope,
    indexedDB: fake.indexedDB,
    onError: (error, details) => errors.push({ error, details }),
    ...(now ? { now } : {}),
  });
}

test("несколько контекстов независимы, вход и результат изолированы клонами, сети нет", async () => {
  const fake = createFakeIndexedDB();
  const errors = [];
  const originalFetch = globalThis.fetch;
  let fetches = 0;
  globalThis.fetch = async () => {
    fetches += 1;
    throw new Error("сеть запрещена в тесте");
  };
  try {
    const store = makeStore(fake, { errors });
    const strokes = [[{ x: 1, y: 2 }, { x: 3, y: 4 }]];
    assert.equal(await store.save("ctx-1", { text: "привет", strokes, extra: "игнорируется" }), true);
    strokes[0][0].x = 999; // правка после save не должна попасть в черновик
    assert.equal(await store.save("ctx-2", { text: "другой", strokes: [] }), true);

    const first = await store.load("ctx-1");
    assert.deepEqual(first, { text: "привет", strokes: [[{ x: 1, y: 2 }, { x: 3, y: 4 }]] });
    first.strokes[0][0].x = 42;
    first.text = "подмена";
    assert.deepEqual(await store.load("ctx-1"), { text: "привет", strokes: [[{ x: 1, y: 2 }, { x: 3, y: 4 }]] });
    assert.deepEqual(await store.load("ctx-2"), { text: "другой", strokes: [] });
    assert.equal(await store.load("нет-такого"), null);
    assert.equal(errors.length, 0);
  } finally {
    globalThis.fetch = originalFetch;
  }
  assert.equal(fetches, 0);
});

test("scope изолирует владельцев: один контекст у разных scope — разные черновики", async () => {
  const fake = createFakeIndexedDB();
  const alice = makeStore(fake, { scope: "alice" });
  const bob = makeStore(fake, { scope: "bob" });

  await alice.save("ctx", { text: "черновик alice", strokes: [[1]] });
  assert.equal(await bob.load("ctx"), null, "bob не видит черновик alice");

  await bob.save("ctx", { text: "черновик bob", strokes: [[2]] });
  assert.deepEqual(await alice.load("ctx"), { text: "черновик alice", strokes: [[1]] });
  assert.deepEqual(await bob.load("ctx"), { text: "черновик bob", strokes: [[2]] });

  // Новый экземпляр того же scope (перезагрузка страницы) видит сохранённое.
  const aliceAgain = makeStore(fake, { scope: "alice" });
  assert.deepEqual(await aliceAgain.load("ctx"), { text: "черновик alice", strokes: [[1]] });
  assert.equal(fake.records().length, 2, "в базе ровно две записи — по одной на scope");
});

test("без scope стор работает только в RAM: уведомление при создании, в базу не пишет", async () => {
  for (const scope of [undefined, null, "", "   ", {}]) {
    const fake = createFakeIndexedDB();
    const errors = [];
    const store = createNotebookDraftStore({ scope, indexedDB: fake.indexedDB, onError: (error, details) => errors.push({ error, details }) });
    assert.equal(errors.length, 1, `scope=${String(scope)}: одно уведомление при создании`);
    assert.equal(errors[0].error.code, "missing-scope");
    assert.equal(errors[0].details.fallback, "memory");

    assert.equal(await store.save("ctx", { text: "только в памяти", strokes: [] }), true);
    assert.deepEqual(await store.load("ctx"), { text: "только в памяти", strokes: [] });
    assert.equal(await store.clear("ctx"), true);
    assert.equal(await store.load("ctx"), null);
    assert.equal(fake.databaseCount(), 0, "IndexedDB не открывался");

    const withScope = makeStore(fake, { scope: "alice" });
    assert.equal(await withScope.load("ctx"), null, "RAM-черновик не виден другим сторам");
  }
});

test("нет IndexedDB: RAM-fallback с одним уведомлением, операции продолжают работать", async () => {
  const errors = [];
  const store = createNotebookDraftStore({
    scope: "alice",
    indexedDB: null,
    onError: (error, details) => errors.push({ error, details }),
  });
  assert.equal(await store.save("ctx", { text: "в памяти", strokes: [[1, 2]] }), true);
  assert.deepEqual(await store.load("ctx"), { text: "в памяти", strokes: [[1, 2]] });
  assert.equal(await store.save("ctx", { text: "новее", strokes: [] }), true);
  assert.equal(errors.length, 1, "уведомление одно — при первом переходе в RAM");
  assert.equal(errors[0].details.operation, "save");
  assert.equal(errors[0].details.fallback, "memory");
  assert.equal(await store.clear("ctx"), true);
  assert.equal(await store.load("ctx"), null);
});

test("отказ при открытии базы: черновик живёт только в этом экземпляре", async () => {
  const fake = createFakeIndexedDB();
  fake.control.failOpen = true;
  const errors = [];
  const store = makeStore(fake, { errors });
  assert.equal(await store.save("ctx", { text: "не сохранён", strokes: [] }), true);
  assert.deepEqual(await store.load("ctx"), { text: "не сохранён", strokes: [] });
  assert.ok(errors.length >= 1, "сбой открытия уведомлён");
  assert.equal(errors[0].details.fallback, "memory");

  fake.control.failOpen = false;
  const reopened = makeStore(fake, {});
  assert.equal(await reopened.load("ctx"), null, "после перезагрузки черновика нет");
});

test("очередь: записи и удаление без await выполняются строго по порядку вызовов", async () => {
  const fake = createFakeIndexedDB();
  const store = makeStore(fake, {});
  const results = await Promise.all([
    store.save("ctx", { text: "старый", strokes: [] }),
    store.save("ctx", { text: "новый", strokes: [[1]] }),
    store.save("other", { text: "чужой контекст", strokes: [] }),
    store.clear("ctx"),
    store.save("ctx", { text: "финальный", strokes: [[2]] }),
  ]);
  assert.deepEqual(results, [true, true, true, true, true]);
  assert.deepEqual(await store.load("ctx"), { text: "финальный", strokes: [[2]] });
  assert.deepEqual(await store.load("other"), { text: "чужой контекст", strokes: [] });

  // load, вызванный сразу после save без await, видит эту запись;
  // clear после save в очереди тоже не теряется при перезагрузке.
  const pendingSave = store.save("ctx", { text: "последняя", strokes: [] });
  const pendingLoad = store.load("ctx");
  assert.deepEqual(await pendingLoad, { text: "последняя", strokes: [] });
  assert.equal(await pendingSave, true);

  const pendingClear = store.clear("ctx");
  const pendingSave2 = store.save("ctx", { text: "после удаления", strokes: [] });
  await Promise.all([pendingClear, pendingSave2]);
  const reopened = makeStore(fake, {});
  assert.deepEqual(await reopened.load("ctx"), { text: "после удаления", strokes: [] });
  await reopened.clear("ctx");
  const reopenedAgain = makeStore(fake, {});
  assert.equal(await reopenedAgain.load("ctx"), null);
});

test("поздно завершившаяся старая запись не затирает более новую от другого экземпляра", async () => {
  const fake = createFakeIndexedDB();
  // Запись "stale" отстаёт на 30 мс; более новая ревизия всё равно
  // должна остаться итоговой, а не отстающая запись поверх неё.
  fake.control.delay = (operation, value) =>
    operation === "put" && value && value.text === "stale" ? 30 : 0;
  const slow = makeStore(fake, { now: () => 1000 });
  const fast = makeStore(fake, { now: () => 2000 });

  const stalePromise = slow.save("ctx", { text: "stale", strokes: [] });
  assert.equal(await fast.save("ctx", { text: "newer", strokes: [[9]] }), true);
  await stalePromise;
  fake.control.delay = null;

  const expected = { text: "newer", strokes: [[9]] };
  assert.deepEqual(await slow.load("ctx"), expected);
  assert.deepEqual(await fast.load("ctx"), expected);
});

test("операция со старой ревизией не перезаписывает и не удаляет новый черновик", async () => {
  const fake = createFakeIndexedDB();
  const fresh = makeStore(fake, { now: () => 2000 });
  assert.equal(await fresh.save("ctx", { text: "рабочий", strokes: [[1]] }), true);

  // Экземпляр с отставшими часами: его ревизии старше уже записанной.
  const lagging = makeStore(fake, { now: () => 1000 });
  assert.equal(await lagging.save("ctx", { text: "устаревший", strokes: [] }), false);
  assert.equal(await lagging.clear("ctx"), false);
  assert.deepEqual(await fresh.load("ctx"), { text: "рабочий", strokes: [[1]] });
  assert.deepEqual(await lagging.load("ctx"), { text: "рабочий", strokes: [[1]] });
});

test("ошибка записи (quota): черновик уходит в RAM, уведомлён, в базе остаётся прежний", async () => {
  const fake = createFakeIndexedDB();
  const errors = [];
  const store = makeStore(fake, { errors });
  assert.equal(await store.save("ctx", { text: "сохранённый", strokes: [] }), true);

  fake.control.failNextPut = true;
  assert.equal(await store.save("ctx", { text: "только в RAM", strokes: [[5]] }), true);
  assert.equal(errors.length, 1);
  assert.equal(errors[0].error.code, "storage-error");
  assert.deepEqual(
    [errors[0].details.operation, errors[0].details.contextId, errors[0].details.fallback],
    ["save", "ctx", "memory"],
  );
  // В этой сессии виден RAM-вариант, после перезагрузки — прежняя запись базы.
  assert.deepEqual(await store.load("ctx"), { text: "только в RAM", strokes: [[5]] });
  const reopened = makeStore(fake, {});
  assert.deepEqual(await reopened.load("ctx"), { text: "сохранённый", strokes: [] });
});

test("ошибка чтения: load отдаёт RAM-кэш и уведомляет", async () => {
  const fake = createFakeIndexedDB();
  const errors = [];
  const store = makeStore(fake, { errors });
  await store.save("ctx", { text: "кешированный", strokes: [] });
  fake.control.failNextGet = true;
  assert.deepEqual(await store.load("ctx"), { text: "кешированный", strokes: [] });
  assert.equal(errors.length, 1);
  assert.equal(errors[0].details.operation, "load");
  assert.equal(errors[0].details.fallback, "memory");
});

test("ошибка удаления: в этой сессии черновика нет (tombstone), запись базы не воскрешает его здесь", async () => {
  const fake = createFakeIndexedDB();
  const errors = [];
  const store = makeStore(fake, { errors });
  await store.save("ctx", { text: "надо удалить", strokes: [] });

  fake.control.failNextDelete = true;
  assert.equal(await store.clear("ctx"), true);
  assert.equal(errors.length, 1);
  assert.equal(errors[0].details.operation, "clear");
  assert.equal(await store.load("ctx"), null, "в этом экземпляре удаление применено в RAM");
  // Новый экземпляр удаления не видел: запись в базе неудалённая осталась.
  const reopened = makeStore(fake, {});
  assert.deepEqual(await reopened.load("ctx"), { text: "надо удалить", strokes: [] });
});

test("неверные аргументы: безопасный отказ, сохранённый черновик не тронут", async () => {
  const fake = createFakeIndexedDB();
  const errors = [];
  const store = makeStore(fake, { errors });
  assert.equal(await store.save("ctx", { text: "рабочий", strokes: [[1]] }), true);

  assert.equal(await store.save("ctx", null), false);
  assert.equal(await store.save("ctx", { text: 42, strokes: [] }), false);
  assert.equal(await store.save("ctx", { text: "без штрихов" }), false);
  assert.equal(await store.save("ctx", { strokes: [] }), false);
  assert.equal(await store.save("ctx", { text: "x", strokes: "не массив" }), false);
  assert.equal(await store.save("ctx", { text: "x", strokes: [() => {}] }), false, "функции не клонируются");
  assert.equal(await store.save("", { text: "x", strokes: [] }), false);
  assert.equal(await store.save(undefined, { text: "x", strokes: [] }), false);
  assert.equal(await store.load(""), null);
  assert.equal(await store.load(null), null);
  assert.equal(await store.clear(""), false);

  assert.deepEqual(await store.load("ctx"), { text: "рабочий", strokes: [[1]] });
  assert.ok(errors.length >= 1, "отказы уведомлены");
  assert.ok(errors.every((entry) => entry.error.code === "invalid-argument"));
});

test("битая запись в базе: load возвращает null с уведомлением и запись можно перезаписать", async () => {
  const fake = createFakeIndexedDB();
  const errors = [];
  const store = makeStore(fake, { errors });
  await store.save("ctx", { text: "хороший", strokes: [] });

  const raw = fake.records();
  assert.equal(raw.length, 1);
  raw[0].text = 42; // намеренная порча сохранённой записи

  const reopenedErrors = [];
  const reopened = makeStore(fake, { errors: reopenedErrors });
  assert.equal(await reopened.load("ctx"), null);
  assert.equal(reopenedErrors.length, 1);
  assert.equal(reopenedErrors[0].error.code, "corrupt-record");

  assert.equal(await reopened.save("ctx", { text: "восстановленный", strokes: [] }), true);
  assert.deepEqual(await reopened.load("ctx"), { text: "восстановленный", strokes: [] });
});

test("падающий onError не ломает сохранение и чтение", async () => {
  const fake = createFakeIndexedDB();
  const throwing = () => {
    throw new Error("уведомление сломано");
  };
  const noScope = createNotebookDraftStore({ scope: "", indexedDB: fake.indexedDB, onError: throwing });
  assert.equal(await noScope.save("ctx", { text: "жив", strokes: [] }), true);
  assert.deepEqual(await noScope.load("ctx"), { text: "жив", strokes: [] });

  const store = createNotebookDraftStore({ scope: "alice", indexedDB: fake.indexedDB, onError: throwing });
  fake.control.failNextPut = true;
  assert.equal(await store.save("ctx", { text: "тоже жив", strokes: [] }), true);
  assert.deepEqual(await store.load("ctx"), { text: "тоже жив", strokes: [] });
});

test("documents: несколько документов проходят roundtrip с произвольными полями и изоляцией клонов", async () => {
  const fake = createFakeIndexedDB();
  const errors = [];
  const store = makeStore(fake, { errors });
  const documents = [
    {
      id: "sheet-1",
      strokes: [[{ x: 1, y: 2 }]],
      source: "data:image/png;base64,AAA",
      includeOriginal: true,
      title: "Первый",
      meta: { tags: ["a"] },
    },
    { id: "sheet-2", strokes: [], source: null, includeOriginal: false },
    { id: 3, strokes: [[{ x: 9 }]], extraNested: { deep: [1, { v: 2 }] } },
  ];
  const expected = {
    text: "текст",
    strokes: [[{ x: 1, y: 2 }]],
    documents: structuredClone(documents),
  };
  assert.equal(await store.save("ctx-1", { text: "текст", strokes: [[{ x: 1, y: 2 }]], documents }), true);
  // Правки исходных объектов и массива после save в черновик не попадают.
  documents[0].strokes[0][0].x = 999;
  documents[0].meta.tags.push("b");
  documents[1].includeOriginal = true;
  documents.push({ id: "sheet-4", strokes: [] });

  // Перезагрузка: новый экземпляр читает именно запись базы, а не RAM-кэш.
  const reopened = makeStore(fake, { errors });
  const loaded = await reopened.load("ctx-1");
  assert.deepEqual(loaded, expected);
  assert.equal(loaded.documents[0].source, "data:image/png;base64,AAA");
  assert.equal(loaded.documents.length, 3);
  // Правки результата load сохранённое тоже не портят.
  loaded.documents[0].strokes[0][0].x = 42;
  loaded.documents[2].extraNested.deep[1].v = 42;
  loaded.text = "подмена";
  assert.deepEqual(await reopened.load("ctx-1"), expected);
  assert.equal(errors.length, 0);
  // В записи базы рядом с прежними text/strokes лежит и documents.
  const raw = fake.records();
  assert.equal(raw.length, 1);
  assert.equal(raw[0].v, 1);
  assert.equal(raw[0].documents.length, 3);
  assert.equal(raw[0].documents[0].includeOriginal, true);
});

test("documents: legacy-запись без documents читается без ключа, пустой массив с ключом", async () => {
  const fake = createFakeIndexedDB();
  const store = makeStore(fake, {});
  assert.equal(await store.save("ctx", { text: "старый", strokes: [[1]] }), true);
  const raw = fake.records();
  assert.equal(raw.length, 1);
  assert.equal(raw[0].v, 1);
  assert.equal("documents" in raw[0], false, "legacy-запись не получает нового поля");

  const reopened = makeStore(fake, {});
  const legacy = await reopened.load("ctx");
  assert.deepEqual(legacy, { text: "старый", strokes: [[1]] });
  assert.equal("documents" in legacy, false, "load legacy-черновика без ключа documents");

  // Запись с документами, из которой поле убрали (формат до расширения),
  // новым кодом читается как прежний черновик.
  assert.equal(
    await store.save("ctx-docs", { text: "с листами", strokes: [], documents: [{ id: "a", strokes: [] }] }),
    true,
  );
  const rawDocs = fake.records().find((record) => record.contextId === "ctx-docs");
  assert.ok(rawDocs.documents, "в новой записи documents лежит рядом с text/strokes");
  delete rawDocs.documents;
  const stripped = await makeStore(fake, {}).load("ctx-docs");
  assert.deepEqual(stripped, { text: "с листами", strokes: [] });
  assert.equal("documents" in stripped, false);

  // Пустой массив — документы переданы: ключ на месте и в записи, и в load.
  assert.equal(await store.save("ctx-empty", { text: "пусто", strokes: [], documents: [] }), true);
  const emptyLoaded = await makeStore(fake, {}).load("ctx-empty");
  assert.deepEqual(emptyLoaded, { text: "пусто", strokes: [], documents: [] });
  assert.equal("documents" in emptyLoaded, true);

  // Следующая запись без documents снова становится legacy во всех смыслах.
  assert.equal(await store.save("ctx-empty", { text: "снова legacy", strokes: [] }), true);
  const againLegacy = await makeStore(fake, {}).load("ctx-empty");
  assert.deepEqual(againLegacy, { text: "снова legacy", strokes: [] });
  assert.equal("documents" in againLegacy, false);
});

test("documents: quota — RAM отдаёт новые документы, база прежние; чаты и scope не пересекаются", async () => {
  const fake = createFakeIndexedDB();
  const errors = [];
  const alice = makeStore(fake, { scope: "alice", errors });
  const v1 = { id: "a", strokes: [[1]], source: "data:image/png;base64,AAA", includeOriginal: true };
  assert.equal(await alice.save("chat-1", { text: "v1", strokes: [], documents: [v1] }), true);
  assert.equal(
    await alice.save("chat-2", { text: "другой чат", strokes: [], documents: [{ id: "b", strokes: [[2]] }] }),
    true,
  );

  fake.control.failNextPut = true;
  const v2Documents = [
    { id: "a", strokes: [[9]], source: "data:image/png;base64,BBB", includeOriginal: false },
    { id: "c", strokes: [] },
  ];
  assert.equal(await alice.save("chat-1", { text: "v2 только RAM", strokes: [], documents: v2Documents }), true);
  assert.equal(errors.length, 1);
  assert.equal(errors[0].error.code, "storage-error");
  assert.deepEqual(
    [errors[0].details.operation, errors[0].details.contextId, errors[0].details.fallback],
    ["save", "chat-1", "memory"],
  );
  assert.deepEqual(await alice.load("chat-1"), { text: "v2 только RAM", strokes: [], documents: v2Documents });

  // После перезагрузки видна прежняя запись базы, второй чат не тронут.
  const aliceAgain = makeStore(fake, { scope: "alice" });
  assert.deepEqual(await aliceAgain.load("chat-1"), { text: "v1", strokes: [], documents: [v1] });
  assert.deepEqual(await aliceAgain.load("chat-2"), {
    text: "другой чат",
    strokes: [],
    documents: [{ id: "b", strokes: [[2]] }],
  });

  // Другой владелец тот же чат не видит и своей записью его не затирает.
  const bob = makeStore(fake, { scope: "bob" });
  assert.equal(await bob.load("chat-1"), null);
  assert.equal(
    await bob.save("chat-1", { text: "bob", strokes: [], documents: [{ id: "z", strokes: [] }] }),
    true,
  );
  assert.deepEqual(await bob.load("chat-1"), { text: "bob", strokes: [], documents: [{ id: "z", strokes: [] }] });
  assert.deepEqual(await makeStore(fake, { scope: "alice" }).load("chat-1"), {
    text: "v1",
    strokes: [],
    documents: [v1],
  });
});

test("documents: невалидные документы отклоняют save и не трогают сохранённый черновик", async () => {
  const fake = createFakeIndexedDB();
  const errors = [];
  const store = makeStore(fake, { errors });
  const workingDocuments = [{ id: "ok", strokes: [[1]] }];
  assert.equal(await store.save("ctx", { text: "рабочий", strokes: [], documents: workingDocuments }), true);

  const badDocuments = [
    "не массив",
    null,
    [null],
    [["массив вместо объекта"]],
    [{ id: "a", strokes: [] }, { id: "a", strokes: [] }],
    [{ id: "", strokes: [] }],
    [{ id: "a", strokes: "не массив" }],
    [{ id: "a", source: 42 }],
    [{ id: "a", includeOriginal: "да" }],
    [{ id: "a", strokes: [() => {}] }],
    [{ id: "a", extra: () => {} }],
  ];
  for (const documents of badDocuments) {
    assert.equal(
      await store.save("ctx", { text: "плохой", strokes: [], documents }),
      false,
      "невалидные documents отклонены",
    );
  }
  assert.deepEqual(await store.load("ctx"), { text: "рабочий", strokes: [], documents: workingDocuments });
  assert.ok(errors.length > 0, "отказы уведомлены");
  assert.ok(errors.every((entry) => entry.error.code === "invalid-argument"));

  // Документ без id — произвольный объект данных, стор его принимает.
  const noIdDocuments = [{ strokes: [[3]], source: "data:image/png;base64,CCC" }];
  assert.equal(await store.save("ctx-2", { text: "без id", strokes: [], documents: noIdDocuments }), true);
  assert.deepEqual(await store.load("ctx-2"), { text: "без id", strokes: [], documents: noIdDocuments });
});

test("documents: битая запись с документами — load null с уведомлением, запись можно перезаписать", async () => {
  const fake = createFakeIndexedDB();
  const store = makeStore(fake, {});
  assert.equal(
    await store.save("ctx", { text: "хороший", strokes: [], documents: [{ id: "a", strokes: [] }] }),
    true,
  );
  const raw = fake.records();
  assert.equal(raw.length, 1);
  raw[0].documents = [{ id: "a", strokes: "бито" }];

  const errors = [];
  const reopened = makeStore(fake, { errors });
  assert.equal(await reopened.load("ctx"), null);
  assert.equal(errors.length, 1);
  assert.equal(errors[0].error.code, "corrupt-record");
  assert.equal(await reopened.save("ctx", { text: "восстановленный", strokes: [] }), true);
  assert.deepEqual(await reopened.load("ctx"), { text: "восстановленный", strokes: [] });
});
