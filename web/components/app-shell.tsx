'use client';

import Link from 'next/link';
import { usePathname, useRouter } from 'next/navigation';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useEffect, useState } from 'react';
import * as Dialog from '@radix-ui/react-dialog';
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
  X,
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
  { href: '/leads', label: 'Leads', icon: Users, capability: 'lead.read' as const },
  { href: '/signals', label: 'Signals', icon: Radio, capability: 'signal.read' as const },
  { href: '/map', label: 'Signal Map', icon: MapIcon, capability: 'map.read' as const },
  { href: '/competitors', label: 'Competitors', icon: Swords, capability: 'lead.read' as const },
  { href: '/lists', label: 'Lists and views', icon: Tag, capability: 'lead.read' as const },
  { href: '/sessions', label: 'Collection sessions', icon: Sigma, capability: 'browser.control' as const },
  { href: '/crm-sync', label: 'CRM sync', icon: RefreshCcwDot, capability: 'crm.sync' as const },
  { href: '/taps', label: 'Approvals', icon: ShieldCheck, capability: 'tap.read' as const },
  { href: '/settings', label: 'Settings', icon: KeyRound, capability: 'org.read' as const },
];

/** The thumb-zone five: the destinations a phone user opens all day. */
const MOBILE_HREFS = ['/', '/leads', '/map', '/taps', '/settings'] as const;

function isActive(pathname: string, href: string): boolean {
  return href === '/' ? pathname === '/' : pathname.startsWith(href);
}

const ACTIVE_NAV = 'bg-obsidian-800 text-parchment shadow-[inset_1.5px_0_0_0_var(--color-silver-300)]';
const IDLE_NAV = 'text-muted hover:bg-obsidian-850 hover:text-parchment';

