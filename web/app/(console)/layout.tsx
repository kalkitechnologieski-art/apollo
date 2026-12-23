'use client';

import Link from 'next/link';
import { usePathname, useRouter } from 'next/navigation';
import { useEffect } from 'react';
import { useSession } from '../../hooks/use-permission';
import { AppShell } from '../../components/app-shell';
import { EmptyState } from '../../components/empty-state';
import { CardSkeleton } from '../../components/ui/skeleton';

export default function ConsoleLayout({ children }: { children: React.ReactNode }) {
  const { me, loading } = useSession();
  const router = useRouter();
  const pathname = usePathname();

  useEffect(() => {
    if (!loading && !me) {
      router.replace(`/login?next=${encodeURIComponent(pathname ?? '/')}`);
    }
  }, [loading, me, pathname, router]);

  if (loading || !me) {
    return (
      <div id="kalki-main" className="mx-auto max-w-3xl space-y-3 p-6">
        <p className="kk-label">Opening your workspace</p>
        <CardSkeleton lines={5} />
        <CardSkeleton lines={3} />
      </div>
    );
  }

  // A platform admin may own no tenant at all: /admin is the control plane and must stay reachable.
  const platformOnly = me.role === 'platform_admin' && (pathname ?? '').startsWith('/admin');
  if (!me.active_org_id && !me.impersonation && !platformOnly) {
    return (
      <div id="kalki-main" className="mx-auto max-w-xl p-6">
        <EmptyState
          title="No organisation is attached to this account yet"
          nextStep="Request a workspace, or wait for the invite from your KALKI administrator to land in your inbox. Once a seat exists, this screen becomes your console."
          action={
            <>
              <Link
                href="/request-access"
                className="ux-tap ux-press inline-flex items-center rounded-[var(--radius-md)] bg-gold-500 px-3 py-1.5 text-sm text-obsidian-950 hover:bg-gold-400"
              >
                Request access
              </Link>
              <Link
                href="/verify"
                className="ux-tap inline-flex items-center text-sm text-muted underline underline-offset-2 hover:text-parchment"
              >
                Check a pending invite
              </Link>
            </>
          }
        />
      </div>
    );
  }

  return <AppShell>{children}</AppShell>;
}
