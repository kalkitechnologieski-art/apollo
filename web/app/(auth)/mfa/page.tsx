'use client';

import Link from 'next/link';
import { useRouter } from 'next/navigation';
import { useState } from 'react';
import { Copy, QrCode, TriangleAlert } from 'lucide-react';
import { ApiError, api } from '../../../lib/api';
import { useSession } from '../../../hooks/use-permission';
import { Button } from '../../../components/ui/button';
import { Field, TextInput } from '../../../components/ui/field';
import { StatusPill } from '../../../components/status-pill';
import type { TotpEnrollment } from '../../../types/api';

const RECOVERY_NOTICE =
  'These ten codes are shown once. Store them somewhere offline — they are the only way back in if you lose your authenticator.';

export default function MfaPage() {
  const router = useRouter();
  const { me, applyMe } = useSession();
  const [password, setPassword] = useState('');
  const [enrollment, setEnrollment] = useState<TotpEnrollment | null>(null);
  const [revealed, setRevealed] = useState(false);
  const [code, setCode] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [copied, setCopied] = useState<'secret' | 'otpauth' | 'codes' | null>(null);

  const start = async () => {
    if (!password) {
      setError('Enter your password first — the gateway checks it before issuing a secret.');
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const result = await api.auth.totpEnroll({ password });
      setEnrollment(result);
      setRevealed(true);
      setPassword('');
    } catch (err) {
      setError(err instanceof ApiError ? err.plain : 'The gateway would not issue a setup secret.');
    } finally {
      setBusy(false);
    }
  };

  const activate = async () => {
    if (!/^\d{6}$/.test(code)) {
      setError('Enter the six-digit code your authenticator shows right now.');
      return;
    }
    setBusy(true);
    setError(null);
    try {
      // TotpVerifyRequest forbids extra fields: exactly {code} or {recovery}.
      await api.auth.totpVerify({ code });
      const fresh = await api.auth.me().catch(() => null);
      if (fresh) applyMe(fresh);
      router.replace('/');
    } catch (err) {
      setError(err instanceof ApiError ? err.plain : 'That code was not accepted.');
    } finally {
      setBusy(false);
    }
  };

  const copy = async (value: string, kind: 'secret' | 'otpauth' | 'codes') => {
    try {
      await navigator.clipboard.writeText(value);
      setCopied(kind);
      setTimeout(() => setCopied(null), 2500);
    } catch {
      setError('Your browser blocked the clipboard. Select the text and copy it manually.');
    }
  };

  return (
    <div className="mx-auto max-w-[34rem] space-y-6 py-8">
      <header className="flex items-start justify-between gap-4">
        <div>
          <p className="kk-label mb-2 flex items-center gap-2">
            <span aria-hidden className="h-px w-6 bg-silver-500/60" />
            Account security
          </p>
          <h1 className="text-xl tracking-[-0.01em] text-parchment">Two-step verification</h1>
          <p className="mt-1 text-sm text-muted">
            Optional extra security for owners and KALKI staff. You can enable it now or skip and turn it on anytime in Settings.
          </p>
        </div>
        <Link href="/" className="ux3-link shrink-0 text-sm text-silver-300 hover:text-silver-100">
          Skip for now
        </Link>
      </header>

      <div className="kk-panel space-y-4 p-5">
        <div className="flex items-center justify-between gap-3">
          <p className="text-sm text-parchment-dim">Current state</p>
          <StatusPill value={me?.mfa_enrolled ? 'active' : 'pending'} label={me?.mfa_enrolled ? 'Two-step on' : 'Two-step off'} tone={me?.mfa_enrolled ? 'good' : 'warn'} />
        </div>

        {!enrollment ? (
          <>
            <p className="text-sm text-muted">
              Turning it on issues a secret and ten single-use recovery codes. Nothing changes until you confirm a
              code from your app.
            </p>
            <Field
              label="Confirm your password to turn on two-step"
              hint="The gateway re-checks your password before it issues a new secret."
            >
              {(id) => (
                <TextInput
                  id={id}
                  type="password"
                  autoComplete="current-password"
                  value={password}
                  onChange={(event) => setPassword(event.target.value)}
                  onKeyDown={(event) => {
                    if (event.key === 'Enter') void start();
                  }}
                />
              )}
            </Field>
            <Button variant="primary" size="md" pending={busy} disabled={!password} onClick={() => void start()}>
              Turn on two-step
            </Button>
          </>
        ) : (
          <ol className="space-y-5">
            <li>
              <h2 className="kk-label mb-2">1 · Add the account to your authenticator</h2>
              <p className="mb-2.5 flex items-start gap-2 text-sm text-muted">
                <QrCode className="mt-0.5 size-4 shrink-0" aria-hidden />
                This gateway returns the setup URI as text, not a QR image. Paste the URI into your app, or type
                the setup key.
              </p>
              <div className="flex items-center gap-2">
                <code className="kk-num flex-1 break-all rounded-[var(--radius-sm)] border kk-hairline bg-obsidian-950 px-2.5 py-2 text-sm text-parchment">
                  {enrollment.secret}
                </code>
                <Button icon={<Copy className="size-3.5" aria-hidden />} onClick={() => void copy(enrollment.secret, 'secret')}>
                  {copied === 'secret' ? 'Setup key copied' : 'Copy setup key'}
                </Button>
              </div>
              <div className="mt-2 flex items-start gap-2">
                <code className="flex-1 break-all rounded-[var(--radius-sm)] border kk-hairline bg-obsidian-950 px-2.5 py-2 text-xs text-parchment-dim">
                  {enrollment.otpauth}
                </code>
                <Button icon={<Copy className="size-3.5" aria-hidden />} onClick={() => void copy(enrollment.otpauth, 'otpauth')}>
                  {copied === 'otpauth' ? 'URI copied' : 'Copy URI'}
                </Button>
              </div>
              <p className="mt-2 text-xs text-muted">
                {enrollment.algorithm.toUpperCase()} · {enrollment.digits} digits · {enrollment.period}s period ·
                accepts ±{enrollment.window} step{enrollment.window === 1 ? '' : 's'}
              </p>
            </li>

            <li>
              <h2 className="kk-label mb-2">2 · Save the recovery codes</h2>
              <p className="mb-2.5 flex items-start gap-2 text-sm text-verdict-warn">
                <TriangleAlert className="mt-0.5 size-4 shrink-0" aria-hidden />
                {RECOVERY_NOTICE}
              </p>
              {revealed ? (
                <div className="grid grid-cols-2 gap-1.5 sm:grid-cols-3">
                  {enrollment.recovery_codes.map((value) => (
                    <code key={value} className="kk-num rounded-[var(--radius-sm)] border kk-hairline bg-obsidian-950 px-2 py-1.5 text-2xs text-parchment-dim">
                      {value}
                    </code>
                  ))}
                </div>
              ) : (
                <p className="rounded-[var(--radius-md)] border kk-hairline bg-obsidian-950 px-3 py-2 text-xs text-muted">
                  Codes hidden. Show them again before you leave this screen.
                </p>
              )}
              <div className="mt-2.5 flex items-center gap-2">
                <Button
                  icon={<Copy className="size-3.5" aria-hidden />}
                  onClick={() => void copy(enrollment.recovery_codes.join('\n'), 'codes')}
                >
                  {copied === 'codes' ? 'Codes copied' : 'Copy all ten codes'}
                </Button>
                <Button variant="ghost" onClick={() => setRevealed((prev) => !prev)}>
                  {revealed ? 'Hide the codes' : 'Show the codes again'}
                </Button>
              </div>
              <p className="mt-2 text-xs text-muted">{enrollment.note}</p>
            </li>

            <li>
              <h2 className="kk-label mb-2">3 · Confirm a code</h2>
              <div className="flex flex-wrap items-end gap-2">
                <Field label="Authenticator code" className="min-w-40 flex-1">
                  {(id) => (
                    <TextInput
                      id={id}
                      value={code}
                      inputMode="numeric"
                      maxLength={6}
                      autoComplete="one-time-code"
                      autoFocus
                      onChange={(event) => setCode(event.target.value.replace(/\D/g, ''))}
                      className="kk-num tracking-[0.3em]"
                    />
                  )}
                </Field>
                <Button variant="primary" size="md" pending={busy} onClick={() => void activate()}>
                  Confirm code and turn on
                </Button>
              </div>
              <p className="mt-2 text-xs text-muted">
                Enrolment completes the moment the gateway accepts one code from this secret.
              </p>
            </li>
          </ol>
        )}

        {error ? (
          <p
            role="alert"
            className="rounded-[var(--radius-md)] border border-verdict-no/40 bg-verdict-no/[0.07] px-3 py-2 text-sm text-verdict-no"
          >
            {error}
          </p>
        ) : null}
      </div>
    </div>
  );
}
