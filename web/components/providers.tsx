'use client';

import { useQuery, QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { usePathname, useRouter } from 'next/navigation';
import { useCallback, useEffect, useMemo, useState } from 'react';
import { ApiError, api, onSessionLost, seedCsrfToken, setActiveOrg } from '../lib/api';
import { SessionContext } from '../lib/session-context';
import { pushToast } from '../lib/toast';
import { BRAND_KEY } from '../hooks/use-org';
import { ToastHost } from './toast-host';
import type { AuthMe } from '../types/api';

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 15_000,
      refetchOnWindowFocus: false,
      retry: (count, error) => (error instanceof ApiError ? error.retryable && count < 2 : count < 1),
    },
    mutations: { retry: 0 },
  },
});

export function AppProviders({ children }: { children: React.ReactNode }) {
  return (
    <QueryClientProvider client={queryClient}>
      <SessionBoundary>{children}</SessionBoundary>
      <ToastHost />
    </QueryClientProvider>
  );
}

function SessionBoundary({ children }: { children: React.ReactNode }) {
  const router = useRouter();
  const pathname = usePathname();
  const [me, setMe] = useState<AuthMe | null>(null);
  const [settled, setSettled] = useState(false);

  const brandQuery = useQuery({
    queryKey: BRAND_KEY,
    queryFn: () => api.org.brand(),
    enabled: Boolean(me?.active_org_id),
    staleTime: 5 * 60_000,
  });

  const applyMe = useCallback((next: AuthMe) => {
    // A fresh session can arrive without an active org even though the account has a
    // seat. The gateway accepts X-Active-Org only for memberships, so the first
    // membership is the only sane default - never invent an org.
    const orgId = next.active_org_id ?? next.memberships?.[0]?.org_id ?? null;
    setMe(orgId === next.active_org_id ? next : { ...next, active_org_id: orgId });
    seedCsrfToken(next.csrf_token ?? null);
    // §2: the tenant comes from the session, and X-Active-Org must be one of the memberships.
    setActiveOrg(orgId);
  }, []);

  useEffect(() => {
    let cancelled = false;
    api.auth
      .me()
      .then((next) => {
        if (!cancelled) applyMe(next);
      })
      .catch(() => {
        if (!cancelled) setMe(null);
      })
      .finally(() => {
        if (!cancelled) setSettled(true);
      });
    return () => {
      cancelled = true;
    };
  }, [applyMe]);

  useEffect(() => {
    const off = onSessionLost((reason) => {
      setMe(null);
      queryClient.clear();
      pushToast({
        id: 'session-lost',
        tone: 'warn',
        title: reason === 'revoked' ? 'This session was revoked' : 'Your session ended',
        body: 'Sign in again to continue. Nothing you staged was sent.',
        ttlMs: 12_000,
      });
      const here = pathname ?? '/';
      const onPublicAuthScreen = ['/login', '/reset', '/verify', '/request-access', '/mfa'].some(
        (p) => here === p || here.startsWith(`${p}/`) || here.startsWith(`${p}?`),
      );
      if (!onPublicAuthScreen) router.replace(`/login?next=${encodeURIComponent(here)}`);
    });
    return off;
  }, [pathname, router]);

  const signOut = useCallback(async () => {
    try {
      await api.auth.logout();
    } finally {
      setMe(null);
      queryClient.clear();
      router.replace('/login');
    }
  }, [router]);

  const value = useMemo(
    () => ({
      me,
      loading: !settled,
      // `role` on the wire is the tenant role and `control_role` is the kalki_control one. A
      // platform admin without an impersonation seat has no tenant role at all (CONTRACT §2),
      // so the console reads them as platform_admin rather than falling back to "signed out".
      role: (me?.impersonation?.role ?? me?.role ??
        (me?.control_role === 'platform_admin' ? 'platform_admin' : null)),
      isPlatformAdmin: (me?.control_role ?? me?.role) === 'platform_admin',
      impersonating: me?.impersonation ?? null,
      brand: brandQuery.data ?? null,
      brandError: brandQuery.isError,
      retryBrand: () => {
        void brandQuery.refetch();
      },
      reload: () => {
        void api.auth.me().then(applyMe).catch(() => setMe(null));
      },
      signOut,
      applyMe,
    }),
    [applyMe, brandQuery.data, brandQuery.isError, brandQuery.refetch, me, settled, signOut],
  );

  return <SessionContext.Provider value={value}>{children}</SessionContext.Provider>;
}
