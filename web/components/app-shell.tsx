'use client';

import Link from 'next/link';
import { usePathname, useRouter } from 'next/navigation';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useEffect, useState } from 'react';
import * as Dialog from '@radix-ui/react-dialog';
import {
  Activity,
  Building2,
  Command,
  GaugeCircle,
  Inbox,
  LayoutGrid,
  LogOut,
  Map as MapIcon,
  Menu,
  MessageCircle,
  PanelLeftClose,
  PanelLeftOpen,
  Radio,
  RefreshCcwDot,
  Send,
  Settings as SettingsIcon,
  ShieldCheck,
  Sigma,
  Swords,
  Tag,
  Users,
  Workflow,
  X,
  type LucideIcon,
} from 'lucide-react';
import { clsx } from 'clsx';
import { api } from '../lib/api';
import { num } from '../lib/format';
import type { Capability } from '../lib/permissions';
import { roleLabels } from '../lib/tokens';
import { useKalkiSse } from '../hooks/use-kalki-sse';
import { usePermission, useSession } from '../hooks/use-permission';
import { ImpersonationBanner } from './impersonation-banner';
import { OrgSwitcher } from './org-switcher';
import { NotificationBell } from './notification-bell';
import { CommandPalette } from './command-palette';
import { ActionButton } from './action-button';

interface NavItem {
  href: string;
  label: string;
  /** Compact label for the thumb-zone bar only; the sidebar always shows `label`. */
  short?: string;
  icon: LucideIcon;
  capability: Capability;
}

/**
 * Grouped destinations. Capability is the tenant gate from lib/permissions.ts for
 * every item except Admin, which is a platform-plane destination gated below by
 * the effective platform-admin derivation (control_role fallback OR role).
 */
const NAV_GROUPS: { label: string; items: NavItem[] }[] = [
  {
    label: 'WORKSPACE',
    items: [
      { href: '/', label: 'Overview', icon: GaugeCircle, capability: 'org.read' },
      { href: '/leads', label: 'Leads', icon: Users, capability: 'lead.read' },
      { href: '/signals', label: 'Signals', icon: Radio, capability: 'signal.read' },
      { href: '/map', label: 'Signal Map', short: 'Map', icon: MapIcon, capability: 'map.read' },
    ],
  },
  {
    label: 'PIPELINE',
    items: [
      { href: '/whatsapp', label: 'WhatsApp', short: 'WA', icon: MessageCircle, capability: 'lead.read' },
      { href: '/outreach', label: 'Outreach', icon: Send, capability: 'lead.read' },
      { href: '/inbox', label: 'Inbox', icon: Inbox, capability: 'lead.read' },
      { href: '/competitors', label: 'Competitors', icon: Swords, capability: 'lead.read' },
      { href: '/lists', label: 'Lists and views', icon: Tag, capability: 'lead.read' },
      { href: '/taps', label: 'Approvals', icon: ShieldCheck, capability: 'tap.read' },
    ],
  },
  {
    label: 'OPERATIONS',
    items: [
      { href: '/sessions', label: 'Collection sessions', icon: Sigma, capability: 'browser.control' },
      { href: '/crm-sync', label: 'CRM sync', icon: RefreshCcwDot, capability: 'crm.sync' },
      { href: '/workflows', label: 'Workflows', icon: Workflow, capability: 'ops.read' },
      { href: '/ops', label: 'Ops & Proxy', icon: Activity, capability: 'ops.read' },
    ],
  },
  {
    label: 'ADMIN',
    items: [
      { href: '/settings', label: 'Settings', icon: SettingsIcon, capability: 'org.read' },
      { href: '/admin', label: 'Admin', icon: LayoutGrid, capability: 'platform.admin' },
    ],
  },
];

/** The thumb-zone five on mobile: quick access to Home, Leads, Map, WhatsApp, and Inbox. */
const MOBILE_HREFS = ['/', '/leads', '/map', '/whatsapp', '/inbox'] as const;

