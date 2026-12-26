/**
 * Устойчивый локальный черновик блокнота: текст и рукописные штрихи одного
 * контекста (чата/страницы), переживающий перезагрузку страницы.
 *
 * Контракт:
 *
 *   const drafts = createNotebookDraftStore({ scope, onError });
 *   await drafts.save(contextId, { text, strokes }); // strokes — массив штрихов
 *   const draft = await drafts.load(contextId);      // { text, strokes } | null
 *   await drafts.clear(contextId);
 *
 * Свойства и гарантии:
 *
 * - `scope` — обязательный владелец черновиков (например, id пользователя).
 *   Записи разных scope никогда не пересекаются, даже для одного contextId,
 *   а внутри scope черновики разных contextId независимы. Без scope (или с
 *   пустым/нестроковым) стор не пишет в IndexedDB вовсе: он работает только
 *   в RAM этого экземпляра и один раз уведомляет через `onError`
 *   (ошибка с `code: "missing-scope"`).
 * - Все операции одного стора выполняются строго по очереди в порядке
 *   вызовов: `save`/`clear`, не дождавшиеся `await`, не могут перегнать друг
 *   друга, а `load` видит все записи, вызванные раньше него.
 * - Каждая мутация получает монотонную ревизию в момент вызова. Запись и
 *   удаление в IndexedDB условны: внутри транзакции сначала читается текущая
 *   запись, и устаревшая операция (вызванная раньше той, что уже успела
 *   записать другой экземпляр/вкладка) не перезаписывает и не удаляет более
 *   новый черновик. Такие операции завершаются значением `false`.
 * - Безопасный отказ: методы никогда не отклоняются (не бросают) из-за
 *   хранилища или неверных аргументов. Неверные аргументы не трогают уже
 *   сохранённый черновик и завершаются `false` (`load` — `null`).
 * - Ошибки хранилища уходят в `onError(error, details)` (details:
 *   `{ operation, contextId, code, fallback }`), а сама операция применяется
 *   к in-memory fallback этого экземпляра: черновик остаётся доступен в
 *   текущей сессии, но не обещает пережить перезагрузку. Если открыть
 *   IndexedDB не удалось (нет API, приватный режим, отказ при открытии),
 *   экземпляр навсегда переходит в RAM-режим после одного уведомления.
 *   Нерабочее тело `onError` не должно ломать сохранение: исключения из
 *   него проглатываются.
 * - Данные никогда не покидают браузер: ни сети, ни localStorage, ни других
 *   хранилищ — только IndexedDB (и RAM в fallback-режиме).
 * - Входные `strokes` клонируются при вызове `save`, а `load` возвращает
 *   свежий клон: дальнейшая мутация массивов вызывающим кодом не портит
 *   сохранённое содержимое. Возвращается только `{ text, strokes }`.
 *
 * Возвращаемые значения: `save`/`clear` разрешаются в `true`, если операция
 * применена (в IndexedDB или в RAM-fallback), и в `false`, если отказано
 * валидацией или операция устарела относительно более новой записи.
 * `load` разрешается в `{ text, strokes }` или `null`, если черновика нет.
 *
 * Необязательные параметры для тестов — `indexedDB` (по умолчанию
 * `globalThis.indexedDB`) и `now` (по умолчанию `Date.now`, источник
 * ревизий). Остальным вызывающим достаточно `{ scope, onError }`.
 */

const DB_NAME = "grid-notebook-drafts";
const DB_VERSION = 1;
const STORE_NAME = "drafts";

/** Ошибка с машинным кодом для `onError` и деталей уведомления. */
function codedError(code, message) {
  const error = new Error(message);
  error.code = code;
  return error;
}

/** Привести произвольное исключение хранилища к Error с кодом. */
function asError(error, code, message) {
  if (error instanceof Error) {
    try {
      // Перезаписываем и числовой legacy-code у DOMException: контракт
      // стора — стабильные строковые коды в onError и details.
      error.code = code;
    } catch {
      // У DOMException code может быть getter-only: обернём ниже.
    }
    if (error.code === code) return error;
    const wrapped = new Error(error.message, { cause: error });
    wrapped.name = error.name;
    wrapped.code = code;
    return wrapped;
  }
  const wrapped = new Error(message, { cause: error });
  wrapped.code = code;
  if (error && typeof error === "object" && typeof error.name === "string") {
    wrapped.name = error.name;
  }
  return wrapped;
}

/**
 * Идентификатор владельца/контекста приводится к строке. Допустимы непустые
 * строки и конечные числа/bigint; всё остальное — не идентификатор.
 */
