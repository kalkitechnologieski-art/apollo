import { ShieldAlert } from 'lucide-react';
import { useSession } from '../hooks/use-permission';
import { ActionButton } from './action-button';

/**
 * Not dismissible by design: there is no close control, the banner is inside the console shell
 * rather than a portal, and it re-renders from the session — the only way it goes away is the
 * server dropping the impersonation child session, which is what "Exit client view" asks for.
 */
export function ImpersonationBanner() {
  const { impersonating } = useSession();
  if (!impersonating) return null;

  return (
    <div
      role="region"
      aria-label="You are viewing a client workspace"
      className="sticky top-0 z-30 flex flex-wrap items-center gap-x-3 gap-y-1.5 border-b-2 border-gold-500 bg-gold-500/15 px-4 py-2 backdrop-blur-sm"
    >
      <ShieldAlert className="size-4 shrink-0 text-gold-300" aria-hidden />
      <p className="text-sm font-medium text-parchment">
        Client view active — you are inside{' '}
        <span className="text-gold-300">{impersonating.org_name}</span> as a KALKI platform admin.
      </p>
      <p className="text-2xs text-parchment-dim">
        Every write here is recorded against your account and the request id is shared with the client's audit
        trail.
      </p>
      <div className="ml-auto flex items-center gap-2">
        <span className="kk-num hidden text-2xs text-muted sm:inline">
          since {new Date(impersonating.started_at).toLocaleTimeString('en-GB', { hour12: false })}
        </span>
        <ActionButton
          action="platform.exitImpersonation"
          params={{ id: impersonating.org_id }}
          variant="primary"
          invalidate={[['auth', 'me'], ['leads'], ['taps'], ['org']]}
        />
      </div>
    </div>
  );
}
