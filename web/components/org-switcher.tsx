import { Building2, Check, ChevronsUpDown } from 'lucide-react';
import { pushToast } from '../lib/toast';
import { ApiError } from '../lib/api';
import { useOrg } from '../hooks/use-org';
import { useSession } from '../hooks/use-permission';
import { Button } from './ui/button';
import { PopoverPanel } from './ui/popover';
import { roleLabels } from '../lib/tokens';

export function OrgSwitcher() {
  const { memberships, active, switchTo } = useOrg();
  const { me, isPlatformAdmin } = useSession();

  return (
    <PopoverPanel
      panelClassName="w-72"
      trigger={
        <Button variant="ghost" size="sm" className="max-w-[9.5rem] justify-between gap-2 sm:max-w-[15rem]" aria-label="Switch organisation">
          <span className="flex min-w-0 items-center gap-2">
            <span
              aria-hidden
              className="grid size-5 shrink-0 place-items-center rounded-[var(--radius-sm)] border border-obsidian-600 text-2xs"
              style={active ? { borderColor: 'var(--color-silver-400)' } : undefined}
            >
              {active?.org8?.slice(0, 2).toUpperCase() ?? <Building2 className="size-3" />}
            </span>
            <span className="truncate text-sm">{active?.org_name ?? (isPlatformAdmin ? 'KALKI platform' : 'No workspace yet')}</span>
          </span>
          <ChevronsUpDown className="size-3.5 shrink-0 text-faint" aria-hidden />
        </Button>
      }
    >
      <p className="kk-label px-1.5 pb-1.5">Your organisations</p>
      {memberships.length === 0 ? (
        <p className="px-1.5 py-2 text-xs text-muted">
          {isPlatformAdmin
            ? 'You are on the platform plane. Open a client view from the tenants screen to work inside a workspace.'
            : 'No one has added you to an organisation yet. Request access and a KALKI administrator will review it.'}
        </p>
      ) : (
        <ul className="space-y-0.5">
          {memberships.map((membership) => {
            const isActive = membership.org_id === me?.active_org_id;
            return (
              <li key={membership.org_id}>
                <button
                  type="button"
                  disabled={isActive}
                  onClick={() => {
                    void switchTo(membership.org_id).catch((error: unknown) => {
                      pushToast({
                        id: `switch-${membership.org_id}`,
                        tone: 'bad',
                        title: 'Could not open that workspace',
                        body: error instanceof ApiError ? error.plain : 'The gateway refused the switch.',
                      });
                    });
                  }}
                  className={
                    isActive
                      ? 'ux-tap flex w-full items-center justify-between gap-2 rounded-[var(--radius-sm)] bg-obsidian-800 px-2 py-1.5 text-left shadow-[inset_0_0_0_1px_rgb(205_212_223/0.08)]'
                      : 'ux-tap flex w-full items-center justify-between gap-2 rounded-[var(--radius-sm)] px-2 py-1.5 text-left hover:bg-obsidian-800'
                  }
                >
                  <span className="min-w-0">
                    <span className="block truncate text-sm text-parchment">{membership.org_name}</span>
                    <span className="kk-num block text-2xs text-faint">
                      {membership.org8} · {roleLabels[membership.role as keyof typeof roleLabels] ?? membership.role}
                    </span>
                  </span>
                  {isActive ? <Check className="size-3.5 shrink-0 text-silver-300" aria-hidden /> : null}
                </button>
              </li>
            );
          })}
        </ul>
      )}
    </PopoverPanel>
  );
}
