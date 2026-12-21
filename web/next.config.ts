import type { NextConfig } from 'next';

/**
 * Cookies are `__Host-` prefixed, so the console and the gateway must share the
 * eTLD+1 (app.<zone> / api.<zone>). The rewrite below only exists for a laptop run
 * where no TLS terminator is in front of the gateway; in production the browser
 * talks to api.<zone> directly and this list is empty.
 */
const gateway = process.env.KALKI_API_PROXY_ORIGIN;

const nextConfig: NextConfig = {
  reactStrictMode: true,
  poweredByHeader: false,
  output: 'standalone',
  images: {
    remotePatterns: gateway ? [{ protocol: 'https', hostname: new URL(gateway).hostname }] : [],
  },
  experimental: {
    optimizePackageImports: ['lucide-react', 'maplibre-gl', '@tanstack/react-table'],
  },
  async rewrites() {
    if (!gateway) return [];
    return [{ source: '/api/v1/:path*', destination: `${gateway}/api/v1/:path*` }];
  },
};

export default nextConfig;
