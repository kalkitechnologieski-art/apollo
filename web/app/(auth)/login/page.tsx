'use client';

import { useRouter, useSearchParams } from 'next/navigation';
import { Suspense, useRef, useState } from 'react';
import { z } from 'zod';
import { useForm } from 'react-hook-form';
import { zodResolver } from '@hookform/resolvers/zod';
import { Eye, EyeOff } from 'lucide-react';
import { ApiError, api, seedCsrfToken, setActiveOrg } from '../../../lib/api';
import {
  INITIAL_AUTH_STATE,
  failureCopy,
  lockoutSeconds,
  transition,
  type AuthEvent,
  type AuthState,
} from '../../../lib/auth-state';
import { Button } from '../../../components/ui/button';
import { Field, TextInput } from '../../../components/ui/field';
import Link from 'next/link';

const passwordSchema = z.object({
  email: z.string().min(1, 'Enter the address on your seat.').email('That is not an email address.'),
  password: z.string().min(1, 'Enter your password.'),
});

const codeSchema = z.object({ code: z.string().min(6, 'Enter the six-digit code or a recovery code.') });

export default function LoginPage() {
  return (
    <Suspense
      fallback={
        <div role="status" className="space-y-4">
          <span className="kk-skeleton block h-6 w-2/3" />
          <span className="kk-skeleton block h-4 w-full" />
          <span className="kk-skeleton block h-9 w-full" />
          <span className="kk-skeleton block h-9 w-full" />
          <span className="kk-skeleton block h-10 w-full" />
        </div>
      }
    >
      <LoginFlow />
    </Suspense>
  );
}

