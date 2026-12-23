'use client';

import { useSearchParams } from 'next/navigation';
import { Suspense, useState } from 'react';
import { z } from 'zod';
import { useForm } from 'react-hook-form';
import { zodResolver } from '@hookform/resolvers/zod';
import { RESET_ACK } from '../../../lib/auth-state';
import { useAction } from '../../../hooks/use-action';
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
    <Suspense
      fallback={
        <div role="status" className="space-y-4">
          <span className="kk-skeleton block h-6 w-2/3" />
          <span className="kk-skeleton block h-4 w-full" />
          <span className="kk-skeleton block h-9 w-full" />
          <span className="kk-skeleton block h-10 w-full" />
        </div>
      }
    >
      <ResetFlow />
    </Suspense>
  );
}

function ResetFlow() {
  const params = useSearchParams();
  const token = params.get('token');
  const [sent, setSent] = useState(false);
  const [email, setEmail] = useState('');
  const [changed, setChanged] = useState(false);
  const sendReset = useAction('auth.sendReset');
  const savePassword = useAction('auth.savePassword');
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
          <p className="kk-label mb-2 flex items-center gap-2">
            <span aria-hidden className="h-px w-6 bg-silver-500/60" />
            Password reset
          </p>
          <h1 className="text-xl tracking-[-0.01em] text-parchment">Choose a new password</h1>
          <p className="mt-1 text-sm text-muted">
            This link works once. Setting a new password signs out every other session you have.
          </p>
        </header>

        {changed ? (
          <p role="status" className="text-sm text-verdict-yes">
            Password changed.{' '}
            <a href="/login" className="ux3-link text-silver-300 hover:text-silver-100">
              Sign in
            </a>{' '}
            with the new one.
          </p>
        ) : (
          <form
            className="space-y-4"
            onSubmit={passwordForm.handleSubmit(async (values) => {
              const result = await savePassword.run({
                body: { token, new_password: values.password },
                invalidate: [['auth', 'me']],
              });
              if (result !== null) setChanged(true);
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

            <Button
              type="submit"
              variant="primary"
              size="md"
              className="w-full"
              pending={passwordForm.formState.isSubmitting || savePassword.isPending}
            >
              Set new password
            </Button>
          </form>
        )}
      </div>
    );
  }

  return (
    <div className="space-y-5">
      <header>
        <p className="kk-label mb-2 flex items-center gap-2">
          <span aria-hidden className="h-px w-6 bg-silver-500/60" />
          Account recovery
        </p>
        <h1 className="text-xl tracking-[-0.01em] text-parchment">Reset your password</h1>
        <p className="mt-1 text-sm text-muted">
          We email a single-use link. If the address is not on a seat you get the same message — that is
          deliberate, so nobody can probe who has an account.
        </p>
      </header>

      <form
        className="space-y-4"
        onSubmit={requestForm.handleSubmit(async (values) => {
          const result = await sendReset.run({
            body: { email: values.email },
            success: 'If that address has an account, a reset link is on its way.',
          });
          if (result !== null) {
            setEmail(values.email);
            setSent(true);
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

        {sent ? (
          <div className="space-y-3">
            <p role="status" className="text-sm text-parchment-dim">
              {RESET_ACK}
            </p>
            <div className="flex flex-wrap items-center gap-2">
              <ActionButton
                action="auth.sendReset"
                variant="outline"
                body={{ email }}
                success="If that address has an account, a reset link is on its way."
              />
              <Button
                variant="ghost"
                size="xs"
                onClick={() => {
                  setSent(false);
                  requestForm.reset();
                }}
              >
                Use a different address
              </Button>
            </div>
          </div>
        ) : (
          <Button
            type="submit"
            variant="primary"
            size="md"
            className="w-full"
            pending={requestForm.formState.isSubmitting || sendReset.isPending}
          >
            Send reset link
          </Button>
        )}
      </form>

      <p className="text-xs text-muted">
        Remembered it?{' '}
        <a href="/login" className="ux3-link text-silver-300 hover:text-silver-100">
          Back to sign in
        </a>
      </p>
      <Button variant="ghost" size="xs" onClick={() => void requestForm.reset()}>
        Clear the form
      </Button>
    </div>
  );
}
