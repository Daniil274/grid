/**
 * Images a user attaches to a message.
 *
 * The browser only shrinks what it sends: a picture is scaled down to
 * MAX_SIDE and re-encoded as JPEG, so a phone photo does not travel as a
 * 12 MB frame over the socket. The server checks and re-encodes every image
 * again (`web_chat/attachments.py`); nothing here is trusted.
 */

export const MAX_IMAGES = 8;
export const ACCEPTED_TYPES = ["image/png", "image/jpeg", "image/webp", "image/gif"];
const MAX_SIDE = 2048;
const QUALITY = 0.9;
const MAX_FILE_BYTES = 15 * 1024 * 1024;

/**
 * The image type read from the file's first bytes, or null when unknown.
 * Mobile pickers sometimes hand over a real image with an empty or wrong
 * file.type label; the bytes do not lie.
 * @param {File} file
 * @returns {Promise<string|null>}
 */
export async function sniffImageType(file) {
  try {
    const head = new Uint8Array(await file.slice(0, 16).arrayBuffer());
    const ascii = String.fromCharCode(...head);
    if (head[0] === 0xff && head[1] === 0xd8 && head[2] === 0xff) return "image/jpeg";
    if (head[0] === 0x89 && ascii.startsWith("PNG", 1)) return "image/png";
    if (ascii.startsWith("GIF8")) return "image/gif";
    if (ascii.startsWith("RIFF") && ascii.startsWith("WEBP", 8)) return "image/webp";
  } catch {
    // An unreadable head falls back to the file.type label below.
  }
  return null;
}

/** The largest size within MAX_SIDE that keeps the aspect ratio. */
export function fitWithin(width, height, maxSide = MAX_SIDE) {
  const scale = Math.min(1, maxSide / Math.max(width, height));
  return { width: Math.max(1, Math.round(width * scale)), height: Math.max(1, Math.round(height * scale)) };
}

/** A user-facing reason the file cannot be attached, or null. */
export function rejectReason(file, sniffed = null) {
  const type = sniffed ?? file.type;
  if (!ACCEPTED_TYPES.includes(type)) return `${file.name || "This file"} is not a PNG, JPEG, WebP or GIF image.`;
  if (file.size > MAX_FILE_BYTES) return `${file.name || "This image"} is larger than 15 MB.`;
  return null;
}

/**
 * The file as a JPEG data URL no larger than MAX_SIDE on its longer side.
 * @param {File} file an accepted image (see rejectReason)
 * @returns {Promise<string>}
 */
export async function imageToDataUrl(file) {
  let bitmap = null;
  let image = null;
  try {
    bitmap = await createImageBitmap(file);
  } catch {
    // Some mobile builds cannot decode a File straight through
    // createImageBitmap; an <img> over an object URL goes through the
    // browser's own picture decoder instead.
    image = new Image();
    image.src = URL.createObjectURL(file);
    await image.decode();
  }
  try {
    const source = bitmap ?? image;
    const { width, height } = fitWithin(source.width ?? source.naturalWidth, source.height ?? source.naturalHeight);
    const canvas = document.createElement("canvas");
    canvas.width = width;
    canvas.height = height;
    const context = canvas.getContext("2d");
    // JPEG has no transparency: paint it on white rather than black.
    context.fillStyle = "#ffffff";
    context.fillRect(0, 0, width, height);
    context.drawImage(source, 0, 0, width, height);
    return canvas.toDataURL("image/jpeg", QUALITY);
  } finally {
    bitmap?.close();
    if (image) URL.revokeObjectURL(image.src);
  }
}
