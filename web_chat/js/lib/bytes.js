/**
 * Byte counts as a person reads them: a media file, a large upload,
 * the speed a connection manages.
 *
 * Everything here is 1024-based (a kilobyte is 1024 bytes, as an operating
 * system's file manager counts them) and rounds to the unit a reader thinks in
 * - no "0.0 GB" for a file that is still a few megabytes.
 */

const UNITS = ["B", "KB", "MB", "GB", "TB", "PB"];

/**
 * `1536` -> `"1.5 KB"`, `5368709120` -> `"5.0 GB"`.
 *
 * A value below one unit keeps a decimal until it is large enough to drop it:
 * `1.02 MB` stays readable, `820 MB` does not pretend to a precision the
 * counter has not got.
 */
export function formatBytes(bytes) {
  const value = Number(bytes);
  if (!Number.isFinite(value) || value < 0) return "";
  if (value < 1024) return `${Math.round(value)} B`;
  let size = value;
  let unit = 0;
  while (size >= 1024 && unit < UNITS.length - 1) {
    size /= 1024;
    unit += 1;
  }
  return `${size.toFixed(size < 10 ? 1 : size < 100 ? 1 : 0)} ${UNITS[unit]}`;
}

/**
 * A transfer's speed in megabytes per second: `"12.3 MB/s"`, or `"0 KB/s"`
 * before the first byte has moved.
 */
export function formatRate(bytesPerSecond) {
  const value = Number(bytesPerSecond);
  if (!Number.isFinite(value) || value <= 0) return "0 KB/s";
  if (value < 1024) return `${Math.round(value)} B/s`;
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB/s`;
  return `${(value / (1024 * 1024)).toFixed(1)} MB/s`;
}

/**
 * How much longer a transfer needs: `"1m 20s"`, `"—"` when it cannot be told
 * yet (no bytes have moved, so any estimate would be a guess).
 */
export function formatEta(seconds) {
  const value = Number(seconds);
  if (!Number.isFinite(value) || value < 0) return "—";
  if (value < 1) return "a second";
  if (value < 60) return `${Math.round(value)}s`;
  const minutes = Math.floor(value / 60);
  const rest = Math.round(value % 60);
  if (minutes < 60) return rest ? `${minutes}m ${rest}s` : `${minutes}m`;
  const hours = Math.floor(minutes / 60);
  return `${hours}h ${minutes % 60}m`;
}
