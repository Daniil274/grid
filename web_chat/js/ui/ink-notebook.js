/**
 * Блокнот рукописных штрихов (перо/стилус, мышь и палец по умолчанию).
 *
 * Контракт интеграции:
 *   const notebook = createInkNotebook({ canvas, scrollArea, onChange });
 *   notebook.setStrokes(strokes);       // без уведомления, история сброшена
 *   notebook.getStrokes();              // глубокая копия штрихов
 *   notebook.setTool("pen" | "eraser" | "strokeEraser" | "hand");
 *   notebook.setPenWidth(1..16);        // ширина без нажимной вариации, по умолчанию 3
 *   notebook.setEraserWidth(2..80);     // диаметр обоих ластиков, по умолчанию 28
 *   notebook.setBackground(imgOrNull);  // декодированная картинка под разметкой
 *   notebook.setColor(cssHex);          // цвет новых штрихов, по умолчанию тёмный
 *   notebook.setShowOriginal(boolean);  // показывать ли фон на холсте (не в экспорте)
 *   notebook.setBackgroundPending(bool);// фон ещё декодируется: перо/ластики ждут, Рука работает
 *   notebook.setZoom(1..5);             // масштаб листа; notebook.getZoom()
 *   notebook.setDrawWithTouch(boolean); // совместимость: по умолчанию true, палец
 *                                       // рисует/стирает везде, кроме режима hand
 *   notebook.undo(); notebook.redo();   // true, если состояние изменилось
 *   notebook.refresh();                 // перемерить canvas и перерисовать
 *   notebook.toImage();                 // JPEG data URL или null (пусто)
 *   notebook.toImage({ maxSide });      // например миниатюра: { maxSide: 320 }
 *   notebook.toImageForStrokes(s, opts);// экспорт чужого листа, активный не тронут
 *   notebook.cancelStroke();            // отбросить текущий штрих/ластик
 *   notebook.destroy();                 // снять слушатели (дополнительно)
 *
 * Ластики не закрашивают белым, а переписывают векторные штрихи:
 * "eraser" вырезает часть штриха под траекторией (капсулой между соседними
 * событиями указателя, поэтому середина длинного отрезка и быстрый взмах
 * между редкими событиями тоже стираются), а "strokeEraser" удаляет весь
 * затронутый штрих. Смена инструмента во время жеста отменяет жест: черновик
 * пера исчезает, а ластик восстанавливает штрихи на момент pointerdown.
 *
 * onChange(strokes, { canUndo, canRedo }) вызывается один раз после
 * завершённого изменения: проведённого пера, пачки стёртых штрихов,
 * undo/redo. Во время движения пера уведомления нет — штрих ещё не
 * зафиксирован и при pointercancel/cancelStroke просто исчезает.
 *
 * Канонический формат штриха (то, что возвращают getStrokes/onChange):
 *   { points: [{ x, y, w }, ...], color?: "#rrggbb" }
 * Координаты без фона — в логических пикселях холста (CSS-пиксели его
 * содержимого), с фоном — в пикселях изображения. Цвет пишется в штрих
 * только если отличается от тёмного по умолчанию: старые штрихи без color
 * совместимы и рисуются тёмным. w — уже вычисленная ширина точки.
 * setStrokes терпим к внешним формам:
 * массив точек как сам штрих, { pts: [...] }, точки { x, y, pressure },
 * { x, y, width }, массивы [x, y, w?] и параллельные { x: [], y: [], w: [] }.
 *
 * Нажим: у пера с вариацией pressure из PointerEvent линейно задаёт ширину
 * от PEN_MIN_WIDTH при давлении 0 до PEN_MAX_WIDTH при давлении 1; эта кривая
 * не зависит от setPenWidth. Мышь, палец и перо без вариации (нет давления,
 * давление 0) рисуют постоянной шириной из setPenWidth (по умолчанию
 * PEN_DEFAULT_WIDTH, прежняя кривая без настроек). Уже сохранённые ширины
 * точек setPenWidth не пересчитывает. Точка из pointerup никогда не добавляется
 * в штрих пера: у отпущенного пера pressure равен 0, и такая точка дала бы
 * ложный сужающийся кончик (для ластика последняя точка pointerup, наоборот,
 * достраивает траекторию жеста).
 *
 * Координаты стабильны при прокрутке scrollArea и при ресайзе: точка PointerEvent
 * считается от текущего getBoundingClientRect() холста в логические пиксели,
 * а уже сохранённые штрихи при refresh() не пересчитываются, а перерисовываются
 * в новом размере backing store. ResizeObserver и resize окна вызывают
 * refresh() сами.
 *
 * Лист не бывает меньше штрихов: если после выхода из fullscreen или после
 * загрузки штрихи уходят за естественный размер уменьшенного холста, refresh()
 * растягивает CSS-размер canvas до границ штрихов с запасом (SHEET_EDGE_PADDING
 * плюс уже учтённая половина ширины линии), поэтому край листа достижим
 * прокруткой Рукой по обеим осям. Координаты при этом не меняются — растёт
 * только логический размер. Перед замером движок снимает собственные
 * inline-размеры, чтобы естественный размер режима (inline/fullscreen)
 * каждый раз пересчитывался заново, а повторный refresh с тем же
 * содержимым возвращает тот же финальный размер и не зацикливает
 * ResizeObserver. У пустого листа inline-размеров нет: его размер целиком
 * задаёт CSS.
 *
 * Экспорт toImage(): штрихи векторно перерисовываются на отдельном холсте с
 * белым (светлым) фоном, обрезкой по ограничивающему прямоугольнику штрихов
 * и длинной стороной не больше min(maxSide, 2048). Поэтому один и тот же вызов
 * годится и для отправки листа, и для миниатюры ({ maxSide: 256 }): при
 * уменьшении ширина линии не опускается ниже одного пикселя результата.
 *
 * Фон и масштаб: setBackground(decodedImageOrNull) кладёт под штрихи всю
 * картинку целиком (contain: пропорции сохранены, по краям возможны поля
 * холста), нарисовать пером вне картинки нельзя, ластики по-прежнему
 * действуют только на штрихи. Координаты при этом — пиксели изображения и
 * не зависят от resize/fullscreen/zoom (1..5, setZoom/getZoom; два пальца
 * на холсте тоже масштабируют). setShowOriginal(false) лишь прячет фон при
 * просмотре. Экспорт с фоном — всегда полный кадр изображения с пометками
 * независимо от показа оригинала; без штрихов экспорт по-прежнему null.
 * toImageForStrokes(strokes, options) экспортирует произвольный лист (для
 * неактивных листов при нескольких листах) и не трогает активные штрихи,
 * историю undo/redo и текущий жест. Опция options.background (картинка или
 * null) задаёт фон только этого экспорта, фон активного холста не меняется.
 */

export const PEN_MIN_WIDTH = 1;
export const PEN_MAX_WIDTH = 7;
export const PEN_DEFAULT_WIDTH = 3;
export const PEN_WIDTH_MIN = 1;
export const PEN_WIDTH_MAX = 16;
export const PEN_WIDTH_DEFAULT = PEN_DEFAULT_WIDTH;
export const ERASER_WIDTH_MIN = 2;
export const ERASER_WIDTH_MAX = 80;
export const ERASER_WIDTH_DEFAULT = 28;
export const INK_EXPORT_MAX_SIDE = 2048;
export const ZOOM_MIN = 1;
export const ZOOM_MAX = 5;
export const ZOOM_DEFAULT = 1;