function LoginFlow() {
  const router = useRouter();
  const params = useSearchParams();
  const next = params.get('next') ?? '/';
  const [state, setState] = useState<AuthState>(INITIAL_AUTH_STATE);
  const [attempts, setAttempts] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const pending = useRef<{ email: string; password: string }>({ email: '', password: '' });
  const [showPassword, setShowPassword] = useState(false);

  const passwordForm = useForm<z.input<typeof passwordSchema>>({
    resolver: zodResolver(passwordSchema),
    defaultValues: { email: '', password: '' },
  });

  const codeForm = useForm<z.input<typeof codeSchema>>({
    resolver: zodResolver(codeSchema),
    defaultValues: { code: '' },
  });

  const send = (event: AuthEvent) => {
    const result = transition(state, event, attempts);
    setState(result.state);
    setAttempts(result.attempts);
  };

  const onPassword = async ({ email, password }: z.input<typeof passwordSchema>) => {
    pending.current = { email, password };
    setBusy(true);
    setError(null);
    send({ type: 'submit_password' });
    try {
      const response = await api.auth.login({ email, password });
      const challenge = normalise(response);
      if (challenge.state === 'authenticated') {
        await land(challenge.session?.access_token_expiry);
        return;
      }
      send({
        type: 'password_accepted',
        needs: challenge.needs,
        challengeToken: challenge.challengeToken,
      });
      seedCsrfToken(challenge.csrfToken ?? null);
    } catch (err) {
      const code = err instanceof ApiError ? err.code : 'unknown';
      if (code === 'mfa_required') {
        setError(null);
        send({ type: 'password_accepted', needs: 'totp', challengeToken: '' });
        return;
      }
      setError(failureCopy(code, err instanceof ApiError ? (err.retryAfterSeconds ?? undefined) : undefined));
      send({ type: 'password_rejected', code, retryAfterSeconds: err instanceof ApiError ? (err.retryAfterSeconds ?? undefined) : undefined });
      passwordForm.setValue('password', '');
    } finally {
      setBusy(false);
    }
  };

  const onCode = async ({ code }: z.input<typeof codeSchema>) => {
    setBusy(true);
    setError(null);
    try {
      const factor = /^\d{6}$/.test(code) ? { totp: code } : { recovery: code };
      const response = await api.auth.login({ ...pending.current, ...factor });
      const challenge = normalise(response);
      if (challenge.state === 'authenticated') {
        send({ type: 'code_accepted' });
        await land();
        return;
      }
      send({ type: 'password_accepted', needs: challenge.needs, challengeToken: challenge.challengeToken });
    } catch (err) {
      const e = err instanceof ApiError ? err : null;
      setError(failureCopy(e?.code ?? 'unknown', e?.retryAfterSeconds ?? undefined));
      send({ type: 'code_rejected', code: e?.code ?? 'unknown', retryAfterSeconds: e?.retryAfterSeconds ?? undefined });
      codeForm.setValue('code', '');
    } finally {
      setBusy(false);
    }
  };

  const land = async (_exp?: string) => {
    const me = await api.auth.me().catch(() => null);
    if (me) {
      seedCsrfToken(me.csrf_token ?? null);
      setActiveOrg(me.active_org_id);
    }
    router.replace(next.startsWith('/') ? next : '/');
  };

  const locked = state.kind === 'locked';

  return (
    <div className="space-y-5">
      <header>
        <p className="kk-label mb-2 flex items-center gap-2">
          <span aria-hidden className="h-px w-6 bg-silver-500/60" />
          {state.kind === 'awaiting_totp' ? 'Second factor' : 'Secure sign in'}
        </p>
        <h1 className="text-xl tracking-[-0.01em] text-parchment">
          {state.kind === 'awaiting_totp' ? 'Two-step check' : 'Sign in to your workspace'}
        </h1>
        <p className="mt-1 text-sm text-muted">
          {state.kind === 'awaiting_totp'
            ? 'Enter the six-digit code from your authenticator, or a recovery code.'
            : 'Seats are issued by KALKI. If nobody has invited you yet, request access instead.'}
        </p>
      </header>

      {state.kind === 'awaiting_enrollment' ? (
        <Notice
          title="Two-step is required on your seat"
          body="Finish signing in, then set up an authenticator. We will show you ten recovery codes once — write them down."
        />
      ) : null}
      {state.kind === 'awaiting_email_verify' ? (
        <Notice
          title="Confirm your email first"
          body="We sent a link to the address on your seat."
          action={
            <Link
              href="/verify"
              className="ux3-link text-sm text-silver-300 hover:text-silver-100"
            >
              Open the verification screen
            </Link>
          }
        />
      ) : null}

      {locked ? (
        <div className="rounded-[var(--radius-lg)] border border-verdict-warn/40 bg-verdict-warn/[0.06] p-4">
          <p className="text-sm text-parchment">
            Too many attempts. {state.reason === 'ip' ? 'This device' : 'This account'} is paused for{' '}
            <span className="kk-num">{Math.ceil(state.retryAfterSeconds / 60)}</span> minutes.
          </p>
          <Button
            className="mt-3"
            variant="outline"
            onClick={() => {
              setState({ kind: 'anonymous' });
              setAttempts(0);
              setError(null);
            }}
          >
            Try a different account
          </Button>
        </div>
      ) : null}

      {!locked && state.kind !== 'awaiting_totp' ? (
        <form onSubmit={passwordForm.handleSubmit(onPassword)} className="space-y-4" noValidate>
          <Field label="Work email" required error={passwordForm.formState.errors.email?.message}>
            {(id) => (
              <TextInput
                id={id}
                type="email"
                autoComplete="username"
                inputMode="email"
                placeholder="you@company.in"
                invalid={Boolean(passwordForm.formState.errors.email)}
                {...passwordForm.register('email')}
              />
            )}
          </Field>
          <Field label="Password" required error={passwordForm.formState.errors.password?.message}>
            {(id) => (
              <div className="relative">
                <TextInput
                  id={id}
                  type={showPassword ? 'text' : 'password'}
                  autoComplete="current-password"
                  className="pr-10"
                  invalid={Boolean(passwordForm.formState.errors.password)}
                  {...passwordForm.register('password')}
                />
                <button
                  type="button"
                  onClick={() => setShowPassword((prev) => !prev)}
                  aria-label={showPassword ? 'Hide password' : 'Show password'}
                  aria-pressed={showPassword}
                  className="ux-tap absolute inset-y-0 right-0 grid w-10 place-items-center rounded-r-[var(--radius-md)] text-muted hover:text-parchment"
                >
                  {showPassword ? <EyeOff className="size-4" aria-hidden /> : <Eye className="size-4" aria-hidden />}
                </button>
              </div>
            )}
          </Field>

          {error ? (
            <p
              role="alert"
              className="rounded-[var(--radius-md)] border border-verdict-no/40 bg-verdict-no/[0.07] px-3 py-2 text-sm text-verdict-no"
            >
              {error}
            </p>
          ) : null}

          <Button type="submit" variant="primary" size="md" className="w-full" pending={busy}>
            Sign in
          </Button>

          <div className="flex items-center justify-between text-sm">
            <Link href="/reset" className="text-muted transition-colors hover:text-parchment">
              Forgot password
            </Link>
            <Link href="/request-access" className="ux3-link text-silver-300 hover:text-silver-100">
              Request access
            </Link>
          </div>
        </form>
      ) : null}

      {state.kind === 'awaiting_totp' ? (
        <form onSubmit={codeForm.handleSubmit(onCode)} className="space-y-4" noValidate>
          <Field
            label="Authenticator code"
            required
            hint="Six digits from your app, or one recovery code."
            error={codeForm.formState.errors.code?.message}
          >
            {(id) => (
              <TextInput
                id={id}
                inputMode="numeric"
                autoComplete="one-time-code"
                maxLength={16}
                className="kk-num text-lg tracking-[0.35em]"
                invalid={Boolean(codeForm.formState.errors.code)}
                {...codeForm.register('code')}
              />
            )}
          </Field>

          {error ? (
            <p
              role="alert"
              className="rounded-[var(--radius-md)] border border-verdict-no/40 bg-verdict-no/[0.07] px-3 py-2 text-sm text-verdict-no"
            >
              {error}
            </p>
          ) : null}

          <Button type="submit" variant="primary" size="md" className="w-full" pending={busy}>
            Verify code
          </Button>
          <Button
            variant="ghost"
            size="sm"
            className="w-full"
            onClick={() => {
              setError(null);
              send({ type: 'back_to_start' });
            }}
          >
            Use a different account
          </Button>
          {state.attempts >= 2 ? (
            <p className="text-xs text-muted">
              Locked after {3 - Math.min(2, state.attempts)} more failed codes for{' '}
              {Math.ceil(lockoutSeconds(3) / 60)} minutes.
            </p>
          ) : null}
        </form>
      ) : null}
    </div>
  );
}

