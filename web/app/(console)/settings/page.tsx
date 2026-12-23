'use client';

import { useEffect, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { KeyRound, Palette, Settings2, UserPlus, Users } from 'lucide-react';
import type { CredentialMeta, InviteRow, OrgBrand, OrgSettings, Role } from '../../../types/api';
import { api } from '../../../lib/api';
import { ago, dayMonth, isoFromEpoch } from '../../../lib/format';
import { roleLabels } from '../../../lib/tokens';
import { usePermission } from '../../../hooks/use-permission';
import { useBrandQuery } from '../../../hooks/use-org';
import { ActionButton } from '../../../components/action-button';
import { PageHeader, Panel } from '../../../components/page-header';
import { EmptyState } from '../../../components/empty-state';
import { StatusPill, type PillTone } from '../../../components/status-pill';
import { Button } from '../../../components/ui/button';
import { Field, Select, TextInput } from '../../../components/ui/field';
import { Modal } from '../../../components/ui/dialog';
import { SegmentedTabs, TabsContent } from '../../../components/ui/tabs';
import { CardSkeleton } from '../../../components/ui/skeleton';

const INVITE_ROLES: Exclude<Role, 'platform_admin'>[] = ['founder', 'operator', 'viewer'];

export default function SettingsPage() {
  const { can, role } = usePermission();

  const settings = useQuery({ queryKey: ['org', 'settings'], queryFn: () => api.org.settings() });
  const brand = useBrandQuery(true);
  const members = useQuery({ queryKey: ['org', 'members'], queryFn: () => api.org.members() });
  const invites = useQuery({ queryKey: ['org', 'invites'], queryFn: () => api.org.invites() });
  const credentials = useQuery({ queryKey: ['org', 'credentials'], queryFn: () => api.org.credentials() });

  const [settingsDraft, setSettingsDraft] = useState<OrgSettings | null>(null);
  const [brandDraft, setBrandDraft] = useState<OrgBrand | null>(null);
  const [inviteOpen, setInviteOpen] = useState(false);
  const [inviteEmail, setInviteEmail] = useState('');
  const [inviteRole, setInviteRole] = useState<Exclude<Role, 'platform_admin'>>('operator');
  const [tab, setTab] = useState('workspace');
  const [rotating, setRotating] = useState<CredentialMeta | null>(null);
  const [credentialValue, setCredentialValue] = useState('');

  useEffect(() => {
    if (settings.data) setSettingsDraft(settings.data);
  }, [settings.data]);

  useEffect(() => {
    if (brand.data) setBrandDraft(brand.data);
  }, [brand.data]);

  const canWriteSettings = can('org.settings.write');
  const canWriteBrand = can('org.brand.write');

  return (
    <div className="ux-stagger space-y-4">
      <PageHeader
        title="Settings"
        blurb="Workspace limits, brand, people and stored credentials. Everything here applies to every seat in the organisation, so changes are logged against you."
        meta={<span className="kk-num text-2xs text-muted">you are signed in as {role ? roleLabels[role] : 'no tenant role'}</span>}
      />

      <SegmentedTabs
        items={[
          { value: 'workspace', label: 'Workspace', icon: <Settings2 className="size-3.5" aria-hidden /> },
          { value: 'people', label: 'People', icon: <Users className="size-3.5" aria-hidden /> },
          { value: 'credentials', label: 'Credentials', icon: <KeyRound className="size-3.5" aria-hidden /> },
        ]}
        value={tab}
        onValueChange={setTab}
        label="Settings sections"
      >
        <TabsContent value="workspace" className="ux-view-enter space-y-4 pt-4">
      <Panel title="Send window and caps" hint="Times are in the workspace timezone. Caps apply per day and per lane.">
        {settings.isError ? (
          <PanelError what="Settings" onRetry={() => void settings.refetch()} />
        ) : settings.isPending || !settingsDraft ? (
          <CardSkeleton lines={4} />
        ) : (
          <div className="space-y-3">
            <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
              <Field label="Timezone" hint="IANA name, e.g. Asia/Kolkata.">
                {(id) => (
                  <TextInput
                    id={id}
                    value={settingsDraft.timezone}
                    disabled={!canWriteSettings}
                    onChange={(event) => setSettingsDraft({ ...settingsDraft, timezone: event.target.value })}
                  />
                )}
              </Field>
              <Field label="Send window opens">
                {(id) => (
                  <TextInput
                    id={id}
                    type="time"
                    value={settingsDraft.send_window_start}
                    disabled={!canWriteSettings}
                    onChange={(event) => setSettingsDraft({ ...settingsDraft, send_window_start: event.target.value })}
                  />
                )}
              </Field>
              <Field label="Send window closes">
                {(id) => (
                  <TextInput
                    id={id}
                    type="time"
                    value={settingsDraft.send_window_end}
                    disabled={!canWriteSettings}
                    onChange={(event) => setSettingsDraft({ ...settingsDraft, send_window_end: event.target.value })}
                  />
                )}
              </Field>
              <Field label="Cold email cap / day">
                {(id) => (
                  <TextInput
                    id={id}
                    type="number"
                    min={0}
                    value={settingsDraft.cold_email_cap_per_day}
                    disabled={!canWriteSettings}
                    onChange={(event) =>
                      setSettingsDraft({ ...settingsDraft, cold_email_cap_per_day: Number(event.target.value) })
                    }
                  />
                )}
              </Field>
              <Field label="WhatsApp cap / day">
                {(id) => (
                  <TextInput
                    id={id}
                    type="number"
                    min={0}
                    value={settingsDraft.whatsapp_cap_per_day}
                    disabled={!canWriteSettings}
                    onChange={(event) =>
                      setSettingsDraft({ ...settingsDraft, whatsapp_cap_per_day: Number(event.target.value) })
                    }
                  />
                )}
              </Field>
              <Field label="WhatsApp cap / hour">
                {(id) => (
                  <TextInput
                    id={id}
                    type="number"
                    min={0}
                    value={settingsDraft.whatsapp_cap_per_hour}
                    disabled={!canWriteSettings}
                    onChange={(event) =>
                      setSettingsDraft({ ...settingsDraft, whatsapp_cap_per_hour: Number(event.target.value) })
                    }
                  />
                )}
              </Field>
              <Field label="WhatsApp minimum spacing (minutes)">
                {(id) => (
                  <TextInput
                    id={id}
                    type="number"
                    min={0}
                    value={settingsDraft.whatsapp_min_spacing_minutes}
                    disabled={!canWriteSettings}
                    onChange={(event) =>
                      setSettingsDraft({
                        ...settingsDraft,
                        whatsapp_min_spacing_minutes: Number(event.target.value),
                      })
                    }
                  />
                )}
              </Field>
              <Field label="Competitor visibility" hint="Controls whether watched rivals appear in the lead grid.">
                {(id) => (
                  <Select
                    id={id}
                    value={settingsDraft.competitor_visibility}
                    disabled={!canWriteSettings}
                    onChange={(event) =>
                      setSettingsDraft({
                        ...settingsDraft,
                        competitor_visibility: event.target.value as OrgSettings['competitor_visibility'],
                      })
                    }
                  >
                    <option value="RIVAL_BLACKLIST">Hide competitors from leads</option>
                    <option value="hidden">Show everyone</option>
                  </Select>
                )}
              </Field>
            </div>
            <div className="flex flex-wrap items-center justify-between gap-2 border-t kk-hairline pt-3">
              <p className="text-2xs text-muted">
                {settingsDraft.updated_at ? `Last changed ${ago(settingsDraft.updated_at)}.` : 'Not changed since the workspace was created.'}{' '}
                Only an owner can change these.
              </p>
              <ActionButton
                action="org.saveSettings"
                variant="primary"
                body={settingsBody(settingsDraft)}
                invalidate={[['org']]}
              />
            </div>
          </div>
        )}
      </Panel>

      <Panel title="Brand" hint="What this console shows in the header, the sign-in screen and outbound footer.">
        {brand.isError ? (
          <PanelError what="Brand" onRetry={() => void brand.refetch()} />
        ) : brand.isPending || !brandDraft ? (
          <CardSkeleton lines={3} />
        ) : (
          <div className="space-y-3">
            <div className="grid gap-3 sm:grid-cols-2">
              <Field label="Organisation name">
                {(id) => (
                  <TextInput
                    id={id}
                    value={brandDraft.org_name}
                    disabled={!canWriteBrand}
                    onChange={(event) => setBrandDraft({ ...brandDraft, org_name: event.target.value })}
                  />
                )}
              </Field>
              <Field label="Support email" hint="Where replies go when a client answers a send.">
                {(id) => (
                  <TextInput
                    id={id}
                    type="email"
                    value={brandDraft.support_email}
                    disabled={!canWriteBrand}
                    onChange={(event) => setBrandDraft({ ...brandDraft, support_email: event.target.value })}
                  />
                )}
              </Field>
              <Field label="Wordmark" hint="Short label beside the logo. Leave empty to use the name.">
                {(id) => (
                  <TextInput
                    id={id}
                    value={brandDraft.wordmark ?? ''}
                    disabled={!canWriteBrand}
                    onChange={(event) => setBrandDraft({ ...brandDraft, wordmark: event.target.value })}
                  />
                )}
              </Field>
              <Field label="Accent">
                {(id) => (
                  <div className="flex items-center gap-2">
                    <span
                      aria-hidden
                      className="size-9 shrink-0 rounded-[var(--radius-md)] border kk-hairline"
                      style={{ background: brandDraft.accent }}
                    />
                    <TextInput
                      id={id}
                      value={brandDraft.accent}
                      disabled={!canWriteBrand}
                      placeholder="#C9A227"
                      onChange={(event) => setBrandDraft({ ...brandDraft, accent: event.target.value })}
                    />
                  </div>
                )}
              </Field>
            </div>
            <div className="flex items-center gap-3">
              {brandDraft.logo_data_url ? (
                // eslint-disable-next-line @next/next/no-img-element
                <img
                  src={brandDraft.logo_data_url}
                  alt="Current organisation logo"
                  className="size-10 shrink-0 rounded-[var(--radius-sm)] border kk-hairline bg-obsidian-950 object-contain"
                />
              ) : (
                <span className="grid size-10 shrink-0 place-items-center rounded-[var(--radius-sm)] border kk-hairline bg-obsidian-950 text-2xs text-faint">
                  none
                </span>
              )}
              <p className="text-2xs text-muted">
                The logo is uploaded by your KALKI administrator. Saving the brand keeps the current mark.
              </p>
            </div>
            <div className="flex flex-wrap items-center justify-between gap-2 border-t kk-hairline pt-3">
              <p className="flex items-center gap-1.5 text-2xs text-muted">
                <Palette className="size-3.5" aria-hidden /> The console picks the change up on its next load.
              </p>
              <ActionButton
                action="org.saveBrand"
                variant="primary"
                body={brandBody(brandDraft)}
                invalidate={[['org']]}
              />
            </div>
          </div>
        )}
      </Panel>

        </TabsContent>

        <TabsContent value="people" className="ux-view-enter space-y-4 pt-4">
      <Panel
        title="Members"
        hint="Seats in this organisation. Roles decide what a person can change; the gateway enforces the same table."
        right={
          <ActionButton
            action="org.membersRefresh"
            variant="quiet"
            size="xs"
            invalidate={[['org', 'members']]}
          />
        }
      >
        {members.isError ? (
          <PanelError what="Members" onRetry={() => void members.refetch()} />
        ) : members.isPending ? (
          <CardSkeleton lines={3} />
        ) : (members.data?.items ?? []).length === 0 ? (
          <EmptyState
            size="sm"
            title="No seat is filled yet"
            nextStep="Invite a teammate below. The invite appears here the moment the address accepts it."
          />
        ) : (
          <ul className="divide-y divide-[var(--color-obsidian-800)]">
            {(members.data?.items ?? []).map((member) => (
              <li key={member.user_id} className="flex flex-wrap items-center gap-x-3 gap-y-1.5 py-2.5 first:pt-0 last:pb-0">
                <div className="min-w-0 flex-1">
                  <p className="truncate text-sm text-parchment">
                    {member.display_name} <span className="text-muted">· {member.email}</span>
                  </p>
                  <p className="kk-num text-2xs text-muted">
                    {roleLabels[member.role]} · last seen {ago(member.last_seen_at)}
                  </p>
                </div>
                {member.mfa_enrolled ? (
                  <StatusPill label="Two-step on" tone="good" />
                ) : (
                  <StatusPill label="No two-step" tone="warn" />
                )}
                <StatusPill value={member.membership_status} />
              </li>
            ))}
          </ul>
        )}
      </Panel>

      <Panel
        title="Invites"
        hint="Open invitations. An invite expires on its own and can be re-sent after that."
        right={
          can('org.member.write') ? (
            <Button size="xs" variant="quiet" icon={<UserPlus className="size-3.5" aria-hidden />} onClick={() => setInviteOpen(true)}>
              Invite
            </Button>
          ) : null
        }
      >
        {invites.isError ? (
          <PanelError what="Invites" onRetry={() => void invites.refetch()} />
        ) : invites.isPending ? (
          <CardSkeleton lines={2} />
        ) : (invites.data?.items ?? []).length === 0 ? (
          <EmptyState
            size="sm"
            title="No invite is open"
            nextStep="Everyone with a seat is listed above. Invite someone new when you need another pair of hands."
            action={
              can('org.member.write') ? (
                <Button size="xs" onClick={() => setInviteOpen(true)}>
                  Invite a teammate
                </Button>
              ) : null
            }
          />
        ) : (
          <ul className="divide-y divide-[var(--color-obsidian-800)]">
            {(invites.data?.items ?? []).map((invite) => (
              <li key={invite.invite_id} className="flex flex-wrap items-center gap-x-3 gap-y-1 py-2.5 first:pt-0 last:pb-0">
                <span className="min-w-0 flex-1 truncate text-sm text-parchment">{invite.email}</span>
                <span className="text-2xs text-muted">{roleLabels[invite.role]}</span>
                <StatusPill label={inviteLabel(invite)} tone={inviteTone(invite)} />
                <span className="kk-num text-2xs text-muted">expires {dayMonth(isoFromEpoch(invite.expires_at))}</span>
              </li>
            ))}
          </ul>
        )}
      </Panel>

        </TabsContent>

        <TabsContent value="credentials" className="ux-view-enter space-y-4 pt-4">
      <Panel
        title="Integration credentials"
        hint="Metadata only. A stored secret can be confirmed, rotated or removed, but never read back."
      >
        {credentials.isError ? (
          <PanelError what="Credentials" onRetry={() => void credentials.refetch()} />
        ) : credentials.isPending ? (
          <CardSkeleton lines={2} />
        ) : (credentials.data?.items ?? []).length === 0 ? (
          <EmptyState
            size="sm"
            icon={<KeyRound className="size-5" aria-hidden />}
            title="No credential is stored"
            nextStep="Your KALKI administrator sets provider credentials when a collector lane needs them. Nothing is collected through a lane that has none."
          />
        ) : (
          <ul className="divide-y divide-[var(--color-obsidian-800)]">
            {(credentials.data?.items ?? []).map((credential) => (
              <li key={credential.provider} className="flex flex-wrap items-center gap-x-3 gap-y-1 py-2.5 first:pt-0 last:pb-0">
                <div className="min-w-0 flex-1">
                  <p className="text-sm text-parchment">{credential.provider}</p>
                  <p className="kk-num text-2xs text-muted">
                    v{credential.version} · updated {ago(credential.updated_at)} · checked{' '}
                    {ago(credential.last_checked_at)}
                  </p>
                </div>
                <StatusPill
                  label={credential.set ? checkLabel(credential.last_check_result) : 'Not set'}
                  tone={credential.set ? checkTone(credential.last_check_result) : 'warn'}
                />
                <div className="flex items-center gap-1.5">
                  <Button
                    size="xs"
                    variant="quiet"
                    disabled={!can('org.credential.write')}
                    onClick={() => {
                      setCredentialValue('');
                      setRotating(credential);
                    }}
                  >
                    Rotate
                  </Button>
                  <ActionButton
                    action="org.deleteCredential"
                    size="xs"
                    variant="danger"
                    body={{ provider: credential.provider }}
                    invalidate={[['org', 'credentials']]}
                  />
                </div>
              </li>
            ))}
          </ul>
        )}
      </Panel>
        </TabsContent>
      </SegmentedTabs>

      <Modal
        open={rotating !== null}
        onOpenChange={(next) => {
          if (!next) {
            setRotating(null);
            setCredentialValue('');
          }
        }}
        title={rotating ? `Rotate ${rotating.provider} credential` : 'Rotate credential'}
        description="The new value replaces the stored one and is never shown again. Collection keeps using the old value until you save."
        footer={
          <>
            <Button variant="ghost" onClick={() => setRotating(null)}>
              Not now
            </Button>
            <ActionButton
              action="org.saveCredential"
              variant="primary"
              body={{ provider: rotating?.provider, value: credentialValue }}
              blocked={!credentialValue.trim() ? 'Paste the new secret first.' : null}
              invalidate={[['org', 'credentials']]}
              onDone={() => {
                setRotating(null);
                setCredentialValue('');
              }}
            />
          </>
        }
      >
        <Field
          label="New secret"
          required
          hint="Stored encrypted. This console can only confirm presence afterwards, never read it back."
        >
          {(id) => (
            <TextInput
              id={id}
              type="password"
              autoComplete="off"
              value={credentialValue}
              onChange={(event) => setCredentialValue(event.target.value)}
              placeholder="Paste the provider secret"
            />
          )}
        </Field>
      </Modal>

      <Modal
        open={inviteOpen}
        onOpenChange={setInviteOpen}
        title="Invite a teammate"
        description="They get an email with a single-use link. Nothing inside the workspace is shared until they accept."
        footer={
          <>
            <Button variant="ghost" onClick={() => setInviteOpen(false)}>
              Not now
            </Button>
            <ActionButton
              action="org.invite"
              variant="primary"
              body={{ email: inviteEmail.trim(), role: inviteRole }}
              blocked={!inviteEmail.includes('@') ? 'Enter the email address first.' : null}
              invalidate={[['org']]}
              onDone={() => {
                setInviteOpen(false);
                setInviteEmail('');
                setInviteRole('operator');
              }}
            />
          </>
        }
      >
        <div className="space-y-3">
          <Field label="Email" required>
            {(id) => (
              <TextInput
                id={id}
                type="email"
                value={inviteEmail}
                onChange={(event) => setInviteEmail(event.target.value)}
                placeholder="teammate@example.in"
              />
            )}
          </Field>
          <Field label="Role" hint="Owners can change settings and approve taps; operators work leads; viewers read.">
            {(id) => (
              <Select
                id={id}
                value={inviteRole}
                onChange={(event) => setInviteRole(event.target.value as Exclude<Role, 'platform_admin'>)}
              >
                {INVITE_ROLES.map((role) => (
                  <option key={role} value={role}>
                    {roleLabels[role]}
                  </option>
                ))}
              </Select>
            )}
          </Field>
        </div>
      </Modal>
    </div>
  );
}

function PanelError({ what, onRetry }: { what: string; onRetry: () => void }) {
  return (
    <EmptyState
      size="sm"
      title={`${what} could not be loaded`}
      nextStep="Retry once. If it keeps failing, your session or the gateway is the problem, not the data."
      action={
        <Button size="xs" onClick={onRetry}>
          Try again
        </Button>
      }
    />
  );
}

function settingsBody(draft: OrgSettings): Record<string, unknown> {
  return {
    org_id: draft.org_id,
    timezone: draft.timezone,
    send_window_start: draft.send_window_start,
    send_window_end: draft.send_window_end,
    cold_email_cap_per_day: draft.cold_email_cap_per_day,
    whatsapp_cap_per_day: draft.whatsapp_cap_per_day,
    whatsapp_cap_per_hour: draft.whatsapp_cap_per_hour,
    whatsapp_min_spacing_minutes: draft.whatsapp_min_spacing_minutes,
    competitor_visibility: draft.competitor_visibility,
  };
}

function brandBody(draft: OrgBrand): Record<string, unknown> {
  return {
    org_name: draft.org_name,
    logo_data_url: draft.logo_data_url,
    accent: draft.accent,
    support_email: draft.support_email,
    wordmark: draft.wordmark ?? '',
  };
}

function inviteLabel(invite: InviteRow): string {
  if (invite.status === 'accepted') return 'Accepted';
  if (invite.status === 'expired') return 'Expired';
  if (invite.status === 'revoked') return 'Revoked';
  return 'Pending';
}

function inviteTone(invite: InviteRow): PillTone {
  if (invite.status === 'accepted') return 'good';
  if (invite.status === 'expired' || invite.status === 'revoked') return 'bad';
  return 'info';
}

function checkLabel(result: 'ok' | 'failed' | 'unknown'): string {
  if (result === 'ok') return 'Check passed';
  if (result === 'failed') return 'Check failed';
  return 'Not checked';
}

function checkTone(result: 'ok' | 'failed' | 'unknown'): PillTone {
  if (result === 'ok') return 'good';
  if (result === 'failed') return 'bad';
  return 'neutral';
}
