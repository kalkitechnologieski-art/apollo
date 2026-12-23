import { render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { describe, expect, it, vi } from 'vitest';
import { SessionContext, type SessionValue } from '../lib/session-context';
import { ApiError } from '../lib/api';
import type { AuthMe } from '../types/api';

const mocks = vi.hoisted(() => ({
  list: vi.fn(),
  counters: vi.fn(),
  jobs: vi.fn(),
  health: vi.fn(),
}));

vi.mock('../lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../lib/api')>();
  return {
    ...actual,
    api: {
      ...actual.api,
      taps: { ...actual.api.taps, list: mocks.list },
      ops: { ...actual.api.ops, counters: mocks.counters, health: mocks.health },
      enrich: { ...actual.api.enrich, jobs: mocks.jobs },
    },
  };
});

vi.mock('next/navigation', () => ({
  useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
  usePathname: () => '/',
}));

vi.mock('next/link', () => ({
  default: ({ href, children, ...rest }: { href: unknown; children: React.ReactNode }) => (
    <a href={String(href)} {...rest}>
      {children}
    </a>
  ),
}));

vi.mock('../hooks/use-kalki-sse', () => ({
  useKalkiSse: () => ({
    state: 'off',
    last: {},
    counts: { new_consumer: 0, job_update: 0, session_alert: 0, tap_request: 0, counter_update: 0 },
  }),
}));

import OverviewPage from '../app/(console)/page';

function httpError(status: number) {
  return new ApiError({
    code: `http_${status}`,
    message: `failed ${status}`,
    status,
    requestId: '',
    method: 'GET',
    path: '/x',
  });
}

function session(): SessionValue {
  return {
    me: { org8: 'acme', active_org_id: 'org_1', memberships: [], role: 'founder', csrf_token: null } as unknown as AuthMe,
    loading: false,
    role: 'founder',
    isPlatformAdmin: false,
    impersonating: null,
    brand: null,
    brandError: false,
    retryBrand: () => {},
    reload: () => {},
    signOut: async () => {},
    applyMe: () => {},
  };
}

function renderOverview() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <SessionContext.Provider value={session()}>
        <OverviewPage />
      </SessionContext.Provider>
    </QueryClientProvider>,
  );
}

describe('OverviewPage', () => {
  it('does not crash when health answers the gateway HealthOut shape and the other reads fail', async () => {
    // The live gateway answers { ok, state, checks, limits } - not the flat api/worker/db fields
    // the screen was written against. This is the payload that crashed the page on statusFor(undefined).
    mocks.health.mockResolvedValue({
      ok: true,
      state: 'live',
      version: '1',
      request_id: 'r1',
      checks: { control: 'up', redis: 'up' },
      limits: { uptime_s: 3700 },
    });
    mocks.counters.mockRejectedValue(httpError(404));
    mocks.list.mockRejectedValue(httpError(500));
    mocks.jobs.mockRejectedValue(httpError(405));

    renderOverview();

    expect(await screen.findByText('Overall')).toBeInTheDocument();
    expect(screen.getByText('Live')).toBeInTheDocument();
    expect(screen.getByText('Control')).toBeInTheDocument();
    expect(screen.getByText('Redis')).toBeInTheDocument();
    expect(screen.getByText(/up 1h 1m/)).toBeInTheDocument();
    // A 404 is named as unavailable, never dressed up as empty data.
    expect(screen.getByText(/counters is not available from this gateway build/)).toBeInTheDocument();
    // 500 and 405 keep the card and offer the retry.
    expect(screen.getByText('The approval queue could not be loaded')).toBeInTheDocument();
    expect(screen.getByText('The job queue could not be loaded')).toBeInTheDocument();
  });

  it('renders Unknown, not a crash, when the health payload omits fields', async () => {
    mocks.health.mockResolvedValue({});
    mocks.counters.mockRejectedValue(httpError(500));
    mocks.list.mockRejectedValue(httpError(404));
    mocks.jobs.mockResolvedValue({ items: [] });

    renderOverview();

    expect(await screen.findByText('Overall')).toBeInTheDocument();
    expect(screen.getByText('Unknown')).toBeInTheDocument();
    expect(screen.getByText(/approval queue is not available from this gateway build/)).toBeInTheDocument();
  });
});
