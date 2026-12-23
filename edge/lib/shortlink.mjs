/**
 * Shortlink code rules shared by the Worker and the Node test suite.
 * Codes are opaque, case-sensitive, and restricted to URL-safe characters.
 */

export const SHORTLINK_CODE_MIN = 4;
export const SHORTLINK_CODE_MAX = 32;

const CODE_RE = /^[A-Za-z0-9_-]+$/;

/**
 * @param {unknown} code
 * @returns {{ ok: true, code: string } | { ok: false, reason: string }}
 */
export function validateShortCode(code) {
  if (typeof code !== "string") return { ok: false, reason: "code_must_be_string" };
  if (code.length < SHORTLINK_CODE_MIN || code.length > SHORTLINK_CODE_MAX) {
    return { ok: false, reason: "code_length" };
  }
  if (!CODE_RE.test(code)) return { ok: false, reason: "code_charset" };
  return { ok: true, code };
}

/**
 * Extract the code from a /go/<code> pathname. Returns null when the path is
 * not a single-segment shortlink path.
 * @param {string} pathname
 * @returns {string | null}
 */
export function codeFromPath(pathname) {
  if (typeof pathname !== "string") return null;
  const match = /^\/go\/([^/]+)\/?$/.exec(pathname);
  return match ? match[1] : null;
}

