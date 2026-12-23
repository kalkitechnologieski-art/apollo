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
    <Suspense fallback={<p className="text-sm text-muted">Loading the verification screen.</p>}>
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
        <h1 className="text-xl text-parchment">{token ? 'Confirm your address' : 'Check your email'}</h1>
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
              Confirmed. <a href="/login" className="underline underline-offset-2">Sign in</a> to continue.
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
        <p role="alert" className="text-sm text-verdict-no">
          {error}
        </p>
      ) : null}

      <p className="text-xs text-muted">
        Wrong address? <a href="/request-access" className="text-gold-500 underline underline-offset-2">Request access again</a>{' '}
        with the one you want on the seat.
      </p>
    </div>
  );
}