function normalizeId(value) {
  if (typeof value === "string" && value.trim()) return value;
  if (typeof value === "number" && Number.isFinite(value)) return String(value);
  if (typeof value === "bigint") return String(value);
  return null;
}

/** Глубокий клон штрихов; неклонируемые значения бросают (отказ при сохранении). */
function cloneStrokes(strokes) {
  if (typeof structuredClone === "function") return structuredClone(strokes);
  return JSON.parse(JSON.stringify(strokes));
}

function cloneDraft(draft) {
  return { text: draft.text, strokes: cloneStrokes(draft.strokes) };
}

/** Промис по запросу IndexedDB. */
function requestResult(request) {
  return new Promise((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () =>
      reject(request.error ?? codedError("storage-error", "Запрос IndexedDB завершился ошибкой."));
  });
}

/**
 * Промис завершения транзакции. Обработчик `catch` навешивается сразу, чтобы
 * упавшая транзакция не выглядела как unhandled rejection, пока операция
 * разбирается с ошибкой запроса.
 */
function txCompletion(tx) {
  const completion = new Promise((resolve, reject) => {
    tx.oncomplete = () => resolve();
    tx.onerror = () =>
      reject(tx.error ?? codedError("storage-error", "Транзакция IndexedDB завершилась ошибкой."));
    tx.onabort = () =>
      reject(tx.error ?? codedError("storage-error", "Транзакция IndexedDB прервана."));
  });
  completion.catch(() => {});
  return completion;
}

/** Открыть базу, при апгрейде создав хранилище черновиков. */
function openRequest(impl) {
  return new Promise((resolve, reject) => {
    let request;
    try {
      request = impl.open(DB_NAME, DB_VERSION);
    } catch (error) {
      reject(error);
      return;
    }
    request.onupgradeneeded = () => {
      try {
        const db = request.result;
        const names = db.objectStoreNames;
        const exists =
          typeof names?.contains === "function"
            ? names.contains(STORE_NAME)
            : [...(names ?? [])].includes(STORE_NAME);
        if (!exists) db.createObjectStore(STORE_NAME);
      } catch (error) {
        reject(error);
      }
    };
    request.onsuccess = () => resolve(request.result);
    request.onerror = () =>
      reject(request.error ?? codedError("storage-error", "Не удалось открыть базу черновиков."));
  });
}

/**
 * Создать стор черновиков одного владельца. См. контракт в шапке файла.
 *
 * @param {object} [options]
 * @param {string} [options.scope] обязательный владелец (id пользователя)
 * @param {(error: Error, details: object) => void} [options.onError]
 * @param {object} [options.indexedDB] реализация IndexedDB (для тестов)
 * @param {() => number} [options.now] источник времени ревизий (для тестов)
 * @returns {{ load: Function, save: Function, clear: Function }}
 */
