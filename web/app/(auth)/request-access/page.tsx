'use client';

import { useState } from 'react';
import { z } from 'zod';
import { useForm } from 'react-hook-form';
import { zodResolver } from '@hookform/resolvers/zod';
import { ApiError, api } from '../../../lib/api';
import { REQUEST_ACK } from '../../../lib/auth-state';
import { Button } from '../../../components/ui/button';
import { Field, TextArea, TextInput } from '../../../components/ui/field';

// Mirrors RequestAccessRequest: {email, org_name, display_name, password, note?}. The work
// domain is not a field the gateway accepts - it is derived from the email address.
const schema = z.object({
  org_name: z.string().min(2, 'Give the organisation name as your team writes it.').max(120, 'Keep the name under 120 characters.'),
  display_name: z.string().min(2, 'Your name, as it should appear in the audit trail.').max(80, 'Keep your name under 80 characters.'),
  email: z.string().email('Use your work address so the invite reaches the right person.'),
  password: z.string().min(12, 'Use at least 12 characters.'),
  note: z.string().max(400, 'Keep it under 400 characters.').optional(),
});

export default function RequestAccessPage() {
  const [submitted, setSubmitted] = useState<{ orgName: string } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const form = useForm<z.input<typeof schema>>({
    resolver: zodResolver(schema),
    defaultValues: { org_name: '', display_name: '', email: '', password: '', note: '' },
  });

  const onSubmit = async (values: z.input<typeof schema>) => {
    setError(null);
    const payload = {
      email: values.email.trim().toLowerCase(),
      org_name: values.org_name.trim(),
      display_name: values.display_name.trim(),
      password: values.password,
      ...(values.note && values.note.trim() ? { note: values.note.trim() } : {}),
    };
    try {
      await api.auth.requestAccess(payload);
      setSubmitted({ orgName: payload.org_name });
    } catch (err) {
      if (err instanceof ApiError && err.code === 'password_weak') {
        // The one refusal the gateway is allowed to be specific about - it says nothing
        // about whether the address exists.
        form.setError('password', { message: err.plain });
      } else {
        setError(err instanceof ApiError ? err.plain : 'The request did not reach the gateway.');
      }
    }
  };

  if (submitted) {
    return (
      <div className="space-y-5">
        <header>
          <p className="kk-label mb-2 flex items-center gap-2">
            <span aria-hidden className="h-px w-6 bg-silver-500/60" />
            Access request
          </p>
          <h1 className="text-xl tracking-[-0.01em] text-parchment">Request received</h1>
          <p className="mt-1 text-sm text-muted">{REQUEST_ACK}</p>
        </header>

        <dl className="kk-panel divide-y kk-hairline text-sm">
          <Row label="State" value="Waiting for a KALKI administrator" />
          <Row label="Workspace" value={submitted.orgName} />
        </dl>

        <p className="text-xs text-muted">
          Approval provisions a separate database for your organisation. It is not automatic, and nothing is
          created until an administrator approves. The invite goes to the work address you gave.
        </p>

        <p className="text-xs text-muted">
          Already approved?{' '}
          <a href="/login" className="ux3-link text-silver-300 hover:text-silver-100">
            Sign in
          </a>
        </p>
      </div>
    );
  }

  return (
    <div className="space-y-5">
      <header>
        <p className="kk-label mb-2 flex items-center gap-2">
          <span aria-hidden className="h-px w-6 bg-silver-500/60" />
          New workspace
        </p>
        <h1 className="text-xl tracking-[-0.01em] text-parchment">Request a workspace</h1>
        <p className="mt-1 text-sm text-muted">
          A KALKI administrator approves requests. You will get an invite by email when your organisation is
          provisioned — usually the same working day.
        </p>
      </header>

      <form onSubmit={form.handleSubmit(onSubmit)} className="space-y-4" noValidate>
        <Field label="Organisation" required error={form.formState.errors.org_name?.message}>
          {(id) => <TextInput id={id} autoComplete="organization" {...form.register('org_name')} />}
        </Field>
        <Field label="Your name" required error={form.formState.errors.display_name?.message}>
          {(id) => <TextInput id={id} autoComplete="name" {...form.register('display_name')} />}
        </Field>
        <Field
          label="Work email"
          required
          hint="The workspace domain is taken from this address."
          error={form.formState.errors.email?.message}
        >
          {(id) => <TextInput id={id} type="email" inputMode="email" autoComplete="email" {...form.register('email')} />}
        </Field>
        <Field
          label="Password"
          required
          hint="At least 12 characters. You sign in with it once the request is approved."
          error={form.formState.errors.password?.message}
        >
          {(id) => (
            <TextInput id={id} type="password" autoComplete="new-password" {...form.register('password')} />
          )}
        </Field>
        <Field
          label="What will you use it for"
          hint="Optional. Two lines is enough — it decides your starting caps."
          error={form.formState.errors.note?.message}
        >
          {(id) => <TextArea id={id} rows={3} {...form.register('note')} />}
        </Field>

        {error ? (
          <p
            role="alert"
            className="rounded-[var(--radius-md)] border border-verdict-no/40 bg-verdict-no/[0.07] px-3 py-2 text-sm text-verdict-no"
          >
            {error}
          </p>
        ) : null}

        <Button type="submit" variant="primary" size="md" className="w-full" pending={form.formState.isSubmitting}>
          Send access request
        </Button>
        <p className="text-xs text-muted">
          Already have a seat?{' '}
          <a href="/login" className="ux3-link text-silver-300 hover:text-silver-100">
            Sign in
          </a>
        </p>
      </form>
    </div>
  );
}

function Row({ label, value }: { label: string; value: React.ReactNode }) {
  return (
    <div className="flex items-baseline justify-between gap-4 px-4 py-2.5">
      <dt className="kk-label">{label}</dt>
      <dd className="text-right text-parchment-dim">{value}</dd>
    </div>
  );
}
