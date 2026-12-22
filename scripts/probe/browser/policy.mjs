// Who may receive the Cloudflare Access headers, and what a text must never show (FRE-1919).
//
// This module has no dependency, so a plain `node --test` can check it. `run.mjs` holds the
// browser. The rules:
//
// * A request gets the two headers only when its origin equals one allowed origin exactly:
//   same scheme, same host, same port. A suffix, a parent domain, a sibling host, a trailing dot,
//   `user@host` tricks and a scheme change all fail.
// * An allowed origin is https. Plain http is allowed for a loopback host only (the tests), the
//   same rule as `scripts/probe/credentials.py`.
// * The headers do not pass a redirect: `run.mjs` answers an allowed request itself and gives the
//   browser the 3xx answer, so the redirect target is a new request without them.

const LOOPBACK_HOSTS = new Set(['localhost', '127.0.0.1', '[::1]']);
const ACCESS_HEADERS = new Set(['cf-access-client-id', 'cf-access-client-secret']);
const TICKET_IN_URL = /(ticket=)[^&\s'"]+/g;

export const REDACTED = '***';

/**
 * Normalise an origin string to `scheme://host[:port]`, or throw when it may not hold headers.
 *
 * @param {string} origin An origin such as `https://host.example.invalid`.
 * @returns {string} The normalised origin.
 */
export function normaliseOrigin(origin) {
  const url = new URL(origin);
  if (url.username || url.password) throw new Error('an allowed origin must hold no user or password');
  if (url.pathname !== '/' || url.search || url.hash) throw new Error('an allowed origin has scheme and host only');
  const loopback = LOOPBACK_HOSTS.has(url.hostname);
  if (url.protocol !== 'https:' && !(url.protocol === 'http:' && loopback)) {
    throw new Error('an allowed origin must use https (http only for a loopback host)');
  }
  return url.origin;
}

/**
 * Build the policy.
 *
 * @param {{allowedOrigins: string[], headers: Record<string, string>}} config Allowed origins and
 *   the headers that only they receive.
 * @returns {{headersFor: (url: string) => (Record<string, string> | null), isAllowed: (url: string) => boolean}}
 */
export function buildPolicy({ allowedOrigins, headers }) {
  if (!allowedOrigins.length) throw new Error('at least one allowed origin is needed');
  const allowed = new Set(allowedOrigins.map(normaliseOrigin));
  const isAllowed = (raw) => {
    let url;
    try {
      url = new URL(raw);
    } catch {
      return false;
    }
    if (url.username || url.password) return false;
    return allowed.has(url.origin);
  };
  return {
    isAllowed,
    headersFor: (raw) => (isAllowed(raw) ? { ...headers } : null),
  };
}

/**
 * Build a text redactor. It hides each secret, each URL-encoded form of it, and any `ticket=` value.
 *
 * @param {Iterable<string>} secrets Values to hide. Empty strings are ignored.
 * @returns {(text: string) => string}
 */
export function buildRedactor(secrets) {
  const forms = new Set();
  for (const secret of secrets) {
    if (!secret) continue;
    forms.add(secret);
    forms.add(encodeURIComponent(secret));
    forms.add(Buffer.from(secret).toString('base64'));
  }
  const ordered = [...forms].sort((a, b) => b.length - a.length);
  return (text) => {
    let out = String(text);
    for (const form of ordered) out = out.split(form).join(REDACTED);
    return out.replace(TICKET_IN_URL, `$1${REDACTED}`);
  };
}

/**
 * Return a URL as `origin + path`, without the query and the fragment. A query can hold a ticket.
 *
 * @param {string} raw A URL.
 * @returns {string}
 */
export function urlForLog(raw) {
  try {
    const url = new URL(raw);
    return `${url.origin}${url.pathname}`;
  } catch {
    return '<unparsable url>';
  }
}

/**
 * Return a copy of a header map without the Access headers.
 *
 * @param {Record<string, string>} headers Header names and values.
 * @returns {Record<string, string>}
 */
export function stripAccessHeaders(headers) {
  return Object.fromEntries(Object.entries(headers).filter(([name]) => !ACCESS_HEADERS.has(name.toLowerCase())));
}

/**
 * Tell whether a request that went out leaks an Access header: the URL is not an allowed origin
 * and the headers as sent hold an Access header. The wire check of `run.mjs` calls it.
 *
 * @param {string} url The URL of the request.
 * @param {Record<string, string>} sentHeaders The headers as the browser sent them.
 * @param {{isAllowed: (url: string) => boolean}} policy The policy.
 * @returns {boolean}
 */
export function leaksAccessHeaders(url, sentHeaders, policy) {
  if (policy.isAllowed(url)) return false;
  return Object.keys(sentHeaders).some((name) => ACCESS_HEADERS.has(name.toLowerCase()));
}
