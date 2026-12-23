'use client';

import { useSearchParams } from 'next/navigation';
import { Suspense, useState } from 'react';
import { ActionButton } from '../../../components/action-button';
import { Button } from '../../../components/ui/button';

/** VerifyEmailRequest: token min_length 16. */
const TOKEN_MIN = 16;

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
  // Never claim "Confirmed" before the gateway has answered: a token in the URL is not a result.
  const [done, setDone] = useState(false);
  const tokenTooShort = token !== null && token.length < TOKEN_MIN;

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
          {tokenTooShort ? (
            <p
              role="alert"
              className="rounded-[var(--radius-md)] border border-verdict-no/40 bg-verdict-no/[0.07] px-3 py-2 text-sm text-verdict-no"
            >
              This link looks incomplete. Open the full link from the email again.
            </p>
          ) : null}
          <ActionButton
            action="auth.confirmEmail"
            variant="primary"
            size="md"
            className="w-full"
            body={{ token }}
            blocked={tokenTooShort ? 'The token in this link is too short to be valid.' : null}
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
        <div className="space-y-3">
          <Button variant="outline" size="md" className="w-full" disabled>
            Resend verification email
          </Button>
          <p className="text-sm text-muted">
            Resending is not wired yet: the gateway has no resend endpoint. If your link expired, request access
            again with the same work email and a fresh link is sent.
          </p>
        </div>
      )}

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
