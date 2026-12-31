/** 24x24 stroke icon paths, drawn by `icon()` in lib/dom.js. */

// The theme button wears a different face for each of its three choices:
// a sun cut in half between rays (system), a full sun (light) and a crescent
// (dark). `theme` is the name the markup and the older callers use.
const THEME_SYSTEM = "M12 5.8a6.2 6.2 0 1 0 0 12.4 6.2 6.2 0 0 0 0-12.4zM12 5.8v12.4M12 3.2V1.6M12 22.4v-1.6M5.8 12H3.2M20.8 12h-2.6M7.6 7.6L6.5 6.5M16.4 16.4l1.1 1.1M16.4 7.6l1.1-1.1M7.6 16.4l-1.1 1.1";

export const ICONS = {
  chevron: "M9 6l6 6-6 6",
  // The same chevron, drawn down: a chip that opens a panel says "there is
  // more underneath" without a rotation that leaves the glyph off-centre.
  chevronDown: "M6 9l6 6 6-6",
  plus: "M12 5v14M5 12h14",
  menu: "M4 7h16M4 12h16M4 17h16",
  close: "M6 6l12 12M18 6L6 18",
  logout: "M14 4h5v16h-5M10 8l-4 4 4 4M6 12h11",
  users: "M9 4a3.5 3.5 0 1 0 0 7 3.5 3.5 0 0 0 0-7zM2.5 20a6.5 6.5 0 0 1 13 0M16 4.5a3.5 3.5 0 0 1 0 6.5M18.5 20a6.5 6.5 0 0 0-3-5.5",
  key: "M8 11a4 4 0 1 0 0 8 4 4 0 0 0 0-8zM11 13.5L20 5M16.5 8.5l2.5 2.5M14 11l2 2",
  send: "M4 12l16-8-6 8 6 8z",
  mic: "M9 6a3 3 0 0 1 6 0v6a3 3 0 0 1-6 0V6zM5 11v1a7 7 0 0 0 14 0v-1M12 19v3M8 22h8",
  stop: "M7 7h10v10H7z",
  resume: "M8 5v14l11-7z",
  compact: "M4 3v4h16V3M4 21v-4h16v4M8 10l4 3 4-3M8 14l4-3 4 3",
  attach: "M20 11.5l-8.2 8.2a5 5 0 0 1-7.1-7.1l8.5-8.5a3.3 3.3 0 0 1 4.7 4.7l-8.5 8.5a1.7 1.7 0 0 1-2.4-2.4l7.8-7.8",
  copy: "M9 9h10v11H9zM5 15V4h10",
  download: "M12 4v11M7 10l5 5 5-5M5 20h14",
  share: "M12 4v10M8 8l4-4 4 4M5 14v5a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-5",
  check: "M5 13l4 4L19 7",
  edit: "M4 20h4L20 8l-4-4L4 16z",
  // A folder drawn on whole units, symmetric about y=12 (5..19) so it sits
  // level with the chevron beside it: a tab of its own height, then the body.
  folder: "M3 7a2 2 0 0 1 2-2h4.2l2 2.6H19a2 2 0 0 1 2 2V17a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z",
  monitor: "M3 5h18v11H3zM8 20h8M12 16v4",
  // The server's own mark (`Cloud` in ui/target-picker.js): work that stays
  // here, on no computer of the user's.
  cloud: "M17.5 19H9a7 7 0 1 1 6.7-9h1.8a4.5 4.5 0 1 1 0 9z",
  trash: "M4 7h16M10 11v6M14 11v6M6 7l1 13h10l1-13M9 7V4h6v3",
  undo: "M9 14L4 9l5-5M4 9h10a6 6 0 0 1 0 12h-3",
  redo: "M15 14l5-5-5-5M20 9H10a6 6 0 0 0 0 12h3",
  // A circular arrow: the same request, sent again.
  repeat: "M19.5 12a7.5 7.5 0 1 1-2.2-5.3M17.3 6.7V2.9M17.3 6.7h-3.8",
  fork: "M6 3a2 2 0 1 0 0 4 2 2 0 0 0 0-4zM18 3a2 2 0 1 0 0 4 2 2 0 0 0 0-4zM12 17a2 2 0 1 0 0 4 2 2 0 0 0 0-4zM6 7v2a3 3 0 0 0 3 3h6a3 3 0 0 0 3-3V7M12 12v5",
  sliders: "M4 7h10M18 7h2M4 17h4M12 17h8M15 4v6M8 14v6",
  // Шестерёнка: постоянная цепочка модели агента (кнопка у поля модели).
  gear: "M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1 0 2.83 2 2 0 0 1-2.83 0l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-2 2 2 2 0 0 1-2-2v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83 0 2 2 0 0 1 0-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1-2-2 2 2 0 0 1 2-2h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 2.83 0l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 2-2 2 2 0 0 1 2 2v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 0 2 2 0 0 1 0 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 2 2 2 2 0 0 1-2 2h-.09a1.65 1.65 0 0 0-1.51 1z",
  clock: "M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18zM12 7v5l3 2",
  search: "M11 4a7 7 0 1 0 0 14 7 7 0 0 0 0-14zM20 20l-4-4",
  // A magnifier over a bug: report a problem with an answer for review.
  inspect: "M10.5 3a7.5 7.5 0 1 0 0 15 7.5 7.5 0 0 0 0-15zM21 21l-5.2-5.2M10.5 7.5a2 2.6 0 1 0 0 5.2 2 2.6 0 0 0 0-5.2zM7.2 9.2h1.3M12.5 9.2h1.3M7.2 11.8h1.3M12.5 11.8h1.3M9.6 6.6l-.6-.9M11.4 6.6l.6-.9",
  // A classic bug: head with antennae, wings split down the middle, three legs
  // a side. The one glyph for "report a bug or an idea" anywhere on the site.
  bug: "M12 4a1.6 1.6 0 1 0 0 3.2A1.6 1.6 0 0 0 12 4zM10.6 4.9L9.3 3.1M13.4 4.9l1.3-1.8M12 8c2.2 0 3.6 2 3.6 4.7S14.2 17.4 12 17.4s-3.6-2.3-3.6-4.7S9.8 8 12 8zM12 8.4v9M8.4 10.6H5.3M8.4 12.9H4.6M8.8 15.4l-2.6 2.5M15.6 10.6h3.1M15.6 12.9h3.8M15.2 15.4l2.6 2.5",
  arrowDown: "M12 5v14M6 13l6 6 6-6",
  theme: THEME_SYSTEM,
  themeSystem: THEME_SYSTEM,
  themeLight: "M12 7.6a4.4 4.4 0 1 0 0 8.8 4.4 4.4 0 0 0 0-8.8zM12 2.6v2.2M12 19.2v2.2M4.4 12H2.2M21.8 12h-2.2M6.6 6.6L5.1 5.1M18.9 18.9l-1.5-1.5M17.4 6.6l1.5-1.5M5.1 18.9l1.5-1.5",
  themeDark: "M20.4 15.4A8.6 8.6 0 1 1 12.9 3.1a7 7 0 0 0 7.5 12.3z",
  timeline: "M6 4v16M6 8h12M6 16h8",
  volume: "M11 5L6 9H3v6h3l5 4zM15.5 8.5a5 5 0 0 1 0 7M18.5 5.5a9 9 0 0 1 0 13",
  volumeOff: "M11 5L6 9H3v6h3l5 4zM16 9l5 6M21 9l-5 6",

  // Step kinds
  prepare: "M12 3v3m0 12v3M3 12h3m12 0h3M5.6 5.6l2.1 2.1m8.6 8.6l2.1 2.1M18.4 5.6l-2.1 2.1M7.7 16.3l-2.1 2.1",
  reasoning: "M12 3l1.8 4.7L18.5 9.5l-4.7 1.8L12 16l-1.8-4.7L5.5 9.5l4.7-1.8zM18 16l.9 2.1 2.1.9-2.1.9-.9 2.1-.9-2.1-2.1-.9 2.1-.9z",
  tool: "M4 17l6-5-6-5M12 19h8",
  handoff: "M6 3v12a3 3 0 0 0 3 3h6M15 15l3 3-3 3",
  mcp: "M9 3v5M15 3v5M6 8h12v3a6 6 0 0 1-12 0zM12 17v4",
  error: "M12 8v5M12 16.4v.6M10.3 3.9L2.6 17.2A1.8 1.8 0 0 0 4.2 20h15.6a1.8 1.8 0 0 0 1.6-2.8L13.7 3.9a1.8 1.8 0 0 0-3.4 0z",

  // Context reference kinds
  file: "M14 3v5h5M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z",
  url: "M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18zM3 12h18M12 3c2.6 2.8 2.6 15.2 0 18M12 3c-2.6 2.8-2.6 15.2 0 18",
  query: "M11 4a7 7 0 1 0 0 14 7 7 0 0 0 0-14zM20 20l-4-4",
  message: "M4 5h16v11H9l-5 4z",
  memory: "M12 3C7.6 3 4 4.6 4 6.6v10.8C4 19.4 7.6 21 12 21s8-1.6 8-3.6V6.6C20 4.6 16.4 3 12 3zM4 6.6C4 8.6 7.6 10.2 12 10.2s8-1.6 8-3.6M4 12c0 2 3.6 3.6 8 3.6s8-1.6 8-3.6",
  agent: "M12 3a4 4 0 1 0 0 8 4 4 0 0 0 0-8zM4 21a8 8 0 0 1 16 0",
  panel: "M4 5h16v14H4zM9 5v14",
  more: "M5 12h.01M12 12h.01M19 12h.01",
  compose: "M12 20h8M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4z",
  // Блокнот: лист с полем слева и строчками (меню «+» и миниатюра листа).
  notebook: "M6 3h13a1 1 0 0 1 1 1v16a1 1 0 0 1-1 1H6zM6 3v18M10 8h6M10 12h6M10 16h4",
  pen: "M4 20l1.5-4.5L16 5a2.12 2.12 0 0 1 3 3L8.5 18.5 4 20zM14.5 6.5l3 3",
  // Частичный ластик: наклонный брусок над прямой линией-базой, стирает кусок штриха.
  eraser: "M5.5 15.5L14 5a1.8 1.8 0 0 1 2.5 0l3 3a1.8 1.8 0 0 1 0 2.5L14 16H8.5l-3 1.5a1.8 1.8 0 0 1-2.5-.5zM3 21h18",
  // Штриховой ластик: тот же брусок, но под ним целая волнистая линия-штрих — целиком, а не по кусочку.
  strokeEraser: "M5.5 13L14 2.5a1.8 1.8 0 0 1 2.5 0l3 3a1.8 1.8 0 0 1 0 2.5L14 13.5H8.5l-3 1.5a1.8 1.8 0 0 1-2.5-.5zM2.5 19.5c2.5-3.5 5-3.5 7.5 0s5 3.5 7.5 0 3-2 4-1.5",
  hand: "M8 11.5V5a1.5 1.5 0 0 1 3 0v5V4a1.5 1.5 0 0 1 3 0v6V5a1.5 1.5 0 0 1 3 0v6.5a1.5 1.5 0 0 1 3 0V15c0 4-2.5 7-6.5 7S7 19.5 5.6 16L4 12.5c-.4-1 .8-2 1.7-1.4L8 12.8z",
  // Полноэкранный блокнот: уголки наружу — войти, уголки внутрь — выйти.
  fullscreen: "M8 3H5a2 2 0 0 0-2 2v3m18 0V5a2 2 0 0 0-2-2h-3m0 18h3a2 2 0 0 0 2-2v-3M3 16v3a2 2 0 0 0 2 2h3",
  fullscreenExit: "M8 3v3a2 2 0 0 1-2 2H3m18 0h-3a2 2 0 0 1-2-2V3m0 18v-3a2 2 0 0 1 2-2h3M3 16h3a2 2 0 0 1 2 2v3",
  // Глаз блокнота: удерживается, чтобы на время увидеть исходную картинку
  // под разметкой (ui/notebook.js, setShowOriginal движка).
  eye: "M2 12s3.5-6.5 10-6.5S22 12 22 12s-3.5 6.5-10 6.5S2 12 2 12Zm10 3a3 3 0 1 0 0-6 3 3 0 0 0 0 6Z",
  minus: "M5 12h14",
  thumbUp: "M7 11v9H4a1 1 0 0 1-1-1v-7a1 1 0 0 1 1-1h3zm0 0l4-7a2 2 0 0 1 3.4 2L13 10h5.5a2 2 0 0 1 2 2.4l-1.4 6A2 2 0 0 1 17.1 20H7",
  thumbDown: "M7 13V4H4a1 1 0 0 0-1 1v7a1 1 0 0 0 1 1h3zm0 0l4 7a2 2 0 0 0 3.4-2L13 14h5.5a2 2 0 0 0 2-2.4l-1.4-6A2 2 0 0 0 17.1 4H7",
};
