import Link from 'next/link';
import { ShieldCheck } from 'lucide-react';

export default function AuthLayout({ children }: { children: React.ReactNode }) {
  return (
    <main id="kalki-main" className="grid min-h-dvh lg:grid-cols-[minmax(0,1.05fr)_minmax(0,1fr)]">
      <section className="relative hidden flex-col justify-between overflow-hidden border-r kk-hairline bg-[linear-gradient(180deg,var(--color-obsidian-900),var(--color-obsidian-950))] px-10 py-9 lg:flex">
        {/* Machined orbital hairlines: pure decoration, never in the tab order. */}
        <div
          aria-hidden
          className="pointer-events-none absolute -right-32 -top-32 size-[30rem] rounded-full border border-[rgb(245_247_250/0.05)]"
        />
        <div
          aria-hidden
          className="pointer-events-none absolute -right-14 -top-14 size-[17rem] rounded-full border border-[rgb(245_247_250/0.07)]"
        />
        <div
          aria-hidden
          className="pointer-events-none absolute inset-x-0 top-0 h-64 bg-[radial-gradient(560px_260px_at_70%_0%,rgb(205_212_223/0.07),transparent_70%)]"
        />

        <div className="relative flex items-center gap-2.5">
          <span
            aria-hidden
            className="grid size-8 place-items-center rounded-[var(--radius-sm)] border border-silver-500/70 bg-obsidian-850 text-xs font-semibold text-silver-200 shadow-[inset_0_1px_0_rgb(255_255_255/0.08)]"
          >
            K
          </span>
          <span className="text-md font-medium tracking-tight text-parchment">KALKI OS</span>
        </div>

        <div className="relative max-w-[26rem]">
          <p className="kk-label mb-3 flex items-center gap-2">
            <span aria-hidden className="h-px w-6 bg-silver-500/60" />
            The tenant console
          </p>
          <h2 className="text-2xl leading-snug text-parchment">
            Every consumer record arrives with the evidence behind it.
          </h2>
          <p className="mt-3 text-sm leading-relaxed text-muted">
            Collection, identity resolution and the CRM link run inside your own workspace. Nothing leaves the
            platform until you approve it, and each approval is bound to the exact body you read here.
          </p>
          <ul className="mt-6 space-y-2.5 text-sm text-parchment-dim">
            <li className="flex items-start gap-2.5">
              <ShieldCheck className="mt-0.5 size-4 shrink-0 text-silver-500" aria-hidden />
              Two-step verification is required for owners and platform staff.
            </li>
            <li className="flex items-start gap-2.5">
              <ShieldCheck className="mt-0.5 size-4 shrink-0 text-silver-500" aria-hidden />
              Every organisation is a separate database schema with its own credentials.
            </li>
            <li className="flex items-start gap-2.5">
              <ShieldCheck className="mt-0.5 size-4 shrink-0 text-silver-500" aria-hidden />
              Sends, publishes and spend are staged for a human tap first.
            </li>
          </ul>
        </div>

        <p className="relative text-2xs text-faint">
          Questions about your workspace?{' '}
          <Link href="/request-access" className="ux3-link text-muted hover:text-parchment">
            Request access
          </Link>
        </p>
      </section>

      <section className="relative flex items-center justify-center overflow-hidden px-4 py-10">
        <div
          aria-hidden
          className="pointer-events-none absolute inset-x-0 top-0 h-48 bg-[radial-gradient(420px_200px_at_50%_0%,rgb(205_212_223/0.05),transparent_72%)]"
        />
        <div className="ux-view-enter relative w-full max-w-[24rem]">
          {/* The marketing rail is hidden on phones, so the wordmark lives here for them. */}
          <div className="mb-7 flex items-center gap-2.5 lg:hidden">
            <span
              aria-hidden
              className="grid size-8 place-items-center rounded-[var(--radius-sm)] border border-silver-500/70 bg-obsidian-850 text-xs font-semibold text-silver-200 shadow-[inset_0_1px_0_rgb(255_255_255/0.08)]"
            >
              K
            </span>
            <span className="text-md font-medium tracking-tight text-parchment">KALKI OS</span>
          </div>
          {children}
        </div>
      </section>
    </main>
  );
}
