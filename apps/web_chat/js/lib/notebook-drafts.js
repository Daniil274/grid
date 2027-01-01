/**
 * Устойчивый локальный черновик блокнота: текст и рукописные штрихи одного
 * контекста (чата/страницы), переживающий перезагрузку страницы.
 *
 * Контракт:
 *
 *   const drafts = createNotebookDraftStore({ scope, onError });
 *   await drafts.save(contextId, { text, strokes, documents });
 *   // strokes — массив штрихов; documents — необязательный массив документов
 *   const draft = await drafts.load(contextId);
 *   // { text, strokes } | { text, strokes, documents } | null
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
 * - `documents` необязателен. Если передан (даже пустым массивом) — это
 *   произвольный массив сериализуемых документов (листов): каждый элемент —
 *   обычный объект с любыми полями (`id`, `strokes`, `source` с dataURL,
 *   `includeOriginal` и др.), все поля сохраняются как есть. Стор схему
 *   листа не навязывает, кроме общих правил элемента: `id` при наличии —
 *   непустая строка или конечное число и уникален в массиве, а известные
 *   поля `strokes`/`source`/`includeOriginal` при наличии имеют ожидаемые
 *   типы (массив / строка или null / boolean).
 * - Старый формат сохранён: запись в IndexedDB по-прежнему `v: 1`, поле
 *   `documents` пишется только когда передано. Запись без него читается как
 *   раньше, и `load` возвращает тогда `{ text, strokes }` без ключа
 *   `documents`; старый код запись с `documents` тоже прочтёт по
 *   `text`/`strokes`, проигнорировав новое поле.
 * - Входные `strokes` и `documents` клонируются один раз при вызове `save`,
 *   а `load` возвращает свежий клон: дальнейшая мутация массивов вызывающим
 *   кодом не портит сохранённое содержимое. Длинные строки (dataURL
 *   изображений) при этом не копируются: примитивы в JS неизменяемы и
 *   переиспользуются как есть, клонируются только контейнеры (объекты и
 *   массивы). Внутренняя RAM-копия уже сделанного снимка не дублирует его
 *   второй раз, поэтому сохранение при каждом вводе не порождает лишних
 *   копий изображений.
 *
 * Возвращаемые значения: `save`/`clear` разрешаются в `true`, если операция
 * применена (в IndexedDB или в RAM-fallback), и в `false`, если отказано
 * валидацией или операция устарела относительно более новой записи.
 * `load` разрешается в `{ text, strokes }` (legacy без документов),
 * `{ text, strokes, documents }` или `null`, если черновика нет.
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

/**
 * Глубокий клон сериализуемых данных (`strokes` и `documents`).
 *
 * Примитивы возвращаются как есть: строки (в том числе длинные dataURL
 * изображений), числа, boolean, null и bigint неизменяемы, их «копия» —
 * та же ссылка, и при каждом вводе перетаскивать мегабайты заново не нужно.
 * Клонируются только контейнеры (массивы и обычные объекты). `seen`
 * сохраняет общие ссылки и циклические связи внутри одного снимка и заодно
 * не даёт одному и тому же поддереву клонироваться дважды.
 * Неклонируемые значения (функции, символы) бросают TypeError — вызывающий
 * превращает это в отказ `invalid-argument` при сохранении и в
 * `corrupt-record` при чтении. Прочие объекты (Date, Map и т.п.) отдаём
 * `structuredClone`, где он есть.
 */
function cloneSerializable(value, seen = new WeakMap()) {
  if (
    value === null ||
    value === undefined ||
    typeof value === "string" ||
    typeof value === "number" ||
    typeof value === "boolean" ||
    typeof value === "bigint"
  ) {
    return value;
  }
  if (typeof value !== "object") {
    throw new TypeError("Значение нельзя сохранить как сериализуемые данные черновика.");
  }
  if (seen.has(value)) return seen.get(value);
  if (value instanceof Date) {
    const copy = new Date(value.getTime());
    seen.set(value, copy);
    return copy;
  }
  if (Array.isArray(value)) {
    const copy = new Array(value.length);
    seen.set(value, copy);
    let index = 0;
    while (index !== value.length) {
      if (index in value) copy[index] = cloneSerializable(value[index], seen);
      index += 1;
    }
    return copy;
  }
  const proto = Object.getPrototypeOf(value);
  if (proto === Object.prototype || proto === null) {
    const copy = proto === null ? Object.create(null) : {};
    seen.set(value, copy);
    for (const key of Object.keys(value)) {
      copy[key] = cloneSerializable(value[key], seen);
    }
    return copy;
  }
  if (typeof structuredClone === "function") {
    const copy = structuredClone(value);
    seen.set(value, copy);
    return copy;
  }
  const copy = JSON.parse(JSON.stringify(value));
  seen.set(value, copy);
  return copy;
}

/**
 * Проверить массив документов листа. Бросает TypeError при нарушении:
 * вызывающий сохраняет это как отказ при записи и как битую запись при
 * чтении. Схема полей документа остаётся на стороне вызывающего: здесь
 * только общие правила элемента (обычный объект, допустимый и уникальный
 * `id` при наличии, ожидаемые типы известных полей `strokes`, `source`,
 * `includeOriginal` при наличии). Остальные поля не проверяются по типу и
 * сохраняются как есть — лишь бы клонировались (см. cloneSerializable).
 */
