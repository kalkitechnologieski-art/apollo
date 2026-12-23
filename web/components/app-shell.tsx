'use client';

import Link from 'next/link';
import { usePathname, useRouter } from 'next/navigation';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useState } from 'react';
import {
  Command,
  GaugeCircle,
  KeyRound,
  LayoutGrid,
  LogOut,
  Map as MapIcon,
  Menu,
  Radio,
  RefreshCcwDot,
  ShieldCheck,
  Sigma,
  Swords,
  Tag,
  Users,
  Zap,
} from 'lucide-react';
import { clsx } from 'clsx';
import { api } from '../lib/api';
import { num } from '../lib/format';
import { useKalkiSse } from '../hooks/use-kalki-sse';
import { usePermission, useSession } from '../hooks/use-permission';
import { ImpersonationBanner } from './impersonation-banner';
import { OrgSwitcher } from './org-switcher';
import { CommandPalette } from './command-palette';
import { ActionButton } from './action-button';

const NAV = [
  { href: '/', label: 'Overview', icon: GaugeCircle, capability: 'org.read' as const },
  { href: '/workflows', label: 'Workflows', icon: Zap, capability: 'org.read' as const },
  { href: '/map', label: 'Signal Map', icon: MapIcon, capability: 'map.read' as const },
  { href: '/signals', label: 'Signals', icon: Radio, capability: 'signal.read' as const },
  { href: '/leads', label: 'Leads', icon: Users, capability: 'lead.read' as const },
  { href: '/competitors', label: 'Competitors', icon: Swords, capability: 'lead.read' as const },
  { href: '/lists', label: 'Lists and views', icon: Tag, capability: 'lead.read' as const },
  { href: '/sessions', label: 'Collection sessions', icon: Sigma, capability: 'browser.control' as const },
  { href: '/crm-sync', label: 'CRM sync', icon: RefreshCcwDot, capability: 'crm.sync' as const },
  { href: '/taps', label: 'Approvals', icon: ShieldCheck, capability: 'tap.read' as const },
  { href: '/settings', label: 'Settings', icon: KeyRound, capability: 'org.read' as const },
];

const MOBILE_TABS = [
  { href: '/', label: 'Home', icon: GaugeCircle },
  { href: '/map', label: 'Map', icon: MapIcon },
  { href: '/workflows', label: 'Flows', icon: Zap },
  { href: '/leads', label: 'Leads', icon: Users },
  { href: '/signals', label: 'Signals', icon: Radio },
];