export function createNotebookDraftStore(options = {}) {
  const opts = options && typeof options === "object" ? options : {};
  const scope = normalizeId(opts.scope);
  const onError = typeof opts.onError === "function" ? opts.onError : null;
  const injectedIndexedDB = opts.indexedDB;
  const nowFn = typeof opts.now === "function" ? opts.now : () => Date.now();

  /**
   * In-memory состояние: либо RAM-only стор без scope, либо кэш/overlay для
   * записей, которые IndexedDB подтвердить не смог. Значение — последняя
   * принятая ревизия контекста; `draft: null` — tombstone удаления, чтобы
   * неудалённая в IndexedDB запись не «воскресала» в этом экземпляре.
   */
  const memory = new Map();

  // "pending" — IndexedDB ещё не пробовали; "ready" — база открыта;
  // "memory" — базой пользоваться нельзя, только RAM.
  let storageState = scope ? "pending" : "memory";
  let dbHandle = null;
  let dbPromise = null;

  // Монотонная ревизия: следующий штамп всегда больше предыдущего, даже если
  // часы в один миллисекундный тик не продвинулись.
  let lastStamp = 0;
  function nextStamp() {
    let raw;
    try {
      raw = nowFn();
    } catch {
      raw = Date.now();
    }
    let time = Number(raw);
    if (!Number.isFinite(time)) time = Date.now();
    const stamp = Math.max(Math.trunc(time), lastStamp + 1);
    lastStamp = stamp;
    return stamp;
  }

  // Очередь: операции стора идут строго по порядку вызовов, одна за другой.
  let tail = Promise.resolve();
  function enqueue(task) {
    const result = tail.then(task, task);
    tail = result.then(
      () => undefined,
      () => undefined,
    );
    return result;
  }

  /** Уведомить вызывающего; падающий обратный вызов стор не ломает. */
  function notify(error, details) {
    if (!onError) return;
    try {
      onError(error, details);
    } catch {
      // Уведомление — не часть сохранения, его сбой игнорируем.
    }
  }

  function invalidArgument(operation, contextId, message) {
    const error = codedError("invalid-argument", message);
    notify(error, { operation, contextId, code: error.code, fallback: null });
    return error;
  }

  // Ключ записи включает scope с длиной через JSON-массив: коллизий вида
  // scope="a\0b" + ctx="c" против scope="a" + ctx="b\0c" не возникает.
  function keyFor(contextId) {
    return JSON.stringify([scope, contextId]);
  }

  /** Запомнить ревизию в RAM, если она не старше уже лежащей там. */
  function remember(contextId, rev, draft) {
    const current = memory.get(contextId);
    if (current && current.rev > rev) return;
    memory.set(contextId, { rev, draft: draft ? cloneDraft(draft) : null });
  }

  /**
   * Разобрать сырую запись из IndexedDB. Чужая/битая запись — `null`
   * (считается отсутствующей, но подлежит перезаписи/удалению).
   */
  function parseRecord(record, contextId) {
    if (!record || typeof record !== "object" || Array.isArray(record)) return null;
    if (record.v !== 1 || record.scope !== scope || record.contextId !== contextId) return null;
    if (typeof record.text !== "string" || !Array.isArray(record.strokes)) return null;
    if (typeof record.rev !== "number" || !Number.isFinite(record.rev)) return null;
    try {
      return { rev: record.rev, draft: { text: record.text, strokes: cloneStrokes(record.strokes) } };
    } catch {
      return null;
    }
  }

  /**
   * База для операции или `null` (RAM-режим). Неоткрывшийся IndexedDB
   * переводит экземпляр в RAM-режим навсегда и уведомляет один раз.
   */
  function ensureDb(operation, contextId) {
    if (storageState === "memory") return Promise.resolve(null);
    if (storageState === "ready") return Promise.resolve(dbHandle);
    if (!dbPromise) {
      dbPromise = (async () => {
        const impl = injectedIndexedDB !== undefined ? injectedIndexedDB : globalThis.indexedDB;
        if (!impl || typeof impl.open !== "function") {
          throw codedError("storage-unavailable", "IndexedDB недоступен в этой среде.");
        }
        const db = await openRequest(impl);
        dbHandle = db;
        storageState = "ready";
        return db;
      })();
      dbPromise.catch(() => {});
    }
    return dbPromise.then(
      (db) => db,
      (error) => {
        if (storageState !== "memory") {
          storageState = "memory";
          dbPromise = null;
          const wrapped = asError(error, "storage-error", "Не удалось открыть IndexedDB.");
          notify(wrapped, {
            operation,
            contextId,
            code: wrapped.code,
            fallback: "memory",
          });
        }
        return null;
      },
    );
  }

  async function idbGet(db, contextId) {
    const tx = db.transaction(STORE_NAME, "readonly");
    const completion = txCompletion(tx);
    const record = await requestResult(tx.objectStore(STORE_NAME).get(keyFor(contextId)));
    await completion;
    return record;
  }

  /**
   * Условная запись в одной транзакции: читаем текущую запись и пишем поверх
   * только если наша ревизия не старше неё.
   */
  async function idbPut(db, contextId, entry) {
    const tx = db.transaction(STORE_NAME, "readwrite");
    const completion = txCompletion(tx);
    const store = tx.objectStore(STORE_NAME);
    const existingRaw = await requestResult(store.get(keyFor(contextId)));
    const existing = parseRecord(existingRaw, contextId);
    if (existing && existing.rev > entry.rev) {
      await completion;
      return { status: "stale", existing };
    }
    const record = {
      v: 1,
      scope,
      contextId,
      rev: entry.rev,
      text: entry.draft.text,
      strokes: entry.draft.strokes,
    };
    await requestResult(store.put(record, keyFor(contextId)));
    await completion;
    return { status: "written" };
  }

  /** Условное удаление: не трогаем запись ревизии новее штампа удаления. */
  async function idbDelete(db, contextId, stamp) {
    const tx = db.transaction(STORE_NAME, "readwrite");
    const completion = txCompletion(tx);
    const store = tx.objectStore(STORE_NAME);
    const key = keyFor(contextId);
    const existingRaw = await requestResult(store.get(key));
    if (existingRaw === undefined) {
      await completion;
      return { status: "absent" };
    }
    const existing = parseRecord(existingRaw, contextId);
    if (existing && existing.rev > stamp) {
      await completion;
      return { status: "stale", existing };
    }
    await requestResult(store.delete(key));
    await completion;
    return { status: "deleted" };
  }

  function memoryDraft(contextId) {
    const entry = memory.get(contextId);
    return entry && entry.draft ? cloneDraft(entry.draft) : null;
  }

  async function loadOp(contextId) {
    const db = await ensureDb("load", contextId);
    if (!db) return memoryDraft(contextId);
    let record;
    try {
      record = await idbGet(db, contextId);
    } catch (error) {
      const wrapped = asError(error, "storage-error", "Не удалось прочитать черновик.");
      notify(wrapped, { operation: "load", contextId, code: wrapped.code, fallback: "memory" });
      return memoryDraft(contextId);
    }
    if (record === undefined) return memoryDraft(contextId);
    const parsed = parseRecord(record, contextId);
    if (!parsed) {
      const error = codedError("corrupt-record", "Сохранённый черновик повреждён или чужой.");
      notify(error, { operation: "load", contextId, code: error.code, fallback: "memory" });
      return memoryDraft(contextId);
    }
    const cached = memory.get(contextId);
    if (cached && cached.rev >= parsed.rev) {
      return cached.draft ? cloneDraft(cached.draft) : null;
    }
    remember(contextId, parsed.rev, parsed.draft);
    return cloneDraft(parsed.draft);
  }

  async function saveOp(contextId, entry) {
    const db = await ensureDb("save", contextId);
    if (!db) {
      remember(contextId, entry.rev, entry.draft);
      return true;
    }
    try {
      const result = await idbPut(db, contextId, entry);
      if (result.status === "stale") {
        remember(contextId, result.existing.rev, result.existing.draft);
        return false;
      }
      remember(contextId, entry.rev, entry.draft);
      return true;
    } catch (error) {
      const wrapped = asError(error, "storage-error", "Не удалось сохранить черновик.");
      notify(wrapped, { operation: "save", contextId, code: wrapped.code, fallback: "memory" });
      remember(contextId, entry.rev, entry.draft);
      return true;
    }
  }

  async function clearOp(contextId, stamp) {
    const db = await ensureDb("clear", contextId);
    if (!db) {
      remember(contextId, stamp, null);
      return true;
    }
    try {
      const result = await idbDelete(db, contextId, stamp);
      if (result.status === "stale") {
        remember(contextId, result.existing.rev, result.existing.draft);
        return false;
      }
      remember(contextId, stamp, null);
      return true;
    } catch (error) {
      const wrapped = asError(error, "storage-error", "Не удалось удалить черновик.");
      notify(wrapped, { operation: "clear", contextId, code: wrapped.code, fallback: "memory" });
      // Tombstone в RAM: в этом экземпляре черновик не воскреснет из
      // неудалённой записи IndexedDB.
      remember(contextId, stamp, null);
      return true;
    }
  }

  if (!scope) {
    const error = codedError(
      "missing-scope",
      "createNotebookDraftStore без scope работает только в памяти и не сохраняет черновики.",
    );
    notify(error, { operation: "create", contextId: null, code: error.code, fallback: "memory" });
  }

  function load(contextId) {
    const ctx = normalizeId(contextId);
    if (!ctx) {
      invalidArgument("load", null, "load требует непустой contextId.");
      return Promise.resolve(null);
    }
    return enqueue(() => loadOp(ctx));
  }

  function save(contextId, draft) {
    const ctx = normalizeId(contextId);
    if (!ctx) {
      invalidArgument("save", null, "save требует непустой contextId.");
      return Promise.resolve(false);
    }
    if (
      !draft ||
      typeof draft !== "object" ||
      Array.isArray(draft) ||
      typeof draft.text !== "string" ||
      !Array.isArray(draft.strokes)
    ) {
      invalidArgument("save", ctx, "save требует { text: string, strokes: Array }.");
      return Promise.resolve(false);
    }
    // Клонируем синхронно при вызове: последующие правки массива вызывающим
    // кодом не должны менять то, что успеет записать очередь.
    let strokes;
    try {
      strokes = cloneStrokes(draft.strokes);
    } catch (error) {
      const wrapped = asError(error, "invalid-argument", "strokes нельзя сохранить как есть.");
      notify(wrapped, { operation: "save", contextId: ctx, code: wrapped.code, fallback: null });
      return Promise.resolve(false);
    }
    const entry = { rev: nextStamp(), draft: { text: draft.text, strokes } };
    return enqueue(() => saveOp(ctx, entry));
  }

  function clear(contextId) {
    const ctx = normalizeId(contextId);
    if (!ctx) {
      invalidArgument("clear", null, "clear требует непустой contextId.");
      return Promise.resolve(false);
    }
    const stamp = nextStamp();
    return enqueue(() => clearOp(ctx, stamp));
  }

  return { load, save, clear };
}
