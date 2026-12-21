import type { NextConfig } from 'next';

/**
 * The gateway is reached through `app/api/v1/[[...path]]/route.ts`, not through a rewrite and
 * never directly by the browser. Its session cookies are `__Host-` prefixed with
 * `SameSite=Strict`, so any cross-origin base URL drops them and the console looks like it
 * cannot hold a session — same-origin proxying is the transport, not a convenience.
 *
 * KALKI_API_PROXY_ORIGIN is read at runtime by that route handler, so re-pointing the console at
 * a new tunnel needs an env change and a redeploy, not a code change.
 */
const gateway = process.env.KALKI_API_PROXY_ORIGIN ?? 'https://clouds-offer-relief-amount.trycloudflare.com';

const nextConfig: NextConfig = {
  reactStrictMode: true,
  poweredByHeader: false,
  output: 'standalone',
  images: {
    remotePatterns: [{ protocol: 'https', hostname: new URL(gateway).hostname }],
  },
  experimental: {
    optimizePackageImports: ['lucide-react', 'maplibre-gl', '@tanstack/react-table'],
  },
};

export default nextConfig;