interface NormalisedChallenge {
  state: 'totp_required' | 'mfa_enrollment_required' | 'email_verify_required' | 'authenticated';
  needs: 'totp' | 'enrollment' | 'email' | 'none';
  challengeToken: string;
  csrfToken?: string | null;
  session?: { access_token_expiry?: string } | null;
}

function normalise(response: unknown): NormalisedChallenge {
  const value = (response ?? {}) as Record<string, unknown>;
  let state: NormalisedChallenge['state'];
  if (typeof value.state === 'string' && value.state.length > 0) {
    state = value.state as NormalisedChallenge['state'];
  } else if (value.mfa_required === true) {
    state = 'mfa_enrollment_required';
  } else if (value.mfa_required === false || Boolean(value.user)) {
    state = 'authenticated';
  } else {
    state = 'totp_required';
  }
  return {
    state,
    needs:
      state === 'authenticated'
        ? 'none'
        : state === 'mfa_enrollment_required'
          ? 'enrollment'
          : state === 'email_verify_required'
            ? 'email'
            : 'totp',
    challengeToken: String(value.challenge_token ?? value.ticket ?? ''),
    csrfToken: ((value.csrf_token ?? value.csrf) as string | undefined) ?? null,
    session: value.session as NormalisedChallenge['session'],
  };
}

function Notice({ title, body, action }: { title: string; body: string; action?: React.ReactNode }) {
  return (
    <div className="kk-panel space-y-1 border-obsidian-600 p-3.5">
      <p className="text-sm font-medium text-parchment">{title}</p>
      <p className="text-sm text-muted">{body}</p>
      {action ? <div className="pt-1">{action}</div> : null}
    </div>
  );
}