export function AppShell({ children }: { children: React.ReactNode }) {
  const pathname = usePathname();
  const router = useRouter();
  const queryClient = useQueryClient();
  const { can } = usePermission();
  const { brand, isPlatformAdmin, impersonating, me } = useSession();
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [navOpen, setNavOpen] = useState(false);
  // On the platform plane there may be no tenant to subscribe to; the stream opens only with one.
  const { state } = useKalkiSse({ enabled: Boolean(me?.active_org_id) });

  const waiting = useQuery({
    queryKey: ['taps', 'staged-count'],
    queryFn: async () => {
      const page = await api.taps.list();
      return (page.items ?? []).filter((tap) => tap.status === 'staged').length;
    },
    refetchInterval: 30_000,
    enabled: can('tap.read') && Boolean(me?.active_org_id || impersonating),
  });

  const endSession = () => {
    // The gateway already denied the jti; drop tenant caches so nothing survives on the way out.
    queryClient.clear();
    router.replace('/login');
  };

  const allowed = NAV.filter((item) => can(item.capability));
  const mobileItems = MOBILE_HREFS.map((href) => allowed.find((item) => item.href === href)).filter(
    (item): item is (typeof NAV)[number] => Boolean(item),
  );

  return (
    <div className="flex min-h-dvh">
      <aside className="sticky top-0 hidden h-dvh w-[15rem] shrink-0 flex-col border-r kk-hairline bg-[linear-gradient(180deg,var(--color-obsidian-900),var(--color-obsidian-950))] lg:flex">
          <div className="flex items-center gap-2.5 border-b kk-hairline px-4 py-3.5">
            <span
              aria-hidden
              className="grid size-7 place-items-center rounded-[var(--radius-sm)] border text-2xs font-semibold"
              style={{
                borderColor: brand?.accent ?? 'var(--color-silver-500)',
                color: brand?.accent ?? 'var(--color-silver-200)',
                background: 'var(--color-obsidian-850)',
                boxShadow: 'inset 0 1px 0 rgb(255 255 255 / 0.06)',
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
              <p className="truncate text-sm font-medium text-parchment">{brand?.org_name ?? 'KALKI OS'}</p>
              <p className="kk-label">
                {impersonating ? 'client view' : isPlatformAdmin ? 'platform' : 'tenant console'}
              </p>
            </div>
          </div>

          <nav aria-label="Workspace" className="flex-1 space-y-0.5 overflow-y-auto p-2">
            {allowed.map((item) => {
              const active = isActive(pathname, item.href);
              return (
                <Link
                  key={item.href}
                  href={item.href}
                  aria-current={active ? 'page' : undefined}
                  className={clsx(
                    'ux-press flex items-center gap-2.5 rounded-[var(--radius-md)] px-2.5 py-1.5 text-sm transition-colors',
                    active ? ACTIVE_NAV : IDLE_NAV,
                  )}
                >
                  <item.icon className="size-4 shrink-0" aria-hidden />
                  <span className="flex-1 truncate">{item.label}</span>
                  {item.href === '/taps' && (waiting.data ?? 0) > 0 ? (
                    <span className="kk-num rounded-full border border-gold-500/50 bg-gold-500/12 px-1.5 text-2xs text-gold-300">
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
                  aria-current={pathname.startsWith('/admin') ? 'page' : undefined}
                  className={clsx(
                    'ux-press flex items-center gap-2.5 rounded-[var(--radius-md)] px-2.5 py-1.5 text-sm transition-colors',
                    pathname.startsWith('/admin') ? ACTIVE_NAV : IDLE_NAV,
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
              Nothing in this console sends, publishes or spends without your approval on the Approvals screen.
            </p>
          </div>
        </aside>

      <div className="flex min-w-0 flex-1 flex-col">
        <ImpersonationBanner />

        <header className="ux-safe-top sticky top-0 z-20 flex flex-wrap items-center gap-2 border-b kk-hairline bg-obsidian-900/75 px-3 py-2 backdrop-blur-xl sm:gap-3 sm:px-4 sm:py-2.5">
          <button
            type="button"
            className="ux-tap ux-press inline-flex min-h-9 min-w-9 items-center justify-center rounded-[var(--radius-md)] border kk-hairline bg-obsidian-850 p-2 text-muted transition-colors hover:text-parchment lg:hidden"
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
            className="ux-tap ux-press ml-auto flex items-center gap-2 rounded-[var(--radius-md)] border kk-hairline bg-obsidian-850 px-2.5 py-1.5 text-sm text-muted transition-colors hover:border-obsidian-600 hover:text-parchment"
            title="Command palette (Ctrl+K or ⌘K)"
            aria-keyshortcuts="Control+K Meta+K"
          >
            <Command className="size-3.5" aria-hidden />
            <span className="hidden sm:inline">Search or run</span>
            <kbd className="kk-num hidden rounded border border-obsidian-600 bg-obsidian-950 px-1 text-2xs text-faint sm:inline">
              Ctrl K
            </kbd>
          </button>

          <LiveState state={state} />

          <ActionButton
            action="auth.signout"
            variant="ghost"
            size="sm"
            iconOnlyOnMobile
            icon={<LogOut className="size-4" aria-hidden />}
            onDone={endSession}
          />
        </header>

        <main id="kalki-main" className="min-w-0 flex-1 px-4 py-5 pb-24 lg:px-6 lg:pb-6">
          <div key={pathname} className="ux-view-enter">
            {children}
          </div>
        </main>
      </div>

      {/* Mobile navigation is a Radix dialog, so focus trap, Esc and scroll lock come for free. */}
      <Dialog.Root open={navOpen} onOpenChange={setNavOpen}>
        <Dialog.Portal>
          <Dialog.Overlay className="ux-overlay fixed inset-0 z-40 bg-obsidian-950/72 backdrop-blur-[6px] lg:hidden" />
          <Dialog.Content
            aria-describedby={undefined}
            className="ux-nav-drawer fixed inset-y-0 left-0 z-50 flex w-72 max-w-[85vw] flex-col gap-0.5 overflow-y-auto border-r kk-hairline bg-[linear-gradient(180deg,var(--color-obsidian-900),var(--color-obsidian-950))] p-2 pb-[max(0.5rem,env(safe-area-inset-bottom))] shadow-[var(--shadow-pop)] lg:hidden"
          >
            <div className="flex items-center justify-between px-2.5 pb-1 pt-2">
              <Dialog.Title className="kk-label">{brand?.org_name ?? 'KALKI OS'}</Dialog.Title>
              <Dialog.Close asChild>
                <button
                  type="button"
                  aria-label="Close navigation"
                  className="ux-tap -mr-1 inline-flex min-h-9 min-w-9 items-center justify-center rounded-[var(--radius-sm)] text-muted transition-colors hover:bg-obsidian-850 hover:text-parchment"
                >
                  <X className="size-4" aria-hidden />
                </button>
              </Dialog.Close>
            </div>
            {allowed.map((item) => {
              const active = isActive(pathname, item.href);
              return (
                <Link
                  key={item.href}
                  href={item.href}
                  onClick={() => setNavOpen(false)}
                  aria-current={active ? 'page' : undefined}
                  className={clsx(
                    'flex items-center gap-2.5 rounded-[var(--radius-md)] px-2.5 py-2.5 text-sm transition-colors',
                    active ? ACTIVE_NAV : IDLE_NAV,
                  )}
                >
                  <item.icon className="size-4 shrink-0" aria-hidden />
                  <span className="flex-1 truncate">{item.label}</span>
                </Link>
              );
            })}
            {isPlatformAdmin && !impersonating ? (
              <Link
                href="/admin"
                onClick={() => setNavOpen(false)}
                className="flex items-center gap-2.5 rounded-[var(--radius-md)] px-2.5 py-2.5 text-sm text-muted transition-colors hover:bg-obsidian-850 hover:text-parchment"
              >
                <LayoutGrid className="size-4 shrink-0" aria-hidden />
                <span className="flex-1 truncate">Organisations</span>
              </Link>
            ) : null}
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>

      {/* Thumb-zone tab bar: only rendered for phones/tablets. */}
      {mobileItems.length > 0 ? (
        <nav aria-label="Primary" className="ux-bottom-nav lg:hidden">
          {mobileItems.map((item) => {
            const active = isActive(pathname, item.href);
            return (
              <Link
                key={item.href}
                href={item.href}
                aria-current={active ? 'page' : undefined}
                className="ux-bottom-link ux-press"
              >
                <item.icon className="size-5" aria-hidden />
                {item.label.split(' ')[0]}
              </Link>
            );
          })}
        </nav>
      ) : null}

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
          : state === 'off'
            ? { label: 'Not subscribed', color: 'var(--color-faint)' }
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
        style={{ background: copy.color, boxShadow: `0 0 8px -1px ${copy.color}` }}
      />
      {copy.label}
    </p>
  );
}