const INK_COLOR = "#1f242b";
const EXPORT_BACKGROUND = "#ffffff";
const EXPORT_PADDING = 16;
const EXPORT_MAX_UPSCALE = 2;
const DEFAULT_EXPORT_QUALITY = 0.9;
const MAX_BACKING_SIZE = 4096;
const MAX_HISTORY = 100;
const MIN_POINT_DISTANCE = 1;
const SHEET_EDGE_PADDING = 16;
const TOOLS = new Set(["pen", "eraser", "strokeEraser", "hand"]);

/** Ширина пера по давлению 0..1; ноль и не-число означают «без вариации». */
export function inkWidthForPressure(pressure) {
  const value = Number(pressure);
  if (!Number.isFinite(value) || !(value > 0)) return PEN_DEFAULT_WIDTH;
  const clamped = Math.min(1, value);
  return round2(PEN_MIN_WIDTH + (PEN_MAX_WIDTH - PEN_MIN_WIDTH) * clamped);
}

function round2(value) {
  const rounded = Math.round(value * 100) / 100;
  return rounded === 0 ? 0 : rounded;
}

function finiteNumber(value) {
  if (value === null || value === undefined || value === "") return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
}

function positive(value) {
  const number = finiteNumber(value);
  return number !== null && number > 0 ? number : 0;
}

function clampWidth(value) {
  return Math.min(20, Math.max(0.5, value));
}

/** Цвет штриха из css-hex (#rgb/#rgba/#rrggbb/#rrggbbaa); прочее — не цвет. */
function validInkColor(value) {
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  return /^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$/.test(trimmed) ? trimmed : null;
}

/** Размер декодированной картинки одним объектом; null, если размера нет. */
function imageSizeOf(source) {
  if (!source || typeof source !== "object") return null;
  const width = positive(source.naturalWidth) || positive(source.width) || positive(source.videoWidth);
  const height = positive(source.naturalHeight) || positive(source.height) || positive(source.videoHeight);
  return width > 0 && height > 0 ? { width, height } : null;
}

/** Одна сохранённая точка из внешней формы; null, если координат нет. */
function normalizePoint(raw, fallbackWidth) {
  const source = Array.isArray(raw) ? { x: raw[0], y: raw[1], w: raw[2] } : raw;
  if (!source || typeof source !== "object") return null;
  const x = finiteNumber(source.x);
  const y = finiteNumber(source.y);
  if (x === null || y === null) return null;
  let width = finiteNumber(source.w ?? source.width ?? source.lineWidth);
  if (width === null) {
    const pressure = finiteNumber(source.pressure ?? source.p);
    width = pressure !== null && pressure > 0 ? inkWidthForPressure(pressure) : fallbackWidth;
  }
  return { x: round2(x), y: round2(y), w: round2(clampWidth(width)) };
}

/** Привести произвольный вход к каноническим штрихам (глубокая копия). */
export function normalizeStrokes(input) {
  if (!Array.isArray(input)) return [];
  const strokes = [];
  for (const rawStroke of input) {
    let rawPoints = null;
    let fallbackWidth = PEN_DEFAULT_WIDTH;
    if (Array.isArray(rawStroke)) {
      rawPoints = rawStroke;
    } else if (rawStroke && typeof rawStroke === "object") {
      fallbackWidth = clampWidth(finiteNumber(rawStroke.width ?? rawStroke.w) ?? PEN_DEFAULT_WIDTH);
      if (Array.isArray(rawStroke.points)) rawPoints = rawStroke.points;
      else if (Array.isArray(rawStroke.pts)) rawPoints = rawStroke.pts;
      else if (Array.isArray(rawStroke.x) && Array.isArray(rawStroke.y)) {
        rawPoints = rawStroke.x.map((x, index) => ({
          x,
          y: rawStroke.y[index],
          w: Array.isArray(rawStroke.w) ? rawStroke.w[index] : rawStroke.w,
        }));
      }
    }
    if (!rawPoints) continue;
    const points = [];
    for (const rawPoint of rawPoints) {
      const point = normalizePoint(rawPoint, fallbackWidth);
      if (point) points.push(point);
    }
    if (points.length) {
      const stroke = { points };
      const color = rawStroke && typeof rawStroke === "object" && !Array.isArray(rawStroke)
        ? validInkColor(rawStroke.color) : null;
      if (color) stroke.color = color;
      strokes.push(stroke);
    }
  }
  return strokes;
}

function cloneStrokes(strokes) {
  return strokes.map((stroke) => {
    const copy = { points: stroke.points.map((point) => ({ x: point.x, y: point.y, w: point.w })) };
    if (stroke.color) copy.color = stroke.color;
    return copy;
  });
}

/** Расстояние от точки до отрезка — основа попадания ластика. */
function distanceToSegment(px, py, x1, y1, x2, y2) {
  const dx = x2 - x1;
  const dy = y2 - y1;
  const lengthSq = dx * dx + dy * dy;
  let t = 0;
  if (lengthSq > 0) t = Math.min(1, Math.max(0, ((px - x1) * dx + (py - y1) * dy) / lengthSq));
  return Math.hypot(px - (x1 + dx * t), py - (y1 + dy * t));
}

/** Пересекаются ли отрезки (нужно расстоянию между отрезками ниже). */
function segmentsIntersect(a, b, c, d) {
  const cross = (ox, oy, px, py, qx, qy) => (px - ox) * (qy - oy) - (py - oy) * (qx - ox);
  const onSegment = (px, py, qx, qy, rx, ry) =>
    qx >= Math.min(px, rx) - 1e-12 && Math.max(px, rx) + 1e-12 >= qx &&
    qy >= Math.min(py, ry) - 1e-12 && Math.max(py, ry) + 1e-12 >= qy;
  const d1 = cross(c.x, c.y, d.x, d.y, a.x, a.y);
  const d2 = cross(c.x, c.y, d.x, d.y, b.x, b.y);
  const d3 = cross(a.x, a.y, b.x, b.y, c.x, c.y);
  const d4 = cross(a.x, a.y, b.x, b.y, d.x, d.y);
  if (((d1 > 0 && 0 > d2) || (0 > d1 && d2 > 0)) && ((d3 > 0 && 0 > d4) || (0 > d3 && d4 > 0))) return true;
  if (d1 === 0 && onSegment(c.x, c.y, a.x, a.y, d.x, d.y)) return true;
  if (d2 === 0 && onSegment(c.x, c.y, b.x, b.y, d.x, d.y)) return true;
  if (d3 === 0 && onSegment(a.x, a.y, c.x, c.y, b.x, b.y)) return true;
  if (d4 === 0 && onSegment(a.x, a.y, d.x, d.y, b.x, b.y)) return true;
  return false;
}

/** Расстояние между отрезками: ноль при пересечении, иначе минимум по концам. */
function distanceBetweenSegments(a, b, c, d) {
  if (segmentsIntersect(a, b, c, d)) return 0;
  return Math.min(
    distanceToSegment(a.x, a.y, c.x, c.y, d.x, d.y),
    distanceToSegment(b.x, b.y, c.x, c.y, d.x, d.y),
    distanceToSegment(c.x, c.y, a.x, a.y, b.x, b.y),
    distanceToSegment(d.x, d.y, a.x, a.y, b.x, b.y),
  );
}

