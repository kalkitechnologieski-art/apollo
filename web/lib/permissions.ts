import type { Role } from '../types/api';

/**
 * Every control in the button matrix declares one of these. The rule is: if the UI shows a
 * control, the API must accept it for the same role — hiding and 403 are one decision table,
 * read from here on both sides of the render.
 */
export type Capability =
  | 'session.read'
  | 'session.revoke'
  | 'lead.read'
  | 'lead.write'
  | 'lead.verify'
  | 'lead.export'
  | 'enrich.run'
  | 'signal.read'
  | 'signal.write'
  | 'signal.poll'
  | 'map.read'
  | 'competitor.write'
  | 'list.write'
  | 'browser.control'
  | 'crm.sync'
  | 'tap.read'
  | 'tap.stage'
  | 'tap.approve'
  | 'org.read'
  | 'org.settings.write'
  | 'org.brand.write'
  | 'org.member.write'
  | 'org.credential.write'
  | 'ops.read'
  | 'ops.control'
  | 'platform.admin';

const READ_ALL: Capability[] = [
  'session.read',
  'lead.read',
  'signal.read',
  'map.read',
  'tap.read',
  'org.read',
  'ops.read',
];

const GRANTS: Record<Role, ReadonlySet<Capability>> = {
  viewer: new Set<Capability>([...READ_ALL, 'lead.export']),
  operator: new Set<Capability>([
    ...READ_ALL,
    'session.revoke',
    'lead.write',
    'lead.verify',
    'lead.export',
    'enrich.run',
    'signal.write',
    'signal.poll',
    'competitor.write',
    'list.write',
    'browser.control',
    'crm.sync',
    'tap.stage',
  ]),
  founder: new Set<Capability>([
    ...READ_ALL,
    'session.revoke',
    'lead.write',
    'lead.verify',
    'lead.export',
    'enrich.run',
    'signal.write',
    'signal.poll',
    'competitor.write',
    'list.write',
    'browser.control',
    'crm.sync',
    'tap.stage',
    'tap.approve',
    'org.settings.write',
    'org.brand.write',
    'org.member.write',
    'org.credential.write',
    'ops.control',
  ]),
  // §3: platform_admin is a role in kalki_control, not a bypass. Tenant authority only exists
  // inside an impersonation child session, which carries its own role claim.
  platform_admin: new Set<Capability>(['session.read', 'session.revoke', 'ops.read', 'platform.admin']),
};

export function can(role: Role | null | undefined, capability: Capability): boolean {
  if (!role) return false;
  return GRANTS[role].has(capability);
}

/** Sentence used by the disabled-state tooltip so a missing control is explained, not magic. */
export function deniedBecause(role: Role | null | undefined, capability: Capability): string {
  if (!role) return 'Sign in to use this.';
  if (can(role, capability)) return '';
  if (role === 'viewer') return 'Viewers can read the workspace but not change it. Ask an owner for an operator seat.';
  if (role === 'operator') return `Operators cannot change ${capability.split('.')[0]} settings. An owner can.`;
  return 'Platform admins act inside a client workspace. Open client view first.';
}

export const WRITE_CAPABILITIES: ReadonlySet<Capability> = new Set<Capability>(
  Object.values(GRANTS)
    .flatMap((set) => [...set])
    .filter((c) => !READ_ALL.includes(c)),
);

export function isWrite(capability: Capability): boolean {
  return WRITE_CAPABILITIES.has(capability);
}