const SIDEBAR_STORAGE_KEY = 'kalki-sidebar-collapsed';

function isActive(pathname: string, href: string): boolean {
  return href === '/' ? pathname === '/' : pathname.startsWith(href);
}

const ACTIVE_NAV =
  'bg-[linear-gradient(180deg,rgb(255_255_255/0.07),rgb(255_255_255/0.02)),var(--color-obsidian-800)] font-medium text-parchment shadow-[inset_2px_0_0_0_var(--color-silver-300),inset_0_1px_0_rgb(255_255_255/0.06),0_1px_2px_rgb(0_0_0/0.35)]';
const IDLE_NAV = 'text-muted hover:bg-obsidian-850 hover:text-parchment';
const FOCUS_RING =
  'focus-visible:outline-2 focus-visible:outline-silver-300 focus-visible:outline-offset-2';

function initialsFor(name: string, email: string): string {
  const source = (name.trim() || email.trim() || 'K').trim();
  const parts = source.split(/[\s@]+/).filter(Boolean);
  const first = parts[0]?.[0] ?? 'K';
  const second = parts[1]?.[0] ?? '';
  return `${first}${second}`.toUpperCase() || 'K';
}

export function AppShell({ children }: { children: React.ReactNode }) {
  const pathname = usePathname();
  const router = useRouter();
  const queryClient = useQueryClient();
  const { can } = usePermission();
  const { brand, isPlatformAdmin, impersonating, me, role, signOut } = useSession();
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [navOpen, setNavOpen] = useState(false);
  const [collapsed, setCollapsed] = useState(false);

  // Persisted rail preference. Read after mount so the first client render matches
  // the server HTML (expanded) and then settles to the stored choice.
  useEffect(() => {
    try {
      setCollapsed(window.localStorage.getItem(SIDEBAR_STORAGE_KEY) === '1');
    } catch {
      // Storage can be unavailable (private mode); the rail simply starts expanded.
    }
  }, []);

  const toggleCollapsed = () => {
    const next = !collapsed;
    setCollapsed(next);
    try {
      window.localStorage.setItem(SIDEBAR_STORAGE_KEY, next ? '1' : '0');
    } catch {
      // See above: persistence is best-effort, the toggle itself must not fail.
    }
  };

  // Effective role, derived exactly as providers.tsx derives it after its fix:
  // impersonation role first, then the tenant role, then the control_role fallback
  // for a platform admin who has no tenant role at all. Reading `me` directly as
  // well keeps the shell correct even if that providers fallback is absent.
  const currentPath = pathname ?? '/';
  const effectiveRole =
    impersonating?.role ?? role ?? me?.control_role ?? me?.role ?? null;
  const controlPlatformAdmin =
    me?.control_role === 'platform_admin' ||
    me?.role === 'platform_admin' ||
    role === 'platform_admin' ||
    isPlatformAdmin;
  // A platform admin outside client view sees every destination (navigation
  // visibility only — pages and the gateway still enforce capabilities). Inside
  // an impersonation child session the tenant role from the child session governs,
  // so normal capability filtering applies and Admin stays hidden.
  const showAllNav = controlPlatformAdmin && !impersonating;
  const canSeeAdmin = showAllNav;

  // On the platform plane there may be no tenant to subscribe to; the stream opens only with one.
  const { state } = useKalkiSse({ enabled: Boolean(me?.active_org_id) });

  const waiting = useQuery({
    queryKey: ['taps', 'staged-count'],
    queryFn: async () => {
      const page = await api.taps.list();
      return (page.items ?? []).filter((tap) => tap.status === 'staged').length;
    },
    refetchInterval: 30_000,
    enabled: (can('tap.read') || showAllNav) && Boolean(me?.active_org_id || impersonating),
  });

  const endSession = () => {
    // The gateway already denied the jti; drop tenant caches so nothing survives on the way out.
    queryClient.clear();
    router.replace('/login');
  };

  const visibleGroups = NAV_GROUPS.map((group) => ({
    label: group.label,
    items: group.items.filter((item) =>
      item.href === '/admin'
        ? canSeeAdmin
        : showAllNav || can(item.capability),
    ),
  })).filter((group) => group.items.length > 0);

  const allowedFlat = visibleGroups.flatMap((group) => group.items);
  const mobileItems = MOBILE_HREFS.map((href) => allowedFlat.find((item) => item.href === href)).filter(
    (item): item is NavItem => Boolean(item),
  );

  const activeMembership =
    me?.memberships?.find((membership) => membership.org_id === me.active_org_id) ?? null;
  const workspaceName =
    brand?.org_name ??
    impersonating?.org_name ??
    activeMembership?.org_name ??
    (showAllNav ? 'KALKI platform' : null);
  const workspaceOrg8 = me?.org8 ?? activeMembership?.org8 ?? null;
  const workspaceLabel = workspaceName ?? workspaceOrg8 ?? 'No workspace yet';
  const wordmark = brand?.wordmark ?? 'KALKI';
  const planeLabel = impersonating ? 'client view' : showAllNav ? 'platform' : 'tenant console';

  const userName = me?.display_name?.trim() || me?.email || 'Signed in';
  const userEmail = me?.email ?? '';
  const userRoleLabel = effectiveRole
    ? (roleLabels[effectiveRole] ?? effectiveRole)
    : showAllNav
      ? roleLabels.platform_admin
      : 'Signed out';
  const userInitials = initialsFor(userName, userEmail);
  const userTitle = `${userName}${userEmail ? ` · ${userEmail}` : ''} · ${userRoleLabel}`;

  const renderBrandMark = () => (
    <span
      aria-hidden
      className="grid size-8 shrink-0 place-items-center rounded-[var(--radius-sm)] border text-2xs font-semibold"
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
  );

  const renderCollapseToggle = () => (
    <button
      type="button"
      onClick={toggleCollapsed}
      aria-expanded={!collapsed}
      aria-label={collapsed ? 'Expand sidebar' : 'Collapse sidebar'}
      title={collapsed ? 'Expand sidebar' : 'Collapse sidebar'}
      className={clsx(
        'ux-press grid size-8 shrink-0 place-items-center rounded-[var(--radius-md)] border kk-hairline bg-obsidian-850 text-muted transition-colors hover:text-parchment',
        FOCUS_RING,
      )}
    >
      {collapsed ? (
        <PanelLeftOpen className="size-4" aria-hidden />
      ) : (
        <PanelLeftClose className="size-4" aria-hidden />
      )}
    </button>
  );

  const renderWorkspaceChip = () => (
    <div
      className="flex items-center gap-1.5 rounded-full border kk-hairline bg-obsidian-850 px-2.5 py-1"
      title={`${workspaceLabel}${workspaceOrg8 && workspaceOrg8 !== workspaceLabel ? ` · ${workspaceOrg8}` : ''}`}
    >
      <Building2 className="size-3.5 shrink-0 text-silver-300" aria-hidden />
      <span className="min-w-0 flex-1 truncate text-xs text-parchment-dim">{workspaceLabel}</span>
      {workspaceOrg8 && workspaceOrg8 !== workspaceLabel ? (
        <span className="kk-num shrink-0 text-2xs text-faint">{workspaceOrg8}</span>
      ) : null}
    </div>
  );

  const renderUserChip = (compact: boolean) => {
    if (compact) {
      return (
        <div title={userTitle} className="flex justify-center">
          <span
            aria-hidden
            className="grid size-8 shrink-0 place-items-center rounded-full border border-silver-500/40 bg-obsidian-800 text-2xs font-semibold text-silver-200"
          >
            {userInitials}
          </span>
          <span className="sr-only">{userTitle}</span>
        </div>
      );
    }
    return (
      <div className="flex items-center gap-2.5 px-1.5 py-1" title={userTitle}>
        <span
          aria-hidden
          className="grid size-8 shrink-0 place-items-center rounded-full border border-silver-500/40 bg-obsidian-800 text-2xs font-semibold text-silver-200"
        >
          {userInitials}
        </span>
        <span className="min-w-0 flex-1">
          <span className="block truncate text-sm text-parchment">{userName}</span>
          <span className="block truncate text-2xs text-faint">
            {userEmail ? `${userEmail} · ${userRoleLabel}` : userRoleLabel}
          </span>
        </span>
      </div>
    );
  };

  const renderSignOut = (compact: boolean) => {
    if (compact) {
      // The rail has no room for a labelled button; the session sign-out runs the
      // same POST /auth/logout the header ActionButton runs.
      return (
        <button
          type="button"
          onClick={() => {
            void signOut();
          }}
          aria-label="Sign out"
          title="Sign out"
          className={clsx(
            'ux-press grid size-8 shrink-0 place-items-center rounded-[var(--radius-md)] text-parchment-dim transition-colors hover:bg-obsidian-800 hover:text-parchment',
            FOCUS_RING,
          )}
        >
          <LogOut className="size-4" aria-hidden />
        </button>
      );
    }
    return (
      <ActionButton
        action="auth.signout"
        variant="ghost"
        size="sm"
        icon={<LogOut className="size-4" aria-hidden />}
        onDone={endSession}
        className={clsx('w-full [justify-content:flex-start]', FOCUS_RING)}
      />
    );
  };

  const renderGroups = ({
    rail,
    onNavigate,
  }: {
    rail: boolean;
    onNavigate?: () => void;
  }) => (
    <>
      {visibleGroups.map((group, groupIndex) => (
        <div key={group.label}>
          {rail ? (
            <>
              <p className="sr-only">{group.label}</p>
              {groupIndex > 0 ? (
                <div aria-hidden className="mx-3 mb-2 mt-1 h-px bg-[rgb(245_247_250/0.08)]" />
              ) : null}
            </>
          ) : (
            <p className="kk-label px-2.5 pb-1.5">{group.label}</p>
          )}
          <div className="space-y-0.5">
            {group.items.map((item) => {
              const active = isActive(currentPath, item.href);
              const badge = item.href === '/taps' ? (waiting.data ?? 0) : 0;
              return (
                <Link
                  key={item.href}
                  href={item.href}
                  onClick={onNavigate}
                  aria-current={active ? 'page' : undefined}
                  aria-label={
                    rail
                      ? badge > 0
                        ? `${item.label}, ${num(badge)} waiting`
                        : item.label
                      : undefined
                  }
                  title={rail ? item.label : undefined}
                  className={clsx(
                    'ux-press ux-lift relative flex items-center rounded-[var(--radius-md)] text-sm transition-colors',
                    FOCUS_RING,
                    rail ? 'justify-center px-0 py-2' : 'gap-2.5 px-2.5 py-[7px]',
                    active ? ACTIVE_NAV : IDLE_NAV,
                  )}
                >
                  <item.icon className="size-4 shrink-0" aria-hidden />
                  <span className={rail ? 'sr-only' : 'flex-1 truncate'}>{item.label}</span>
                  {badge > 0 && !rail ? (
                    <span className="kk-num rounded-full border border-gold-500/50 bg-gold-500/12 px-1.5 text-2xs text-gold-300">
                      {num(badge)}
                      <span className="sr-only"> waiting</span>
                    </span>
                  ) : null}
                  {badge > 0 && rail ? (
                    <span
                      aria-hidden
                      className="absolute right-1.5 top-1.5 size-1.5 rounded-full bg-gold-500 shadow-[0_0_6px_0_var(--color-gold-500)]"
                    />
                  ) : null}
                </Link>
              );
            })}
          </div>
        </div>
      ))}
    </>
  );

  return (
    <div className="flex min-h-dvh">
      <aside
        className={clsx(
          'sticky top-0 hidden h-dvh shrink-0 flex-col overflow-hidden border-r kk-hairline bg-[linear-gradient(180deg,var(--color-obsidian-900),var(--color-obsidian-950))] transition-[width] duration-[var(--dur-3)] ease-[var(--ease-kalki)] lg:flex',
          collapsed ? 'w-[4.5rem]' : 'w-[16rem]',
        )}
      >
        {collapsed ? (
          <div className="flex flex-col items-center gap-2.5 border-b kk-hairline px-2 py-3.5">
            {renderBrandMark()}
            <span
              aria-hidden
              title={`${workspaceLabel}${workspaceOrg8 ? ` · ${workspaceOrg8}` : ''}`}
              className="grid size-8 place-items-center rounded-full border kk-hairline bg-obsidian-850 text-silver-300"
            >
              <Building2 className="size-3.5" />
            </span>
            <span className="sr-only">
              {wordmark} · {workspaceLabel}
              {workspaceOrg8 ? ` · ${workspaceOrg8}` : ''}
            </span>
            {renderCollapseToggle()}
          </div>
        ) : (
          <div className="border-b kk-hairline px-4 py-3.5">
            <div className="flex items-center gap-2.5">
              {renderBrandMark()}
              <div className="min-w-0 flex-1">
                <p className="truncate font-display text-sm font-semibold tracking-[0.18em] text-parchment">
                  {wordmark}
                </p>
                <p className="kk-label">{planeLabel}</p>
              </div>
              {renderCollapseToggle()}
            </div>
            <div className="mt-3">{renderWorkspaceChip()}</div>
          </div>
        )}

        <nav
          aria-label="Workspace"
          className="min-h-0 flex-1 space-y-5 overflow-y-auto overflow-x-hidden px-2 py-3"
        >
          {renderGroups({ rail: collapsed })}
        </nav>

        <div className="border-t kk-hairline p-2">
          {!collapsed ? (
            <p className="px-2.5 pb-2 pt-1 text-2xs leading-relaxed text-faint">
              Nothing in this console sends, publishes or spends without your approval on the
              Approvals screen.
            </p>
          ) : null}
          <div className={collapsed ? 'flex flex-col items-center gap-2' : 'space-y-2'}>
            <LiveState
              state={state}
              compact={collapsed}
              className={collapsed ? 'justify-center px-0' : 'px-2.5'}
            />
            {renderUserChip(collapsed)}
            {renderSignOut(collapsed)}
          </div>
        </div>
      </aside>

      <div className="flex min-w-0 flex-1 flex-col">
        <ImpersonationBanner />

        <header className="ux-safe-top sticky top-0 z-20 flex flex-wrap items-center gap-2 border-b kk-hairline bg-obsidian-900/75 px-3 py-2 backdrop-blur-xl sm:gap-3 sm:px-4 sm:py-2.5">
          <button
            type="button"
            className={clsx(
              'ux-tap ux-press inline-flex min-h-9 min-w-9 items-center justify-center rounded-[var(--radius-md)] border kk-hairline bg-obsidian-850 p-2 text-muted transition-colors hover:text-parchment lg:hidden',
              FOCUS_RING,
            )}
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
            className={clsx(
              'ux-tap ux-press ml-auto flex items-center gap-2 rounded-[var(--radius-md)] border kk-hairline bg-obsidian-850 px-2.5 py-1.5 text-sm text-muted transition-colors hover:border-obsidian-600 hover:text-parchment',
              FOCUS_RING,
            )}
            title="Command palette (Ctrl+K or ⌘K)"
            aria-keyshortcuts="Control+K Meta+K"
          >
            <Command className="size-3.5" aria-hidden />
            <span className="hidden sm:inline">Search or run</span>
            <kbd className="kk-num hidden rounded border border-obsidian-600 bg-obsidian-950 px-1 text-2xs text-faint sm:inline">
              Ctrl K
            </kbd>
          </button>

          <NotificationBell />

          <LiveState state={state} className="lg:hidden" />

          <ActionButton
            action="auth.signout"
            variant="ghost"
            size="sm"
            iconOnlyOnMobile
            icon={<LogOut className="size-4" aria-hidden />}
            onDone={endSession}
            className="lg:hidden"
          />
        </header>

        <main id="kalki-main" className="min-w-0 flex-1 px-4 py-5 pb-24 lg:px-6 lg:pb-6">
          <div key={currentPath} className="ux-view-enter">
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
            className="ux-nav-drawer fixed inset-y-0 left-0 z-50 flex w-72 max-w-[85vw] flex-col overflow-hidden border-r kk-hairline bg-[linear-gradient(180deg,var(--color-obsidian-900),var(--color-obsidian-950))] shadow-[var(--shadow-pop)] lg:hidden"
          >
            <div className="flex items-center justify-between border-b kk-hairline px-4 py-3.5">
              <div className="flex min-w-0 items-center gap-2.5">
                {renderBrandMark()}
                <div className="min-w-0">
                  <Dialog.Title className="truncate font-display text-sm font-semibold tracking-[0.18em] text-parchment">
                    {wordmark}
                    <span className="sr-only"> navigation</span>
                  </Dialog.Title>
                  <p className="kk-label truncate">{planeLabel}</p>
                </div>
              </div>
              <Dialog.Close asChild>
                <button
                  type="button"
                  aria-label="Close navigation"
                  className={clsx(
                    'ux-tap -mr-1 inline-flex min-h-9 min-w-9 items-center justify-center rounded-[var(--radius-sm)] text-muted transition-colors hover:bg-obsidian-850 hover:text-parchment',
                    FOCUS_RING,
                  )}
                >
                  <X className="size-4" aria-hidden />
                </button>
              </Dialog.Close>
            </div>

            <div className="px-3 pt-3">{renderWorkspaceChip()}</div>

            <nav
              aria-label="Mobile navigation"
              className="min-h-0 flex-1 space-y-5 overflow-y-auto overflow-x-hidden px-2 py-3"
            >
              {renderGroups({ rail: false, onNavigate: () => setNavOpen(false) })}
            </nav>

            <div className="space-y-2 border-t kk-hairline p-2 pb-[max(0.5rem,env(safe-area-inset-bottom))]">
              {renderUserChip(false)}
              {renderSignOut(false)}
            </div>
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>

      {/* Thumb-zone tab bar: only rendered for phones/tablets. */}
      {mobileItems.length > 0 ? (
        <nav aria-label="Primary" className="ux-bottom-nav lg:hidden">
          {mobileItems.map((item) => {
            const active = isActive(currentPath, item.href);
            return (
              <Link
                key={item.href}
                href={item.href}
                aria-current={active ? 'page' : undefined}
                title={item.label}
                className={clsx('ux-bottom-link ux-press', FOCUS_RING)}
              >
                <item.icon className="size-5" aria-hidden />
                <span className="max-w-full truncate px-0.5">
                  {item.short ?? item.label.split(' ')[0]}
                </span>
              </Link>
            );
          })}
        </nav>
      ) : null}

      <CommandPalette open={paletteOpen} onOpenChange={setPaletteOpen} />
    </div>
  );
}

function LiveState({
  state,
  compact = false,
  className,
}: {
  state: ReturnType<typeof useKalkiSse>['state'];
  compact?: boolean;
  className?: string;
}) {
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
      className={clsx('flex items-center gap-1.5 text-2xs text-muted', className)}
      title={`Live events over GET /stream: ${state}`}
    >
      <span
        aria-hidden
        className={clsx('size-1.5 shrink-0 rounded-full', state === 'open' && 'animate-[var(--animate-breathe)]')}
        style={{ background: copy.color, boxShadow: `0 0 8px -1px ${copy.color}` }}
      />
      {compact ? <span className="sr-only">{copy.label}</span> : copy.label}
    </p>
  );
}
