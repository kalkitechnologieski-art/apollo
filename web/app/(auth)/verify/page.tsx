'use client';

import { useSearchParams } from 'next/navigation';
import { Suspense, useState } from 'react';
import { ApiError, api } from '../../../lib/api';
import { VERIFY_ACK } from '../../../lib/auth-state';
import { ActionButton } from '../../../components/action-button';
import { Button } from '../../../components/ui/button';
import { Field, TextInput } from '../../../components/ui/field';

export default function VerifyPage() {
  return (
    <Suspense
      fallback={
        <div role="status" className="space-y-4">
          <span className="kk-skeleton block h-6 w-2/3" />
          <span className="kk-skeleton block h-4 w-full" />
          <span className="kk-skeleton block h-9 w-full" />
        </div>
      }
    >
      <VerifyFlow />
    </Suspense>
  );
}

function VerifyFlow() {
  const params = useSearchParams();
  const token = params.get('token');
  const [email, setEmail] = useState('');
  // Never claim "Confirmed" before the gateway has answered: a token in the URL is not a result.
  const [done, setDone] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const resend = async () => {
    setError(null);
    try {
      await api.auth.verifyEmail({ resend: true });
    } catch (err) {
      setError(err instanceof ApiError ? err.plain : 'The resend did not reach the gateway.');
    }
  };

  return (
    <div className="space-y-5">
      <header>
        <p className="kk-label mb-2 flex items-center gap-2">
          <span aria-hidden className="h-px w-6 bg-silver-500/60" />
          Email verification
        </p>
        <h1 className="text-xl tracking-[-0.01em] text-parchment">
          {token ? 'Confirm your address' : 'Check your email'}
        </h1>
        <p className="mt-1 text-sm text-muted">
          {token
            ? 'Confirm once and your seat is live. The link is single-use.'
            : 'We sent a confirmation link to the address on your seat.'}
        </p>
      </header>

      {token ? (
        <div className="space-y-3">
          <ActionButton
            action="auth.confirmEmail"
            variant="primary"
            size="md"
            className="w-full"
            body={{ token }}
            onDone={() => setDone(true)}
          />
          {done ? (
            <p role="status" className="text-sm text-verdict-yes">
              Confirmed.{' '}
              <a href="/login" className="ux3-link text-silver-300 hover:text-silver-100">
                Sign in
              </a>{' '}
              to continue.
            </p>
          ) : null}
        </div>
      ) : (
        <form
          className="space-y-3"
          onSubmit={(event) => {
            event.preventDefault();
            void resend();
          }}
          noValidate
        >
          <Field label="Address on your seat" hint="We never tell you whether an address has an account.">
            {(id) => (
              <TextInput
                id={id}
                type="email"
                value={email}
                onChange={(event) => setEmail(event.target.value)}
                placeholder="you@company.in"
              />
            )}
          </Field>
          <ActionButton
            action="auth.resendVerify"
            variant="primary"
            size="md"
            body={{ token: email || undefined }}
            className="w-full"
          />
          <p role="status" className="text-sm text-muted">
            {VERIFY_ACK}
          </p>
        </form>
      )}

      {error ? (
        <p
          role="alert"
          className="rounded-[var(--radius-md)] border border-verdict-no/40 bg-verdict-no/[0.07] px-3 py-2 text-sm text-verdict-no"
        >
          {error}
        </p>
      ) : null}

      <p className="text-xs text-muted">
        Wrong address?{' '}
        <a href="/request-access" className="ux3-link text-silver-300 hover:text-silver-100">
          Request access again
        </a>{' '}
        with the one you want on the seat.
      </p>
    </div>
  );
}
