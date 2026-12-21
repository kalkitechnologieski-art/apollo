import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useCallback } from 'react';
import { api, setActiveOrg } from '../lib/api';
import { useSession } from './use-permission';
import type { Membership, OrgBrand } from '../types/api';

export const BRAND_KEY = ['org', 'brand'] as const;

export function useBrandQuery(enabled: boolean) {
  return useQuery({
    queryKey: BRAND_KEY,
    queryFn: () => api.org.brand(),
    enabled,
    staleTime: 5 * 60_000,
  });
}

/**
 * §2 resolves the tenant from the session plus X-Active-Org. There is no switch endpoint: switching
 * means setting the header, dropping every tenant cache and re-reading /auth/me.
 */
export function useOrg() {
  const { me, applyMe, brand } = useSession();
  const queryClient = useQueryClient();
  const memberships: Membership[] = (me?.memberships ?? []).filter((m) => m.status === 'active');
  const active = memberships.find((m) => m.org_id === me?.active_org_id) ?? null;

  const switchTo = useCallback(
    async (orgId: string) => {
      if (orgId === me?.active_org_id) return;
      setActiveOrg(orgId);
      queryClient.clear();
      const next = await api.auth.me();
      applyMe(next);
      const freshBrand = await api.org.brand().catch(() => null);
      queryClient.setQueryData(BRAND_KEY, freshBrand);
    },
    [applyMe, me?.active_org_id, queryClient],
  );

  return {
    memberships,
    active,
    activeOrgId: me?.active_org_id ?? null,
    org8: me?.org8 ?? null,
    brand: brand as OrgBrand | null,
    switchTo,
  };
}

export function useBrand() {
  return useBrandQuery(true).data ?? null;
}
