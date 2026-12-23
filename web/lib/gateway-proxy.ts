/**
 * The console reaches the gateway through this proxy and never directly.
 *
 * Why a handler and not a next.config rewrite: the platform rewrite buffers the upstream
 * response, so `/api/v1/stream` (SSE) would show nothing for minutes and then dump every event
 * at once — the exact failure the operator reports as "the website is crashing".
 *
 * Why same-origin at all: the gateway's session cookies are `__Host-` prefixed and
 * `SameSite=Strict`. A cross-origin base URL authenticates the login response and then drops
 * the cookie on every following request, which reads as "it logs me in and then nothing works".
 */
// A trycloudflare quick tunnel is ephemeral: it dies on the next reboot and the
// name is immediately reusable by a stranger. A stale value here is exactly what
// broke sign-in, so an ephemeral origin is never trusted in production.
const CONFIGURED_ORIGIN = (process.env.KALKI_API_PROXY_ORIGIN ?? '').replace(/\/+$/, '');
const ORIGIN =
  CONFIGURED_ORIGIN && !/\.trycloudflare\.com$/i.test(CONFIGURED_ORIGIN)
    ? CONFIGURED_ORIGIN
    : 'https://gateway.kalki-intelligence.in';

/** Hop-by-hop headers, plus the two fetch re-frames on its own. */
const STRIP_REQUEST = new Set([
  'connection',
  'keep-alive',
  'proxy-authenticate',
  'proxy-authorization',
  'te',
  'trailer',
  'transfer-encoding',
  'upgrade',
  'content-length',
  'host',
  // Upstream answers identity, so an SSE chunk is flushed as it is written instead of being
  // held by a compressor waiting for a buffer to fill.
  'accept-encoding',
]);

const STRIP_RESPONSE = new Set([
  'connection',
  'keep-alive',
  'transfer-encoding',
  'content-encoding',
  'content-length',
  'set-cookie',
]);

export async function forwardToGateway(req: Request, path: string, search: string): Promise<Response> {
  const target = new URL(`${ORIGIN}/api/v1${path}`);
  const incoming = new URL(req.url);
  if (search) target.search = search;
  else incoming.searchParams.forEach((value, key) => target.searchParams.append(key, value));

  const headers = new Headers();
  req.headers.forEach((value, key) => {
    if (!STRIP_REQUEST.has(key.toLowerCase())) headers.set(key, value);
  });
  headers.set('host', target.host);

  const method = req.method.toUpperCase();
  const init: RequestInit = { method, headers, redirect: 'manual', cache: 'no-store' };
  if (method !== 'GET' && method !== 'HEAD') init.body = await req.arrayBuffer();

  let upstream: Response;
  try {
    upstream = await fetch(target, init);
  } catch (err) {
    // The target host is not a secret: it is one of the two documented gateway
    // origins. Naming it, and the network cause, turns an opaque 500 into a fix.
    const cause = (err as { cause?: { code?: string } })?.cause?.code ?? (err as Error)?.name ?? 'network_error';
    return Response.json(
      {
        error: {
          code: 'upstream_unreachable',
          message: `Cannot reach gateway at ${target.origin}: ${cause}`,
          requestId: crypto.randomUUID(),
        },
      },
      { status: 502, headers: { 'cache-control': 'no-store' } },
    );
  }

  const out = new Headers();
  upstream.headers.forEach((value, key) => {
    if (!STRIP_RESPONSE.has(key.toLowerCase())) out.set(key, value);
  });
  // `__Host-` cookies are issued per-login; a collapsed single header would hand the browser a
  // malformed cookie and the session would simply never appear.
  const cookies =
    typeof upstream.headers.getSetCookie === 'function'
      ? upstream.headers.getSetCookie()
      : [upstream.headers.get('set-cookie')].filter((value): value is string => Boolean(value));
  for (const cookie of cookies) out.append('set-cookie', cookie);
  out.set('cache-control', 'no-store, no-transform');
  out.set('x-accel-buffering', 'no');

  return new Response(method === 'HEAD' ? null : upstream.body, {
    status: upstream.status,
    statusText: upstream.statusText,
    headers: out,
  });
}
