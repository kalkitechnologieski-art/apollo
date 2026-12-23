'use client';

import { useState } from 'react';
import { z } from 'zod';
import { useForm } from 'react-hook-form';
import { zodResolver } from '@hookform/resolvers/zod';
import { ApiError, api } from '../../../lib/api';
import { REQUEST_ACK } from '../../../lib/auth-state';
import { ActionButton } from '../../../components/action-button';
import { Button } from '../../../components/ui/button';
import { Field, TextArea, TextInput } from '../../../components/ui/field';

const schema = z.object({
  org_name: z.string().min(2, 'Give the organisation name as your team writes it.'),
  domain: z
    .string()
    .min(3, 'Give your work domain, for example acme.in.')
    .regex(/^[a-z0-9.-]+\.[a-z]{2,}$/i, 'That does not look like a domain.'),
  full_name: z.string().min(2, 'Your name, as it should appear in the audit trail.'),
  email: z.string().email('Use your work address so the invite reaches the right person.'),
  note: z.string().max(600, 'Keep it under 600 characters.').optional(),
});

export default function RequestAccessPage() {
  const [submitted, setSubmitted] = useState<{ requestId: string; status: string } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const form = useForm<z.input<typeof schema>>({
    resolver: zodResolver(schema),
    defaultValues: { org_name: '', domain: '', full_name: '', email: '', note: '' },
  });

  const onSubmit = async (values: z.input<typeof schema>) => {
    setError(null);
    try {
      const result = await api.auth.requestAccess({ ...values, note: values.note ?? '' });
      setSubmitted({ requestId: result.request_id, status: result.status });
    } catch (err) {
      setError(err instanceof ApiError ? err.plain : 'The request did not reach the gateway.');
    } finally {
      form.setValue('email', values.email);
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
          <Row label="Reference" value={<span className="kk-num">{submitted.requestId}</span>} />
          <Row
            label="State"
            value={
              submitted.status === 'pending'
                ? 'Waiting for a KALKI administrator'
                : submitted.status === 'active'
                  ? 'Approved — sign in when your invite arrives'
                  : submitted.status
            }
          />
          <Row label="Workspace" value={form.getValues('org_name')} />
        </dl>

        <div className="space-y-2">
          <ActionButton
            action="auth.requestStatus"
            query={{ request_id: submitted.requestId }}
            invalidate={[['auth', 'request-status']]}
          />
          <p className="text-xs text-muted">
            Approval provisions a separate database for your organisation. It is not automatic, and nothing is
            created until an administrator taps approve.
          </p>
        </div>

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
        <Field
          label="Work domain"
          required
          hint="We check the domain before approving."
          error={form.formState.errors.domain?.message}
        >
          {(id) => <TextInput id={id} placeholder="acme.in" autoComplete="url" {...form.register('domain')} />}
        </Field>
        <Field label="Your name" required error={form.formState.errors.full_name?.message}>
          {(id) => <TextInput id={id} autoComplete="name" {...form.register('full_name')} />}
        </Field>
        <Field label="Work email" required error={form.formState.errors.email?.message}>
          {(id) => <TextInput id={id} type="email" inputMode="email" autoComplete="email" {...form.register('email')} />}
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