function validateDocuments(documents) {
  if (!Array.isArray(documents)) {
    throw new TypeError("documents должен быть массивом.");
  }
  const ids = new Set();
  for (const doc of documents) {
    if (doc === null) throw new TypeError("Документ должен быть объектом.");
    if (typeof doc !== "object") throw new TypeError("Документ должен быть объектом.");
    if (Array.isArray(doc)) throw new TypeError("Документ должен быть объектом.");
    const docProto = Object.getPrototypeOf(doc);
    if (docProto !== Object.prototype) {
      if (docProto !== null) throw new TypeError("Документ должен быть обычным объектом.");
    }
    if (doc.id !== undefined) {
      const isTextId = typeof doc.id === "string" ? doc.id.trim() !== "" : false;
      const isNumberId = typeof doc.id === "number" ? Number.isFinite(doc.id) : false;
      const isBigIntId = typeof doc.id === "bigint";
      if (isTextId || isNumberId || isBigIntId) {
        const key = String(doc.id);
        if (ids.has(key)) throw new TypeError("У документов повторяющийся id.");
        ids.add(key);
      } else {
        throw new TypeError("id документа должен быть непустой строкой или конечным числом.");
      }
    }
    if (doc.strokes !== undefined) {
      if (!Array.isArray(doc.strokes)) throw new TypeError("strokes документа должен быть массивом.");
    }
    if (doc.source !== undefined) {
      if (doc.source !== null) {
        if (typeof doc.source !== "string") throw new TypeError("source документа должен быть строкой или null.");
      }
    }
    if (doc.includeOriginal !== undefined) {
      if (typeof doc.includeOriginal !== "boolean") {
        throw new TypeError("includeOriginal документа должен быть boolean.");
      }
    }
  }
}

/**
 * Клон черновика на границе `load`: один общий WeakMap на strokes и
 * documents сохраняет их общие ссылки, строки не копируются (см.
 * cloneSerializable). Legacy-черновик без documents клонируется без этого
 * ключа.
 */
function cloneDraft(draft) {
  const seen = new WeakMap();
  const copy = { text: draft.text, strokes: cloneSerializable(draft.strokes, seen) };
  if (draft.documents !== undefined) {
    copy.documents = cloneSerializable(draft.documents, seen);
  }
  return copy;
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

  /**
   * Запомнить ревизию в RAM, если она не старше уже лежащей там. Снимок не
   * клонируется вновь: внутренние черновики никем не мутируются, а наружу
   * отдаются только через cloneDraft на границе load, поэтому достаточно
   * хранить сам снимок — вторая копия (с dataURL) на каждый save не нужна.
   */
  function remember(contextId, rev, draft) {
    const current = memory.get(contextId);
    if (current && current.rev > rev) return;
    memory.set(contextId, { rev, draft: draft ? draft : null });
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
      // Один клон на чтение записи: общий WeakMap сохраняет общие ссылки
      // strokes/documents, строки dataURL при этом не копируются.
      const seen = new WeakMap();
      const draft = { text: record.text, strokes: cloneSerializable(record.strokes, seen) };
      if (record.documents !== undefined) {
        // Поле есть (даже пустой массив) — это не legacy: проверяем форму
        // документов и кладём ключ рядом с text/strokes. Битые документы
        // делают запись битой целиком, как и битые text/strokes.
        validateDocuments(record.documents);
        draft.documents = cloneSerializable(record.documents, seen);
      }
      return { rev: record.rev, draft };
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
    // documents пишется только когда передано: legacy-запись остаётся
    // ровно прежней, а запись с документами старый код всё равно прочтёт
    // по text/strokes (поле просто проигнорируется).
    if (entry.draft.documents !== undefined) {
      record.documents = entry.draft.documents;
    }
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
    const hasDocuments = draft ? draft.documents !== undefined : false;
    if (
      !draft ||
      typeof draft !== "object" ||
      Array.isArray(draft) ||
      typeof draft.text !== "string" ||
      !Array.isArray(draft.strokes) ||
      (hasDocuments ? !Array.isArray(draft.documents) : false)
    ) {
      invalidArgument("save", ctx, "save требует { text: string, strokes: Array, documents?: Array }.");
      return Promise.resolve(false);
    }
    // Снимаем клон синхронно при вызове: последующие правки массивов
    // вызывающим кодом не должны менять то, что успеет записать очередь.
    // Общий WeakMap на strokes и documents сохраняет их общие ссылки;
    // строки dataURL не копируются (см. cloneSerializable), поэтому такой
    // снимок при каждом вводе не тащит изображения заново.
    let snapshot;
    try {
      if (hasDocuments) validateDocuments(draft.documents);
      const seen = new WeakMap();
      snapshot = { text: draft.text, strokes: cloneSerializable(draft.strokes, seen) };
      if (hasDocuments) snapshot.documents = cloneSerializable(draft.documents, seen);
    } catch (error) {
      const wrapped = asError(error, "invalid-argument", "strokes/documents нельзя сохранить как есть.");
      notify(wrapped, { operation: "save", contextId: ctx, code: wrapped.code, fallback: null });
      return Promise.resolve(false);
    }
    const entry = { rev: nextStamp(), draft: snapshot };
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