export function AppShell({ children }: { children: React.ReactNode }) {
  const pathname = usePathname();
  const router = useRouter();
  const queryClient = useQueryClient();
  const { can } = usePermission();
  const { brand, isPlatformAdmin, impersonating } = useSession();
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [navOpen, setNavOpen] = useState(false);
  const { state } = useKalkiSse({ enabled: true });

  const waiting = useQuery({
    queryKey: ['taps', 'staged-count'],
    queryFn: async () => {
      const page = await api.taps.list();
      return (page.items ?? []).filter((tap) => tap.status === 'staged').length;
    },
    refetchInterval: 30_000,
    enabled: can('tap.read'),
  });

  const endSession = () => {
    // The gateway already denied the jti; drop tenant caches so nothing survives on the way out.
    queryClient.clear();
    router.replace('/login');
  };

  return (
    <div className="kk-grain flex min-h-dvh">
      <aside className="sticky top-0 hidden h-dvh w-[15rem] shrink-0 flex-col border-r kk-hairline bg-obsidian-950/70 lg:flex">
        <div className="flex items-center gap-2.5 border-b kk-hairline px-4 py-3.5">
          <span
            aria-hidden
            className="grid size-7 place-items-center rounded-[var(--radius-sm)] border text-2xs font-semibold"
            style={{
              borderColor: brand?.accent ?? 'var(--color-gold-600)',
              color: brand?.accent ?? 'var(--color-gold-500)',
              background: 'var(--color-obsidian-850)',
            }}
          >
            {brand?.logo_data_url ? (
              // eslint-disable-next-line @next/next/no-img-element
              <img src={brand.logo_data_url} alt="" className="size-full rounded-[3px] object-contain" />
            ) : (
              'K'
            )}
          </span>
          <div className="min-w-0">
            <p className="kk-wordmark truncate text-sm text-parchment">{brand?.org_name ?? 'ASTRADESK'}</p>
            <p className="kk-label">
              {impersonating ? 'client view' : isPlatformAdmin ? 'by KALKI Intelligence · platform' : 'by KALKI Intelligence'}
            </p>
          </div>
        </div>

        <nav aria-label="Workspace" className="flex-1 space-y-0.5 overflow-y-auto p-2">          {NAV.filter((item) => can(item.capability)).map((item) => {
            const active = item.href === '/' ? pathname === '/' : pathname.startsWith(item.href);
            return (
              <Link
                key={item.href}
                href={item.href}
                aria-current={active ? 'page' : undefined}
                className={clsx(
                  'flex items-center gap-2.5 rounded-[var(--radius-md)] px-2.5 py-1.5 text-sm transition-colors',
                  active
                    ? 'bg-obsidian-800 text-parchment shadow-[inset_2px_0_0_0_var(--color-gold-500)]'
                    : 'text-muted hover:bg-obsidian-850 hover:text-parchment',
                )}
              >
                <item.icon className="size-4 shrink-0" aria-hidden />
                <span className="flex-1 truncate">{item.label}</span>
                {item.href === '/taps' && (waiting.data ?? 0) > 0 ? (
                  <span className="kk-num rounded-full border border-gold-600/60 bg-gold-500/15 px-1.5 text-2xs text-gold-300">
                    {num(waiting.data ?? 0)}
                  </span>
                ) : null}
              </Link>
            );
          })}

          {isPlatformAdmin && !impersonating ? (
            <div className="pt-3">
              <p className="kk-label px-2.5 pb-1">Platform</p>
              <Link
                href="/admin"
                className={clsx(
                  'flex items-center gap-2.5 rounded-[var(--radius-md)] px-2.5 py-1.5 text-sm',
                  pathname.startsWith('/admin')
                    ? 'bg-obsidian-800 text-parchment shadow-[inset_2px_0_0_0_var(--color-gold-500)]'
                    : 'text-muted hover:bg-obsidian-850 hover:text-parchment',
                )}
              >
                <LayoutGrid className="size-4" aria-hidden />
                Organisations
              </Link>
            </div>
          ) : null}
        </nav>

        <div className="border-t kk-hairline p-2">
          <p className="px-2.5 py-1 text-2xs text-faint">
            Autopilot workflows execute verified outreach automatically. Review-mode exceptions land in Approvals.
          </p>
        </div>
      </aside>

      <div className="flex min-w-0 flex-1 flex-col">
        <ImpersonationBanner />

        <header className="sticky top-0 z-20 flex flex-wrap items-center gap-3 border-b kk-hairline bg-obsidian-900/85 px-4 py-2.5 backdrop-blur">
          <button
            type="button"
            className="inline-flex items-center justify-center rounded-[var(--radius-md)] border kk-hairline bg-obsidian-850 p-2 text-muted lg:hidden"
            aria-label="Open navigation"
            aria-expanded={navOpen}
            onClick={() => setNavOpen(true)}
          >
            <Menu className="size-4" aria-hidden />
          </button>
          <OrgSwitcher />

          <button
            type="button"
            onClick={() => setPaletteOpen(true)}
            className="ml-auto flex items-center gap-2 rounded-[var(--radius-md)] border kk-hairline bg-obsidian-850 px-2.5 py-1.5 text-sm text-muted hover:text-parchment"
          >
            <Command className="size-3.5" aria-hidden />
            Search or run
            <kbd className="kk-num rounded border border-obsidian-600 px-1 text-2xs text-faint">⌘K</kbd>
          </button>

          <LiveState state={state} />

          <div className="flex items-center gap-2">
            <ActionButton
              action="auth.signout"
              variant="ghost"
              size="sm"
              icon={<LogOut className="size-4" aria-hidden />}
              onDone={endSession}
            />
          </div>
        </header>

        <main id="kalki-main" className="min-w-0 flex-1 px-4 py-5 lg:px-6">
          {children}
        </main>
      </div>

      {navOpen ? (
        <div className="fixed inset-0 z-40 lg:hidden" role="dialog" aria-modal="true" aria-label="Workspace navigation">
          <button type="button" aria-label="Close navigation" className="absolute inset-0 bg-obsidian-950/75 backdrop-blur-sm" onClick={() => setNavOpen(false)} />
          <nav className="absolute inset-y-0 left-0 flex w-72 max-w-[85vw] flex-col gap-0.5 overflow-y-auto border-r kk-hairline bg-obsidian-950 p-2">
            <p className="kk-label px-2.5 pb-1 pt-2">{brand?.org_name ?? 'ASTRADESK'}</p>
            {NAV.filter((item) => can(item.capability)).map((item) => {
              const active = item.href === '/' ? pathname === '/' : pathname.startsWith(item.href);
              return (
                <Link
                  key={item.href}
                  href={item.href}
                  onClick={() => setNavOpen(false)}
                  aria-current={active ? 'page' : undefined}
                  className={clsx(
                    'flex items-center gap-2.5 rounded-[var(--radius-md)] px-2.5 py-2.5 text-sm',
                    active ? 'bg-obsidian-800 text-parchment shadow-[inset_2px_0_0_0_var(--color-gold-500)]' : 'text-muted hover:bg-obsidian-850 hover:text-parchment',
                  )}
                >
                  <item.icon className="size-4 shrink-0" aria-hidden />
                  <span className="flex-1 truncate">{item.label}</span>
                </Link>
              );
            })}
          </nav>
        </div>
      ) : null}

      <nav
        aria-label="Mobile quick navigation"
        className="fixed inset-x-0 bottom-0 z-30 flex items-center justify-around border-t kk-hairline bg-obsidian-950/95 px-1 pb-[max(env(safe-area-inset-bottom),0.35rem)] pt-1.5 backdrop-blur lg:hidden"
      >
        {MOBILE_TABS.map((tab) => {
          const active = tab.href === '/' ? pathname === '/' : pathname.startsWith(tab.href);
          return (
            <Link
              key={tab.href}
              href={tab.href}
              aria-current={active ? 'page' : undefined}
              className={clsx(
                'flex min-w-0 flex-1 flex-col items-center gap-0.5 rounded-[var(--radius-sm)] py-1 text-[10px] font-medium transition-colors',
                active ? 'text-gold-500' : 'text-muted hover:text-parchment',
              )}
            >
              <tab.icon className="size-4" aria-hidden />
              <span className="truncate">{tab.label}</span>
            </Link>
          );
        })}
      </nav>

      <CommandPalette open={paletteOpen} onOpenChange={setPaletteOpen} />
    </div>
  );
}

function LiveState({ state }: { state: ReturnType<typeof useKalkiSse>['state'] }) {
  const copy =
    state === 'open'
      ? { label: 'Live', color: 'var(--color-verdict-yes)' }
      : state === 'connecting'
        ? { label: 'Connecting', color: 'var(--color-verdict-warn)' }
        : state === 'stale'
          ? { label: 'Stream idle', color: 'var(--color-verdict-warn)' }
          : { label: 'Stream closed', color: 'var(--color-verdict-no)' };

  return (
    <p
      role="status"
      aria-live="polite"
      className="flex items-center gap-1.5 text-2xs text-muted"
      title={`Live events over GET /stream: ${state}`}
    >
      <span
        aria-hidden
        className={clsx('size-1.5 rounded-full', state === 'open' && 'animate-[var(--animate-breathe)]')}
        style={{ background: copy.color }}
      />
      {copy.label}
    </p>
  );
}
