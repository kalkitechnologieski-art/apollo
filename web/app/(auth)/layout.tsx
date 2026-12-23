import Link from 'next/link';
import { ShieldCheck } from 'lucide-react';

export default function AuthLayout({ children }: { children: React.ReactNode }) {
  return (
    <main id="kalki-main" className="grid min-h-dvh lg:grid-cols-[minmax(0,1.05fr)_minmax(0,1fr)]">
      <section className="relative hidden flex-col justify-between border-r kk-hairline bg-obsidian-950/60 px-10 py-9 lg:flex">
        <div className="flex items-center gap-2.5">
          <span
            aria-hidden
            className="grid size-8 place-items-center rounded-[var(--radius-sm)] border border-gold-600 text-gold-500"
          >
            K
          </span>
          <span className="text-md font-medium tracking-tight text-parchment">KALKI OS</span>
        </div>

        <div className="max-w-[26rem]">
          <h2 className="text-2xl text-parchment">
            Every consumer record arrives with the evidence behind it.
          </h2>
          <p className="mt-3 text-sm leading-relaxed text-muted">
            Collection, identity resolution and the CRM link run inside your own workspace. Nothing leaves the
            platform until you approve it, and each approval is bound to the exact body you read here.
          </p>
          <ul className="mt-6 space-y-2.5 text-sm text-parchment-dim">
            <li className="flex items-start gap-2.5">
              <ShieldCheck className="mt-0.5 size-4 shrink-0 text-gold-600" aria-hidden />
              Two-step verification is required for owners and platform staff.
            </li>
            <li className="flex items-start gap-2.5">
              <ShieldCheck className="mt-0.5 size-4 shrink-0 text-gold-600" aria-hidden />
              Every organisation is a separate database schema with its own credentials.
            </li>
            <li className="flex items-start gap-2.5">
              <ShieldCheck className="mt-0.5 size-4 shrink-0 text-gold-600" aria-hidden />
              Sends, publishes and spend are staged for a human tap first.
            </li>
          </ul>
        </div>

        <p className="text-2xs text-faint">
          Questions about your workspace?{' '}
          <Link href="/request-access" className="text-muted underline underline-offset-2 hover:text-gold-300">
            Request access
          </Link>
        </p>
      </section>

      <section className="flex items-center justify-center px-4 py-10">
        <div className="ux-view-enter w-full max-w-[24rem]">
          {/* The marketing rail is hidden on phones, so the wordmark lives here for them. */}
          <div className="mb-7 flex items-center gap-2.5 lg:hidden">
            <span
              aria-hidden
              className="grid size-8 place-items-center rounded-[var(--radius-sm)] border border-gold-600 text-gold-500"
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