/** Ластик-штрих стирает штрих целиком, если его траектория-капсула коснулась сегмента. */
function strokeHitByEraserSegment(stroke, e1, e2, radius) {
  const points = stroke.points;
  if (points.length === 1) {
    const point = points[0];
    return radius + point.w / 2 >= distanceToSegment(point.x, point.y, e1.x, e1.y, e2.x, e2.y);
  }
  for (let index = 1; points.length - index > 0; index += 1) {
    const a = points[index - 1];
    const b = points[index];
    if (radius + (a.w + b.w) / 4 >= distanceBetweenSegments(a, b, e1, e2)) return true;
  }
  return false;
}

/** Точка сегмента на параметре t; ширина линейно между концами, как при отрисовке. */
function pointOnSegment(a, b, t) {
  return {
    x: round2(a.x + (b.x - a.x) * t),
    y: round2(a.y + (b.y - a.y) * t),
    w: round2(clampWidth(a.w + (b.w - a.w) * t)),
  };
}

/** Знак под ластиком: минус внутри капсулы радиуса вокруг траектории, плюс снаружи. */
function eraseValue(a, b, t, e1, e2, radius) {
  const x = a.x + (b.x - a.x) * t;
  const y = a.y + (b.y - a.y) * t;
  const halfWidth = (a.w + (b.w - a.w) * t) / 2;
  return distanceToSegment(x, y, e1.x, e1.y, e2.x, e2.y) - (radius + halfWidth);
}

/**
 * Сохранившиеся части одного сегмента после прохода капсулы e1-e2.
 * Сегмент делится на мелкие пробы для поиска смен знака, а границы
 * стёртых кусков уточняются бисекцией, поэтому разрез попадает и в середину
 * длинного сегмента без промежуточных точек.
 */
function keptIntervalsForSegment(a, b, e1, e2, radius) {
  const length = Math.hypot(b.x - a.x, b.y - a.y);
  if (!(length > 1e-12)) return eraseValue(a, b, 0, e1, e2, radius) > 0 ? [[0, 1]] : [];
  if (distanceBetweenSegments(a, b, e1, e2) > radius + Math.max(a.w, b.w) / 2) return [[0, 1]];
  const steps = Math.max(8, Math.min(4096, Math.ceil(length / 0.5)));
  const values = [];
  for (let index = 0; steps - index >= 0; index += 1) {
    values.push(eraseValue(a, b, index / steps, e1, e2, radius));
  }
  const bisect = (lo, hi) => {
    const loOutside = eraseValue(a, b, lo, e1, e2, radius) > 0;
    let left = lo;
    let right = hi;
    for (let iteration = 0; 60 > iteration; iteration += 1) {
      const mid = (left + right) / 2;
      if ((eraseValue(a, b, mid, e1, e2, radius) > 0) === loOutside) left = mid; else right = mid;
    }
    return (left + right) / 2;
  };
  const erased = [];
  let runStart = !(values[0] > 0) ? 0 : null;
  for (let index = 1; steps >= index; index += 1) {
    const wasErased = !(values[index - 1] > 0);
    const isErased = !(values[index] > 0);
    if (isErased && !wasErased) runStart = bisect((index - 1) / steps, index / steps);
    else if (!isErased && wasErased) {
      erased.push([runStart === null ? (index - 1) / steps : runStart, bisect((index - 1) / steps, index / steps)]);
      runStart = null;
    }
  }
  if (runStart !== null) erased.push([runStart, 1]);
  const kept = [];
  let cursor = 0;
  for (const [start, end] of erased) {
    if (start > cursor) kept.push([cursor, start]);
    cursor = Math.max(cursor, end);
  }
  if (1 > cursor) kept.push([cursor, 1]);
  return kept.filter(([start, end]) => (end - start) * length > 1e-7);
}

/** Частичный ластик: разрезать штрих капсулой, вернув фрагменты по обе стороны. */
function cutStrokeByEraserSegment(stroke, e1, e2, radius) {
  const points = stroke.points;
  if (points.length === 1) {
    const point = points[0];
    const hit = radius + point.w / 2 >= distanceToSegment(point.x, point.y, e1.x, e1.y, e2.x, e2.y);
    return hit ? { changed: true, fragments: [] } : { changed: false, fragments: [stroke] };
  }
  const fragments = [];
  let current = null;
  let changed = false;
  const finish = () => {
    if (current && current.length) {
      const fragment = { points: current };
      if (stroke.color) fragment.color = stroke.color;
      fragments.push(fragment);
    }
    current = null;
  };
  const pushPoint = (point) => {
    if (!current) current = [];
    const last = current[current.length - 1];
    if (!last || Math.hypot(point.x - last.x, point.y - last.y) > 1e-9) current.push(point);
  };
  for (let index = 1; points.length > index; index += 1) {
    const a = points[index - 1];
    const b = points[index];
    const kept = keptIntervalsForSegment(a, b, e1, e2, radius);
    if (!kept.length) { changed = true; finish(); continue; }
    if (!(kept.length === 1 && kept[0][0] === 0 && kept[0][1] === 1)) changed = true;
    for (const [t0, t1] of kept) {
      const start = pointOnSegment(a, b, t0);
      const end = pointOnSegment(a, b, t1);
      const last = current ? current[current.length - 1] : null;
      const connects = Boolean(last) && t0 === 0 && !(Math.hypot(start.x - last.x, start.y - last.y) > 1e-9);
      if (current && !connects) finish();
      pushPoint(start);
      pushPoint(end);
    }
    if (1 > kept[kept.length - 1][1]) finish();
  }
  finish();
  return { changed, fragments };
}

/**
 * Создать блокнот на готовом canvas. scrollArea необязателен: он нужен
 * только режиму руки (перетаскивание с прокруткой) и наблюдению за resize.
 */
