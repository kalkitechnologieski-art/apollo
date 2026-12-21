import { useContext } from 'react';
import { SessionContext } from '../lib/session-context';
import { can, deniedBecause, type Capability } from '../lib/permissions';

export function useSession() {
  const value = useContext(SessionContext);
  if (!value) throw new Error('SessionContext is missing — render inside <AppProviders>.');
  return value;
}

/**
 * The single gate for every control. A `false` here must correspond to a 403 at the gateway;
 * the table lives in lib/permissions.ts and tests/permissions.test.tsx holds them together.
 */
export function usePermission() {
  const { role, impersonating, isPlatformAdmin } = useSession();
  const effective = impersonating?.role ?? role;

  return {
    role: effective,
    isPlatformAdmin,
    can: (capability: Capability) => {
      if (impersonating && capability === 'platform.admin') return false;
      return can(effective, capability);
    },
    reason: (capability: Capability) => deniedBecause(effective, capability),
  };
}

export function useRequire(capability: Capability): boolean {
  return usePermission().can(capability);
}
