import { createContext } from 'react';
import type { AuthMe, Impersonation, OrgBrand, Role } from '../types/api';

export interface SessionValue {
  me: AuthMe | null;
  loading: boolean;
  /** Role that governs the current tenant view: the impersonation child role while in client view. */
  role: Role | null;
  isPlatformAdmin: boolean;
  impersonating: Impersonation | null;
  brand: OrgBrand | null;
  /** Reload after login, org switch or impersonation change. */
  reload: () => void;
  signOut: () => Promise<void>;
  applyMe: (me: AuthMe) => void;
}

export const SessionContext = createContext<SessionValue | null>(null);