export function createInkNotebook({ canvas, scrollArea = null, onChange = null } = {}) {
  if (!canvas || typeof canvas.addEventListener !== "function") {
    throw new TypeError("createInkNotebook: требуется canvas с addEventListener");
  }
  let context = null;
  try {
    context = typeof canvas.getContext === "function" ? canvas.getContext("2d") : null;
  } catch { context = null; }
  const view = canvas.ownerDocument?.defaultView ?? globalThis;
  const notifyChange = typeof onChange === "function" ? onChange : null;
  let tool = "pen";
  // Палец рисует и стирает сразу, без отдельного переключателя в панели;
  // setDrawWithTouch сохранён для совместимости и по умолчанию включён.
  let drawWithTouch = true;
  let penWidth = PEN_WIDTH_DEFAULT;
  let eraserWidth = ERASER_WIDTH_DEFAULT;
  // Картинка под разметкой, её показ только в просмотре и масштаб листа.
  let background = null; // { source, width, height } в пикселях изображения
  let showOriginal = true;
  // Фон уже обещан панелью, но ещё не декодирован: рисовать нельзя (штрихи
  // легли бы в чужие координаты без трансформе картинки), Рука разрешена.
  // Успешный setBackground этот флаг снимает сам.
  let backgroundPending = false;
  let zoom = ZOOM_DEFAULT;
  let currentColor = INK_COLOR;
  let pinch = null; // два пальца: { aId, bId, points: Map, startDistance, startZoom }
  let destroyed = false;
  let strokes = [];
  let undoStack = [];
  let redoStack = [];
  let active = null;
  let logicalWidth = positive(canvas.clientWidth) || positive(canvas.width) || 300;
  let logicalHeight = positive(canvas.clientHeight) || positive(canvas.height) || 150;
  // Неувеличенный (zoom=1) размер листа в CSS-пикселях; refresh его хранит,
  // чтобы при скрытой панели не мерить размер по backing store.
  let baseWidth = logicalWidth;
  let baseHeight = logicalHeight;
  // Какие оси листа движок сам растянул inline-стилем под дальние штрихи:
  // только их refresh() и снимает перед очередным замером естественного размера.
  let appliedSheetWidth = false;
  let appliedSheetHeight = false;
  let backingWidth = Math.max(1, Math.round(positive(canvas.width) || logicalWidth));
  let backingHeight = Math.max(1, Math.round(positive(canvas.height) || logicalHeight));
  let resizeObserver = null;

  function readRect() {
    let rect = null;
    try {
      rect = typeof canvas.getBoundingClientRect === "function" ? canvas.getBoundingClientRect() : null;
    } catch { rect = null; }
    return {
      left: finiteNumber(rect?.left) ?? 0,
      top: finiteNumber(rect?.top) ?? 0,
      width: positive(rect?.width) || positive(canvas.clientWidth),
      height: positive(rect?.height) || positive(canvas.clientHeight),
    };
  }

  // Трансформ из координат штрихов в отображаемый лист: с фоном картинка
  // вписана целиком (contain, по центру), без фона просто масштаб зума.
  function strokeTransform(displayWidth = logicalWidth, displayHeight = logicalHeight) {
    if (background) {
      const scale = Math.min(displayWidth / background.width, displayHeight / background.height);
      return {
        scaleX: scale,
        scaleY: scale,
        offsetX: (displayWidth - background.width * scale) / 2,
        offsetY: (displayHeight - background.height * scale) / 2,
      };
    }
    return { scaleX: zoom, scaleY: zoom, offsetX: 0, offsetY: 0 };
  }

  // Точка события в отображаемых CSS-пикселях листа (до обратного трансформе).
  function displayPoint(event) {
    const rect = readRect();
    const scaleX = rect.width > 0 ? logicalWidth / rect.width : 1;
    const scaleY = rect.height > 0 ? logicalHeight / rect.height : 1;
    let x = null;
    let y = null;
    if (finiteNumber(event?.clientX) !== null && finiteNumber(event?.clientY) !== null) {
      x = (Number(event.clientX) - rect.left) * scaleX;
      y = (Number(event.clientY) - rect.top) * scaleY;
    } else if (finiteNumber(event?.offsetX) !== null && finiteNumber(event?.offsetY) !== null) {
      x = Number(event.offsetX) * scaleX;
      y = Number(event.offsetY) * scaleY;
    }
    if (x === null || y === null) return null;
    return { x: round2(x), y: round2(y) };
  }

  // Точка события в координатах штрихов (пиксели изображения с фоном).
  function logicalPoint(event) {
    const point = displayPoint(event);
    if (!point) return null;
    const transform = strokeTransform();
    if (!(transform.scaleX > 0) || !(transform.scaleY > 0)) return point;
    return {
      x: round2((point.x - transform.offsetX) / transform.scaleX),
      y: round2((point.y - transform.offsetY) / transform.scaleY),
    };
  }

  // Пером за пределами картинки рисовать нельзя (ластик это не ограничивает).
  function pointOutsideImage(point) {
    return Boolean(background && (0 > point.x || point.x > background.width || 0 > point.y || point.y > background.height));
  }

  // Ширина точки события: нажим действует только у настоящего пера и не
  // зависит от penWidth; остальные указатели берут настроенную ширину.
  function widthForEvent(event) {
    if (event?.pointerType !== "pen") return penWidth;
    const pressure = finiteNumber(event?.pressure);
    return pressure !== null && pressure > 0 ? inkWidthForPressure(pressure) : penWidth;
  }

  function isEraserMode(mode) {
    return mode === "eraser" || mode === "strokeEraser";
  }

  function capturePointer(pointerId) {
    if (pointerId === undefined || typeof canvas.setPointerCapture !== "function") return;
    try { canvas.setPointerCapture(pointerId); } catch { /*указатель уже отпущен*/ }
  }

  function releasePointer(pointerId) {
    if (pointerId === undefined || typeof canvas.releasePointerCapture !== "function") return;
    try { canvas.releasePointerCapture(pointerId); } catch { /*указатель уже отпущен*/ }
  }

  // touchAction решает, отдаём ли жест прокрутке: везде, кроме hand, палец
  // принадлежит рисованию/ластику и браузер не должен перехватывать жест.
  function syncCanvasStyle() {
    const style = canvas.style;
    if (!style || typeof style !== "object") return;
    try {
      style.touchAction = tool !== "hand" && drawWithTouch ? "none" : "auto";
      style.cursor = tool === "hand" ? "grab" : isEraserMode(tool) ? "cell" : "crosshair";
    } catch { /*стиль не критичен для работы штрихов*/ }
  }

  // Один штрих: круглые концы, ширина сегмента — средняя по его концам.
  function drawStroke(target, points, minUserWidth = 0, color = null) {
    if (!points.length || !target) return;
    const ink = validInkColor(color) || INK_COLOR;
    target.strokeStyle = ink;
    target.fillStyle = ink;
    target.lineCap = "round";
    target.lineJoin = "round";
    if (points.length === 1) {
      const point = points[0];
      target.beginPath();
      target.arc(point.x, point.y, Math.max(point.w, minUserWidth) / 2, 0, Math.PI * 2);
      target.fill();
      return;
    }
    for (let index = 1; points.length - index > 0; index += 1) {
      const a = points[index - 1];
      const b = points[index];
      target.beginPath();
      target.moveTo(a.x, a.y);
      target.lineTo(b.x, b.y);
      target.lineWidth = Math.max((a.w + b.w) / 2, minUserWidth);
      target.stroke();
    }
  }

  function render() {
    if (!context) return;
    const scaleX = backingWidth / logicalWidth;
    const scaleY = backingHeight / logicalHeight;
    try { if (typeof context.setTransform === "function") context.setTransform(scaleX, 0, 0, scaleY, 0, 0); } catch { return; }
    try { context.clearRect(0, 0, logicalWidth, logicalHeight); } catch { return; }
    const transform = strokeTransform();
    if (background && showOriginal && typeof context.drawImage === "function") {
      try {
        context.drawImage(
          background.source,
          transform.offsetX, transform.offsetY,
          background.width * transform.scaleX, background.height * transform.scaleY,
        );
      } catch { /*картинка не отрисовалась — штрихи важнее*/ }
    }
    try {
      if (typeof context.setTransform === "function") {
        context.setTransform(
          scaleX * transform.scaleX, 0, 0, scaleY * transform.scaleY,
          transform.offsetX * scaleX, transform.offsetY * scaleY,
        );
      }
    } catch { return; }
    for (const stroke of strokes) drawStroke(context, stroke.points, 0, stroke.color);
    if (active?.mode === "pen") drawStroke(context, active.points, 0, active.color);
  }

  function notify() {
    if (!notifyChange) return;
    notifyChange(cloneStrokes(strokes), { canUndo: undoStack.length > 0, canRedo: redoStack.length > 0 });
  }

  function pushHistory(baseline) {
    undoStack.push(baseline.slice());
    if (undoStack.length > MAX_HISTORY) undoStack.shift();
    redoStack.length = 0;
  }

  // Отбросить активный жест: перо исчезает, ластик восстанавливает штрихи.
  function discardActive() {
    if (!active) return false;
    const discarded = active;
    active = null;
    if (isEraserMode(discarded.mode) && discarded.baseline) strokes = discarded.baseline.slice();
    releasePointer(discarded.pointerId);
    // Восстановленные ластиком штрихи могли снова оказаться за краем листа.
    ensureSheetCoversStrokes();
    render();
    return true;
  }

  function matchesActive(event) {
    if (!active) return false;
    if (event?.pointerId === undefined || active.pointerId === undefined) return true;
    return event.pointerId === active.pointerId;
  }

  // Режим жеста: наконечник-ластик настоящего пера сильнее выбранного пера.
  function resolveMode(event) {
    if (tool === "hand") return "hand";
    if (event?.pointerType === "pen" && Number(event?.button) === 5) return "eraser";
    return tool;
  }

  function pointerAllowed(event, mode) {
    if (mode === "hand") return true;
    if (backgroundPending) return false;
    if (event?.pointerType === "touch") return drawWithTouch;
    return true;
  }

  // Провести ластик от предыдущей точки события до текущей: капсула между
  // редкими событиями тоже стирает, а не только сами точки на ней.
  // active помечает, что весь жест нужно фиксировать одной записью истории.
  function applyEraseSegment(from, to) {
    if (!from || !to || !isEraserMode(active?.mode)) return false;
    const radius = eraserWidth / 2;
    let erased = false;
    const kept = [];
    for (const stroke of strokes) {
      if (active.mode === "strokeEraser") {
        if (strokeHitByEraserSegment(stroke, from, to, radius)) erased = true; else kept.push(stroke);
      } else {
        const cut = cutStrokeByEraserSegment(stroke, from, to, radius);
        if (cut.changed) erased = true; else kept.push(stroke);
        if (cut.changed) kept.push(...cut.fragments);
      }
    }
    if (erased) { strokes = kept; active.erased = true; }
    return erased;
  }

  // Промежуточные точки быстрого движения не теряются.
  function eventPoints(event) {
    try {
      if (typeof event?.getCoalescedEvents === "function") {
        const list = event.getCoalescedEvents();
        if (Array.isArray(list) && list.length > 0) return list;
      }
    } catch { /*берём само событие*/ }
    return [event];
  }

  function pinchDistance() {
    if (!pinch) return 0;
    const a = pinch.points.get(pinch.aId);
    const b = pinch.points.get(pinch.bId);
    return a && b ? Math.hypot(b.x - a.x, b.y - a.y) : 0;
  }

  function endPinch() {
    if (!pinch) return;
    const ids = [pinch.aId, pinch.bId];
    pinch = null;
    for (const id of ids) releasePointer(id);
  }

  // Второй палец: текущий жест отменяется, дальше только масштаб.
  function startPinch(event) {
    const firstId = active.pointerId;
    const first = {
      x: active.lastClientX ?? active.startClientX ?? 0,
      y: active.lastClientY ?? active.startClientY ?? 0,
    };
    discardActive();
    const points = new Map();
    points.set(firstId, first);
    points.set(event.pointerId, { x: finiteNumber(event.clientX) ?? 0, y: finiteNumber(event.clientY) ?? 0 });
    pinch = { aId: firstId, bId: event.pointerId, points, startDistance: 0, startZoom: zoom };
    pinch.startDistance = pinchDistance();
    capturePointer(firstId);
    capturePointer(event.pointerId);
  }

  function onPointerDown(event) {
    if (destroyed || !event) return;
    if (pinch) {
      if (event.pointerType === "pen" && event.isPrimary !== false) endPinch();
      else return;
    }
    if (event.isPrimary === false) {
      if (event.pointerType === "touch" && active?.pointerType === "touch" && active.mode !== "hand") startPinch(event);
      return;
    }
    if (active?.pointerType === "touch" && event.pointerType === "pen") discardActive();
    if (active) return;
    const mode = resolveMode(event);
    if (!pointerAllowed(event, mode)) return;
    const point = logicalPoint(event);
    const clientX = finiteNumber(event.clientX);
    const clientY = finiteNumber(event.clientY);
    if (mode !== "hand" && point === null) return;
    if (mode === "pen" && point && pointOutsideImage(point)) return;
    if (mode === "hand" && (clientX === null || clientY === null)) return;
    if (mode !== "hand") { try { event.preventDefault?.(); } catch { /*не критично*/ } }
    active = {
      pointerId: event.pointerId,
      pointerType: event.pointerType || "mouse",
      mode,
      points: [],
      baseline: null,
      erased: false,
      lastEraserPoint: null,
      color: currentColor,
      startClientX: clientX ?? 0,
      startClientY: clientY ?? 0,
      lastClientX: clientX ?? 0,
      lastClientY: clientY ?? 0,
      startScrollLeft: finiteNumber(scrollArea?.scrollLeft) ?? 0,
      startScrollTop: finiteNumber(scrollArea?.scrollTop) ?? 0,
    };
    if (mode === "pen" && point) {
      active.points.push({ x: point.x, y: point.y, w: widthForEvent(event) });
      capturePointer(event.pointerId);
    }
    if (isEraserMode(mode) && point) {
      active.baseline = strokes.slice();
      capturePointer(event.pointerId);
      active.lastEraserPoint = point;
      applyEraseSegment(point, point);
    }
    if (mode === "hand" && event.pointerType !== "touch") capturePointer(event.pointerId);
    render();
  }

  function onPointerMove(event) {
    if (destroyed || !event) return;
    if (pinch) {
      if (!pinch.points.has(event.pointerId)) return;
      const pinchX = finiteNumber(event.clientX);
      const pinchY = finiteNumber(event.clientY);
      if (pinchX === null || pinchY === null) return;
      pinch.points.set(event.pointerId, { x: pinchX, y: pinchY });
      const distance = pinchDistance();
      if (pinch.startDistance > 0 && distance > 0) setZoom(pinch.startZoom * distance / pinch.startDistance);
      return;
    }
    if (!matchesActive(event)) return;
    active.lastClientX = finiteNumber(event.clientX) ?? active.lastClientX;
    active.lastClientY = finiteNumber(event.clientY) ?? active.lastClientY;
    if (active.mode === "hand") {
      if (active.pointerType === "touch" || !scrollArea) return;
      const x = finiteNumber(event?.clientX);
      const y = finiteNumber(event?.clientY);
      if (x === null || y === null) return;
      try { event.preventDefault?.(); } catch { /*не критично*/ }
      try {
        scrollArea.scrollLeft = active.startScrollLeft - (x - active.startClientX);
        scrollArea.scrollTop = active.startScrollTop - (y - active.startClientY);
      } catch { /*область прокрутки не приняла запись*/ }
      return;
    }
    try { event.preventDefault?.(); } catch { /*не критично*/ }
    for (const item of eventPoints(event)) {
      const point = logicalPoint(item);
      if (!point) continue;
      if (active.mode === "pen") {
        if (pointOutsideImage(point)) continue;
        const last = active.points[active.points.length - 1];
        if (last && MIN_POINT_DISTANCE > Math.hypot(point.x - last.x, point.y - last.y)) continue;
        active.points.push({ x: point.x, y: point.y, w: widthForEvent(item) });
      } else if (isEraserMode(active.mode)) {
        const from = active.lastEraserPoint ?? point;
        applyEraseSegment(from, point);
        active.lastEraserPoint = point;
      }
    }
    render();
  }

  // Завершение жеста. Точку из pointerup не добавляем в штрих пера: давление
  // там нулевое, а лишняя точка на месте отпускания дала бы ложный кончик.
  // Для ластика точка отпускания завершает траекторию между редкими событиями.
  function onPointerUp(event) {
    if (destroyed || !event) return;
    if (pinch && pinch.points.has(event.pointerId)) { endPinch(); return; }
    if (!matchesActive(event)) return;
    if (isEraserMode(active.mode)) {
      const upPoint = logicalPoint(event);
      if (upPoint) {
        applyEraseSegment(active.lastEraserPoint ?? upPoint, upPoint);
        active.lastEraserPoint = upPoint;
      }
    }
    const finished = active;
    active = null;
    releasePointer(finished.pointerId);
    if (finished.mode === "pen" && finished.points.length > 0) {
      const baseline = strokes;
      const committed = { points: finished.points.map((point) => ({ x: point.x, y: point.y, w: point.w })) };
      if (finished.color && finished.color !== INK_COLOR) committed.color = finished.color;
      strokes = [...strokes, committed];
      pushHistory(baseline);
      ensureSheetCoversStrokes();
      render();
      notify();
      return;
    }
    if (isEraserMode(finished.mode) && finished.erased) {
      pushHistory(finished.baseline ?? []);
      ensureSheetCoversStrokes();
      render();
      notify();
      return;
    }
    render();
  }

  function onPointerCancel(event) {
    if (destroyed) return;
    if (pinch && pinch.points.has(event?.pointerId)) { endPinch(); return; }
    if (matchesActive(event)) discardActive();
  }

  function onLostPointerCapture(event) {
    if (destroyed) return;
    if (pinch && pinch.points.has(event?.pointerId)) { endPinch(); return; }
    if (matchesActive(event)) discardActive();
  }

  // Границы всех точек с половиной их ширины; активный штрих пера тоже
  // считается: на момент refresh он уже часть листа. null — лист пуст.
  // maxPointX/Y — те же максимумы по центрам без полуширины: ими проверяется
  // настоящий выход за картинку, чтобы линия впритык к краю лист не растягивала.
  function currentSheetBounds() {
    let minX = Infinity;
    let minY = Infinity;
    let maxX = -Infinity;
    let maxY = -Infinity;
    let maxPointX = -Infinity;
    let maxPointY = -Infinity;
    let found = false;
    const visit = (points) => {
      for (const point of points) {
        const half = point.w / 2;
        minX = Math.min(minX, point.x - half);
        minY = Math.min(minY, point.y - half);
        maxX = Math.max(maxX, point.x + half);
        maxY = Math.max(maxY, point.y + half);
        maxPointX = Math.max(maxPointX, point.x);
        maxPointY = Math.max(maxPointY, point.y);
        found = true;
      }
    };
    for (const stroke of strokes) visit(stroke.points);
    if (active?.mode === "pen") visit(active.points);
    return found ? { minX, minY, maxX, maxY, maxPointX, maxPointY } : null;
  }

  // Размер листа, при котором дальний край штрихов виден целиком и достижим
  // прокруткой: граница плюс запас, чтобы край не лип к границе вьюпорта.
  function sheetNeed(bounds) {
    return {
      width: Math.ceil(bounds.maxX + SHEET_EDGE_PADDING),
      height: Math.ceil(bounds.maxY + SHEET_EDGE_PADDING),
    };
  }

  // Снять только те inline-размеры, что движок сам выставил под штрихи.
  function clearAppliedSheetStyle() {
    const style = canvas.style;
    if (!style || typeof style !== "object") { appliedSheetWidth = false; appliedSheetHeight = false; return; }
    try {
      if (appliedSheetWidth) {
        if (typeof style.removeProperty === "function") style.removeProperty("width"); else delete style.width;
        appliedSheetWidth = false;
      }
      if (appliedSheetHeight) {
        if (typeof style.removeProperty === "function") style.removeProperty("height"); else delete style.height;
        appliedSheetHeight = false;
      }
    } catch { /*лист без inline-размера просто берёт CSS-размер*/ }
  }

  // Поставить inline-размер только по тем осям, где отображаемый лист
  // (bounds или зум) шире естественного CSS-размера.
  function applySheetStyle(naturalWidth, naturalHeight) {
    const style = canvas.style;
    if (!style || typeof style !== "object") return;
    try {
      if (logicalWidth > naturalWidth) { style.width = Math.ceil(logicalWidth) + "px"; appliedSheetWidth = true; }
      if (logicalHeight > naturalHeight) { style.height = Math.ceil(logicalHeight) + "px"; appliedSheetHeight = true; }
    } catch { /*лист без inline-размера просто берёт CSS-размер*/ }
  }

  // После смены содержимого (загрузка, undo/redo, завершённый жест, отмена
  // ластика) убедиться, что лист покрывает штрихи; пустой лист при этом
  // возвращается к естественному размеру. Нужен только при выходе за
  // текущий логический размер — обычный случай ничего не трогает.
  function ensureSheetCoversStrokes() {
    if (destroyed) return;
    const bounds = currentSheetBounds();
    if (!bounds) {
      if (appliedSheetWidth || appliedSheetHeight) refresh();
      return;
    }
    if (background) {
      if (bounds.maxPointX > background.width || bounds.maxPointY > background.height) {
        const transform = strokeTransform();
        const needWidth = transform.offsetX + bounds.maxX * transform.scaleX + SHEET_EDGE_PADDING;
        const needHeight = transform.offsetY + bounds.maxY * transform.scaleY + SHEET_EDGE_PADDING;
        if (needWidth > logicalWidth + 0.5 || needHeight > logicalHeight + 0.5) refresh();
      }
      return;
    }
    const need = sheetNeed(bounds);
    if (need.width > baseWidth + 0.5 || need.height > baseHeight + 0.5) refresh();
  }

  // Перемерить холст и перерисовать те же сохранённые координаты. Сначала
  // снимаем собственные inline-размеры и читаем естественный размер режима,
  // затем логический размер — максимум из естественного и нужного штрихам:
  // так лист не «замерзает» в маленьком режиме при входе в fullscreen и не
  // сжимается под дальние штрихи при выходе из него. Повторный вызов при
  // том же содержимом ставит тот же финальный размер, поэтому ResizeObserver
  // не получает нового размера на каждый свой же вызов.
  function refresh() {
    if (destroyed) return;
    clearAppliedSheetStyle();
    const rect = readRect();
    const naturalWidth = rect.width > 0 ? rect.width : baseWidth || 300;
    const naturalHeight = rect.height > 0 ? rect.height : baseHeight || 150;
    const bounds = currentSheetBounds();
    baseWidth = naturalWidth;
    baseHeight = naturalHeight;
    if (background) {
      // Лист остаётся естественным размером вьюпорта, а картинка вписывается
      // целиком; расширяемся только ради штрихов вне самой картинки.
      if (bounds) {
        const naturalTransform = strokeTransform(naturalWidth, naturalHeight);
        if (bounds.maxPointX > background.width) {
          baseWidth = Math.max(baseWidth, naturalTransform.offsetX + bounds.maxX * naturalTransform.scaleX + SHEET_EDGE_PADDING);
        }
        if (bounds.maxPointY > background.height) {
          baseHeight = Math.max(baseHeight, naturalTransform.offsetY + bounds.maxY * naturalTransform.scaleY + SHEET_EDGE_PADDING);
        }
      }
    } else if (bounds) {
      const need = sheetNeed(bounds);
      baseWidth = Math.max(baseWidth, need.width);
      baseHeight = Math.max(baseHeight, need.height);
    }
    logicalWidth = baseWidth * zoom;
    logicalHeight = baseHeight * zoom;
    applySheetStyle(naturalWidth, naturalHeight);
    const rawDpr = finiteNumber(view?.devicePixelRatio) ?? finiteNumber(globalThis.devicePixelRatio);
    const dpr = rawDpr !== null && rawDpr > 0 ? Math.min(3, Math.max(0.5, rawDpr)) : 1;
    backingWidth = Math.max(1, Math.min(MAX_BACKING_SIZE, Math.round(logicalWidth * dpr)));
    backingHeight = Math.max(1, Math.min(MAX_BACKING_SIZE, Math.round(logicalHeight * dpr)));
    try {
      if (canvas.width !== backingWidth) canvas.width = backingWidth;
      if (canvas.height !== backingHeight) canvas.height = backingHeight;
    } catch { /*холст не принял backing store*/ }
    render();
  }

  // Экспорт заданных штрихов: с фоном — полный кадр картинки с пометками,
  // без фона — прежняя обрезка по штрихам и белым фоном. Ничего не меняет
  // в состоянии блокнота, поэтому годится и для неактивных листов.
  function exportStrokesToImage(exportStrokes, options = {}) {
    const opts = typeof options === "number" ? { maxSide: options } : options && typeof options === "object" ? options : {};
    let requested = finiteNumber(opts.maxSide ?? opts.maxDimension ?? opts.maxSize);
    if (requested === null || !(requested > 0)) requested = INK_EXPORT_MAX_SIDE;
    const maxSide = Math.max(1, Math.min(INK_EXPORT_MAX_SIDE, Math.floor(requested)));
    const rawQuality = finiteNumber(opts.quality);
    const quality = rawQuality === null ? DEFAULT_EXPORT_QUALITY : Math.min(1, Math.max(0.05, rawQuality));
    // Фон этого экспорта: по умолчанию текущий холста, options.background
    // переопределяет его только здесь (null — экспорт вообще без фона).
    let exportBackground = background;
    if (Object.prototype.hasOwnProperty.call(opts, "background")) {
      if (!opts.background) exportBackground = null;
      else {
        const size = imageSizeOf(opts.background);
        if (size) exportBackground = { source: opts.background, width: size.width, height: size.height };
      }
    }
    if (exportBackground) {
      if (!exportStrokes.length) return null;
      const hasPoints = exportStrokes.some((stroke) => stroke.points && stroke.points.length > 0);
      if (!hasPoints) return null;
      const scale = Math.min(maxSide / exportBackground.width, maxSide / exportBackground.height, EXPORT_MAX_UPSCALE);
      if (!(scale > 0) || !Number.isFinite(scale)) return null;
      const outWidth = Math.max(1, Math.min(maxSide, Math.round(exportBackground.width * scale)));
      const outHeight = Math.max(1, Math.min(maxSide, Math.round(exportBackground.height * scale)));
      const scaleX = outWidth / exportBackground.width;
      const scaleY = outHeight / exportBackground.height;
      const minScale = Math.min(scaleX, scaleY);
      const minUserWidth = minScale > 0 && 1 > minScale ? 1 / minScale : 0;
      let doc = null;
      try { doc = canvas.ownerDocument || globalThis.document || null; } catch { doc = null; }
      if (!doc || typeof doc.createElement !== "function") return null;
      let exportCanvas = null;
      let exportContext = null;
      try {
        exportCanvas = doc.createElement("canvas");
        exportCanvas.width = outWidth;
        exportCanvas.height = outHeight;
        exportContext = exportCanvas.getContext ? exportCanvas.getContext("2d") : null;
      } catch { return null; }
      if (!exportCanvas || !exportContext) return null;
      try {
        if (typeof exportContext.setTransform === "function") exportContext.setTransform(1, 0, 0, 1, 0, 0);
        exportContext.fillStyle = EXPORT_BACKGROUND;
        exportContext.fillRect(0, 0, outWidth, outHeight);
        if (typeof exportContext.drawImage === "function") {
          exportContext.drawImage(exportBackground.source, 0, 0, outWidth, outHeight);
        }
        if (typeof exportContext.setTransform === "function") exportContext.setTransform(scaleX, 0, 0, scaleY, 0, 0);
        for (const stroke of exportStrokes) drawStroke(exportContext, stroke.points, minUserWidth, stroke.color);
        return exportCanvas.toDataURL("image/jpeg", quality);
      } catch { return null; }
    }
    if (!exportStrokes.length) return null;
    let minX = Infinity;
    let minY = Infinity;
    let maxX = -Infinity;
    let maxY = -Infinity;
    for (const stroke of exportStrokes) {
      for (const point of stroke.points) {
        minX = Math.min(minX, point.x);
        minY = Math.min(minY, point.y);
        maxX = Math.max(maxX, point.x);
        maxY = Math.max(maxY, point.y);
      }
    }
    if (!Number.isFinite(minX) || !Number.isFinite(maxX)) return null;
    const x0 = minX - EXPORT_PADDING;
    const y0 = minY - EXPORT_PADDING;
    const boundWidth = Math.max(1, maxX + EXPORT_PADDING - x0);
    const boundHeight = Math.max(1, maxY + EXPORT_PADDING - y0);
    const scale = Math.min(maxSide / Math.max(boundWidth, boundHeight), EXPORT_MAX_UPSCALE);
    if (!(scale > 0) || !Number.isFinite(scale)) return null;
    const outWidth = Math.max(1, Math.min(maxSide, Math.round(boundWidth * scale)));
    const outHeight = Math.max(1, Math.min(maxSide, Math.round(boundHeight * scale)));
    const scaleX = outWidth / boundWidth;
    const scaleY = outHeight / boundHeight;
    const minScale = Math.min(scaleX, scaleY);
    const minUserWidth = minScale > 0 && 1 > minScale ? 1 / minScale : 0;
    let doc = null;
    try { doc = canvas.ownerDocument || globalThis.document || null; } catch { doc = null; }
    if (!doc || typeof doc.createElement !== "function") return null;
    let exportCanvas = null;
    let exportContext = null;
    try {
      exportCanvas = doc.createElement("canvas");
      exportCanvas.width = outWidth;
      exportCanvas.height = outHeight;
      exportContext = exportCanvas.getContext ? exportCanvas.getContext("2d") : null;
    } catch { return null; }
    if (!exportCanvas || !exportContext) return null;
    try {
      if (typeof exportContext.setTransform === "function") exportContext.setTransform(1, 0, 0, 1, 0, 0);
      exportContext.fillStyle = EXPORT_BACKGROUND;
      exportContext.fillRect(0, 0, outWidth, outHeight);
      if (typeof exportContext.setTransform === "function") exportContext.setTransform(scaleX, 0, 0, scaleY, -x0 * scaleX, -y0 * scaleY);
      for (const stroke of exportStrokes) drawStroke(exportContext, stroke.points, minUserWidth, stroke.color);
      return exportCanvas.toDataURL("image/jpeg", quality);
    } catch { return null; }
  }

  // Активный лист: сохранённые штрихи плюс текущий черновик пера.
  function toImage(options = {}) {
    const exportStrokes = active?.mode === "pen"
      ? [...strokes, { points: active.points, color: active.color }]
      : strokes;
    return exportStrokesToImage(exportStrokes, options);
  }

  // Произвольный лист без переключения активного: вход нормализуется в копию,
  // активные штрихи, undo/redo и текущий жест не трогаются.
  function toImageForStrokes(input, options = {}) {
    return exportStrokesToImage(normalizeStrokes(input), options);
  }

  function setStrokes(input) {
    discardActive();
    strokes = normalizeStrokes(input);
    undoStack = [];
    redoStack = [];
    // Загруженные дальние штрихи должны сразу помещаться на листе.
    ensureSheetCoversStrokes();
    render();
  }

  function getStrokes() {
    return cloneStrokes(strokes);
  }

  // Смена инструмента во время жеста отменяет жест (см. discardActive).
  function setTool(nextTool) {
    if (!TOOLS.has(nextTool)) return;
    if (nextTool !== tool) discardActive();
    tool = nextTool;
    syncCanvasStyle();
  }

  function getTool() {
    return tool;
  }

  // Ширина указателей без нажимной вариации; нажимная кривая пера и уже
  // сохранённые ширины штрихов от настройки не зависят. Мусор игнорируем.
  function setPenWidth(value) {
    const next = finiteNumber(value);
    if (next === null) return penWidth;
    penWidth = round2(Math.min(PEN_WIDTH_MAX, Math.max(PEN_WIDTH_MIN, next)));
    return penWidth;
  }

  function getPenWidth() {
    return penWidth;
  }

  // Диаметр (не радиус) обоих ластиков; второй ластик делит ту же настройку.
  function setEraserWidth(value) {
    const next = finiteNumber(value);
    if (next === null) return eraserWidth;
    eraserWidth = round2(Math.min(ERASER_WIDTH_MAX, Math.max(ERASER_WIDTH_MIN, next)));
    return eraserWidth;
  }

  function getEraserWidth() {
    return eraserWidth;
  }

  // Декодированная картинка (Image/ImageBitmap/canvas по naturalWidth/width):
  // null снимает фон. Негодный источник игнорируем, прежний фон остаётся.
  // Смена фона отменяет текущий жест, чтобы точки не смешали две системы.
  function setBackground(source) {
    if (!source) {
      if (!background) return null;
      discardActive();
      background = null;
      refresh();
      return null;
    }
    const size = imageSizeOf(source);
    if (!size) return background ? background.source : null;
    // Годный фон прибыл — ожидание декода окончено в обеих ветках ниже.
    backgroundPending = false;
    if (background && background.source === source) {
      // Тот же источник повторно (например, переоткрытие редактора): холст
      // мог быть сброшен скрытой панелью или resize, поэтому перемеряем и
      // перерисовываем фон сразу, а не молча выходим — иначе drawImage
      // повторится только со следующим штрихом.
      background.width = size.width;
      background.height = size.height;
      refresh();
      return source;
    }
    discardActive();
    background = { source, width: size.width, height: size.height };
    refresh();
    return source;
  }

  // Цвет новых штрихов из css-hex; негодное значение игнорируем.
  function setColor(value) {
    const color = validInkColor(value);
    if (color) currentColor = color;
    return currentColor;
  }

  function getColor() {
    return currentColor;
  }

  // Только просмотр: экспорт с фоном всегда идёт с оригиналом и пометками.
  function setShowOriginal(value) {
    showOriginal = Boolean(value);
    render();
    return showOriginal;
  }

  // Фон ещё декодируется (панель честно знает это до setBackground): до его
  // прихода перо и ластики не начинают жест, Рука прокручивает как обычно.
  function setBackgroundPending(value) {
    backgroundPending = Boolean(value);
    return backgroundPending;
  }

  function getBackgroundPending() {
    return backgroundPending;
  }

  function getShowOriginal() {
    return showOriginal;
  }

  // Масштаб листа клампится в 1..5; координаты штрихов не меняются.
  function setZoom(value) {
    const next = finiteNumber(value);
    if (next === null) return zoom;
    zoom = round2(Math.min(ZOOM_MAX, Math.max(ZOOM_MIN, next)));
    refresh();
    return zoom;
  }

  function getZoom() {
    return zoom;
  }

  // Совместимость со старой панелью: касание включено по умолчанию,
  // явное отключение по-прежнему отменяет активный касательный жест.
  function setDrawWithTouch(value) {
    const next = Boolean(value);
    if (!next && active?.pointerType === "touch" && active.mode !== "hand") discardActive();
    drawWithTouch = next;
    syncCanvasStyle();
  }

  function undo() {
    if (!undoStack.length) return false;
    discardActive();
    redoStack.push(strokes.slice());
    if (redoStack.length > MAX_HISTORY) redoStack.shift();
    strokes = undoStack.pop();
    ensureSheetCoversStrokes();
    render();
    notify();
    return true;
  }

  function redo() {
    if (!redoStack.length) return false;
    discardActive();
    undoStack.push(strokes.slice());
    if (undoStack.length > MAX_HISTORY) undoStack.shift();
    strokes = redoStack.pop();
    ensureSheetCoversStrokes();
    render();
    notify();
    return true;
  }

  function cancelStroke() {
    discardActive();
  }

  function onWindowResize() {
    refresh();
  }

  canvas.addEventListener("pointerdown", onPointerDown);
  canvas.addEventListener("pointermove", onPointerMove);
  canvas.addEventListener("pointerup", onPointerUp);
  canvas.addEventListener("pointercancel", onPointerCancel);
  canvas.addEventListener("lostpointercapture", onLostPointerCapture);
  if (view && typeof view.addEventListener === "function") {
    try { view.addEventListener("resize", onWindowResize); } catch { /*resize окна недоступен*/ }
  }
  try {
    const Observer = view?.ResizeObserver || globalThis.ResizeObserver;
    if (typeof Observer === "function") {
      resizeObserver = new Observer(() => { if (!destroyed) refresh(); });
      if (resizeObserver && typeof resizeObserver.observe === "function") {
        resizeObserver.observe(canvas);
        if (scrollArea && scrollArea !== canvas) resizeObserver.observe(scrollArea);
      }
    }
  } catch { resizeObserver = null; }
  syncCanvasStyle();
  refresh();
  // Снять слушатели и наблюдателя; повторный вызов безопасен.
  function destroy() {
    if (destroyed) return;
    destroyed = true;
    endPinch();
    discardActive();
    try { canvas.removeEventListener?.("pointerdown", onPointerDown); } catch { /*список слушателей недоступен*/ }
    try { canvas.removeEventListener?.("pointermove", onPointerMove); } catch { /*список слушателей недоступен*/ }
    try { canvas.removeEventListener?.("pointerup", onPointerUp); } catch { /*список слушателей недоступен*/ }
    try { canvas.removeEventListener?.("pointercancel", onPointerCancel); } catch { /*список слушателей недоступен*/ }
    try { canvas.removeEventListener?.("lostpointercapture", onLostPointerCapture); } catch { /*список слушателей недоступен*/ }
    try { view?.removeEventListener?.("resize", onWindowResize); } catch { /*resize окна недоступен*/ }
    try { resizeObserver?.disconnect?.(); } catch { /*наблюдатель уже отключён*/ }
    resizeObserver = null;
  }

  return {
    setStrokes,
    getStrokes,
    setTool,
    getTool,
    setPenWidth,
    getPenWidth,
    setEraserWidth,
    getEraserWidth,
    setBackground,
    setColor,
    getColor,
    setShowOriginal,
    getShowOriginal,
    setBackgroundPending,
    getBackgroundPending,
    setZoom,
    getZoom,
    setDrawWithTouch,
    undo,
    redo,
    refresh,
    toImage,
    toImageForStrokes,
    cancelStroke,
    destroy,
  };
}