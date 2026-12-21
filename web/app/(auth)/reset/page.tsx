'use client';

import { useSearchParams } from 'next/navigation';
import { Suspense, useState } from 'react';
import { z } from 'zod';
import { useForm } from 'react-hook-form';
import { zodResolver } from '@hookform/resolvers/zod';
import { ApiError, api } from '../../../lib/api';
import { RESET_ACK } from '../../../lib/auth-state';
import { ActionButton } from '../../../components/action-button';
import { Button } from '../../../components/ui/button';
import { Field, TextInput } from '../../../components/ui/field';

const requestSchema = z.object({
  email: z.string().email('Enter the address on your seat.'),
});

const passwordSchema = z
  .object({
    password: z.string().min(12, 'Use at least 12 characters.'),
    confirm: z.string(),
  })
  .refine((value) => value.password === value.confirm, {
    path: ['confirm'],
    message: 'The two entries do not match.',
  });

export default function ResetPage() {
  return (
    <Suspense fallback={<p className="text-sm text-muted">Loading the reset screen.</p>}>
      <ResetFlow />
    </Suspense>
  );
}

function ResetFlow() {
  const params = useSearchParams();
  const token = params.get('token');
  const [sent, setSent] = useState(false);
  const [email, setEmail] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [changed, setChanged] = useState(false);
  const requestForm = useForm<z.input<typeof requestSchema>>({
    resolver: zodResolver(requestSchema),
    defaultValues: { email: '' },
  });
  const passwordForm = useForm<z.input<typeof passwordSchema>>({
    resolver: zodResolver(passwordSchema),
    defaultValues: { password: '', confirm: '' },
  });

  if (token) {
    return (
      <div className="space-y-5">
        <header>
          <h1 className="text-xl text-parchment">Choose a new password</h1>
          <p className="mt-1 text-sm text-muted">
            This link works once. Setting a new password signs out every other session you have.
          </p>
        </header>

        {changed ? (
          <p role="status" className="text-sm text-verdict-yes">
            Password changed. <a href="/login" className="text-gold-500 underline underline-offset-2">Sign in</a> with the new one.
          </p>
        ) : (
          <form
            className="space-y-4"
            onSubmit={passwordForm.handleSubmit(async (values) => {
              setError(null);
              try {
                await api.auth.passwordReset({ token, new_password: values.password });
                setChanged(true);
              } catch (err) {
                setError(err instanceof ApiError ? err.plain : 'That reset link was not accepted.');
              }
            })}
            noValidate
          >
            <Field label="New password" required hint="Twelve characters or more." error={passwordForm.formState.errors.password?.message}>
              {(id) => (
                <TextInput id={id} type="password" autoComplete="new-password" {...passwordForm.register('password')} />
              )}
            </Field>
            <Field label="Repeat new password" required error={passwordForm.formState.errors.confirm?.message}>
              {(id) => (
                <TextInput id={id} type="password" autoComplete="new-password" {...passwordForm.register('confirm')} />
              )}
            </Field>

            {error ? (
              <p role="alert" className="text-sm text-verdict-no">
                {error}
              </p>
            ) : null}

            <ActionButton
              action="auth.savePassword"
              variant="primary"
              size="md"
              className="w-full"
              body={{ token }}
              invalidate={[['auth', 'me']]}
            />
          </form>
        )}
      </div>
    );
  }

  return (
    <div className="space-y-5">
      <header>
        <h1 className="text-xl text-parchment">Reset your password</h1>
        <p className="mt-1 text-sm text-muted">
          We email a single-use link. If the address is not on a seat you get the same message — that is
          deliberate, so nobody can probe who has an account.
        </p>
      </header>

      <form
        className="space-y-4"
        onSubmit={requestForm.handleSubmit(async (values) => {
          setError(null);
          try {
            await api.auth.passwordReset({ email: values.email });
            setSent(true);
          } catch (err) {
            setError(err instanceof ApiError ? err.plain : 'The request did not reach the gateway.');
          } finally {
            setEmail(values.email);
          }
        })}
        noValidate
      >
        <Field label="Address on your seat" required error={requestForm.formState.errors.email?.message}>
          {(id) => (
            <TextInput
              id={id}
              type="email"
              inputMode="email"
              autoComplete="email"
              invalid={Boolean(requestForm.formState.errors.email)}
              {...requestForm.register('email')}
            />
          )}
        </Field>

        {error ? (
          <p role="alert" className="text-sm text-verdict-no">
            {error}
          </p>
        ) : null}

        {sent ? (
          <div className="space-y-3">
            <p role="status" className="text-sm text-parchment-dim">
              {RESET_ACK}
            </p>
            <ActionButton
              action="auth.sendReset"
              variant="outline"
              body={{ email }}
              success="If that address has an account, a reset link is on its way."
            />
          </div>
        ) : (
          <ActionButton
            action="auth.sendReset"
            variant="primary"
            size="md"
            className="w-full"
            body={{ email: email || undefined }}
            onDone={() => setSent(true)}
          />
        )}
      </form>

      <p className="text-xs text-muted">
        Remembered it? <a href="/login" className="text-gold-500 underline underline-offset-2">Back to sign in</a>
      </p>
      <Button variant="ghost" size="xs" onClick={() => void requestForm.reset()}>
        Clear the form
      </Button>
    </div>
  );
}
