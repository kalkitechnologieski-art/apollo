import { useInfiniteQuery, useQuery, useQueryClient } from '@tanstack/react-query';
import { useCallback, useMemo, useState } from 'react';
import { api, type LeadSearchQuery } from '../lib/api';
import type { Lead } from '../types/api';

export const LEADS_KEY = ['leads', 'search'] as const;
export const LEAD_KEY = (id: string) => ['leads', 'detail', id] as const;

export interface LeadsPage {
  items: Lead[];
  next_cursor?: string | null;
  total?: number | null;
}

/**
 * Cursor-paged so a 10k-row grid walks without holding 10k queries. Pages flatten once, and
 * optimistic row patches write straight into the cached pages so the grid never re-fetches
 * underneath the operator mid-selection.
 */
export function useLeads(query: LeadSearchQuery, enabled = true) {
  const infinite = useInfiniteQuery({
    queryKey: [...LEADS_KEY, query],
    queryFn: ({ signal, pageParam }) =>
      api.leads.search({ ...query, cursor: pageParam ?? undefined }, signal) as Promise<LeadsPage>,
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (page) => page.next_cursor ?? undefined,
    enabled,
    staleTime: 20_000,
  });

  const rows = useMemo(() => infinite.data?.pages.flatMap((p) => p.items) ?? [], [infinite.data]);
  const total = infinite.data?.pages[0]?.total ?? null;

  return {
    rows,
    total,
    hasNextPage: Boolean(infinite.hasNextPage),
    fetchNextPage: infinite.fetchNextPage,
    isFetchingNextPage: infinite.isFetchingNextPage,
    isPending: infinite.isPending,
    isError: infinite.isError,
    error: infinite.error,
    refetch: infinite.refetch,
  };
}

export function useLead(id: string | null) {
  return useQuery({
    queryKey: LEAD_KEY(id ?? ''),
    queryFn: () => api.leads.get(id as string),
    enabled: Boolean(id),
    staleTime: 30_000,
  });
}

/**
 * Patches every cached copy of the given rows and returns the exact undo. An undo restores the
 * captured row objects rather than reversing the patch, so a rollback cannot invent values.
 */
export function useLeadRowPatcher() {
  const queryClient = useQueryClient();

  return useCallback(
    (ids: string[], patch: Partial<Lead>) => {
      const targets = new Set(ids);
      const listKeys = queryClient
        .getQueryCache()
        .findAll({ queryKey: LEADS_KEY })
        .map((entry) => entry.queryKey);
      const captured = new Map<string, Lead>();
      const capturedDetail = new Map<string, Lead | null>();

      for (const key of listKeys) {
        queryClient.setQueryData<LeadsPage>(key, (page) => {
          if (!page) return page;
          return {
            ...page,
            items: page.items.map((row) => {
              if (!targets.has(row.entity_id)) return row;
              if (!captured.has(row.entity_id)) captured.set(row.entity_id, row);
              return { ...row, ...patch };
            }),
          };
        });
      }

      for (const id of ids) {
        const previous = queryClient.getQueryData<Lead>(LEAD_KEY(id)) ?? null;
        capturedDetail.set(id, previous);
        if (previous) queryClient.setQueryData(LEAD_KEY(id), { ...previous, ...patch });
      }

      return () => {
        for (const [id, row] of captured) {
          for (const key of listKeys) {
            queryClient.setQueryData<LeadsPage>(key, (page) =>
              page ? { ...page, items: page.items.map((r) => (r.entity_id === id ? row : r)) } : page,
            );
          }
          const before = capturedDetail.get(id);
          if (before) queryClient.setQueryData(LEAD_KEY(id), before);
        }
      };
    },
    [queryClient],
  );
}

export function useSelection() {
  const [selected, setSelected] = useState<ReadonlySet<string>>(() => new Set());

  const toggle = useCallback((id: string, on?: boolean) => {
    setSelected((prev) => {
      const next = new Set(prev);
      if (on ?? !next.has(id)) next.add(id);
      else next.delete(id);
      return next;
    });
  }, []);

  const setMany = useCallback((ids: string[], on: boolean) => {
    setSelected(on ? new Set(ids) : new Set());
  }, []);

  const clear = useCallback(() => setSelected(new Set()), []);

  return {
    selected,
    ids: useMemo(() => [...selected], [selected]),
    count: selected.size,
    has: useCallback((id: string) => selected.has(id), [selected]),
    toggle,
    setMany,
    clear,
  };
}

export function useSavedViews() {
  return useQuery({ queryKey: ['views'], queryFn: () => api.views.list(), staleTime: 60_000 });
}

export function useLists() {
  return useQuery({ queryKey: ['lists'], queryFn: () => api.lists.list(), staleTime: 60_000 });
}
