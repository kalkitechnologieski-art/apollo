import Link from 'next/link';
import { Lock, Radar, ShieldCheck, Sparkles } from 'lucide-react';

export default async function AuditDemoPage({ params }: { params: Promise<{ slug: string }> }) {
  const { slug } = await params;
  const label = slug.replace(/[-_]+/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase());

  const maskedPreview = [
    { city: 'Indore, MP', niche: 'Commercial Vastu', tier: 'DUAL_GOLD', email: 'r***@*****.in', phone: '+91 98260 •••••', score: 92 },
    { city: 'Patna, Bihar', niche: 'B2B Founder / Staffing', tier: 'DUAL_GOLD', email: 's***@hiring****.in', phone: '+91 91423 •••••', score: 88 },
    { city: 'Pune, MH', niche: 'Residential Vastu', tier: 'SINGLE_READY', email: 'a***@gmail.com', phone: 'Verified Opt-In Pending', score: 79 },
    { city: 'Kolkata, WB', niche: 'Astrology + Career', tier: 'DUAL_GOLD', email: 'r***.fit@gmail.com', phone: '+91 98301 •••••', score: 86 },
  ];

  return (
    <main className="min-h-dvh bg-obsidian-950 px-4 py-10 text-parchment">
      <div className="mx-auto max-w-4xl space-y-6">
        <header className="space-y-2 text-center">
          <p className="inline-flex items-center gap-1.5 rounded-full border border-gold-500/40 bg-gold-500/10 px-3 py-1 text-2xs font-medium uppercase tracking-wider text-gold-300">
            <Radar className="size-3.5" aria-hidden />
            ASTRADESK Live Demand Audit
          </p>
          <h1 className="kk-display text-3xl font-semibold text-parchment sm:text-4xl">{label}</h1>
          <p className="mx-auto max-w-xl text-sm text-muted">
            Preview of verified, contactable buyer leads detected from public signals, Google Maps reviews, and business directories. Unlock to reveal full contacts &amp; activate automated outreach.
          </p>
        </header>

        <div className="grid grid-cols-2 gap-3 sm:grid-cols-3">
          <div className="kk-panel p-4 text-center">
            <p className="kk-label">Verified Ready</p>
            <p className="kk-num mt-1 text-2xl font-semibold text-gold-300">48</p>
          </div>
          <div className="kk-panel p-4 text-center">
            <p className="kk-label">Dual Gold (Email + WA)</p>
            <p className="kk-num mt-1 text-2xl font-semibold text-[#14B8A6]">27</p>
          </div>
          <div className="kk-panel col-span-2 p-4 text-center sm:col-span-1">
            <p className="kk-label">Noise Filtered</p>
            <p className="kk-num mt-1 text-2xl font-semibold text-parchment">92%</p>
          </div>
        </div>

        <section className="kk-panel overflow-hidden">
          <div className="flex items-center justify-between border-b kk-hairline px-4 py-3">
            <h2 className="flex items-center gap-2 text-sm font-medium text-parchment">
              <Sparkles className="size-4 text-gold-500" aria-hidden />
              Sample Contactable Radar Leads (Masked Preview)
            </h2>
            <span className="inline-flex items-center gap-1 text-2xs text-muted">
              <Lock className="size-3" aria-hidden />
              Contacts masked
            </span>
          </div>
          <div className="divide-y divide-obsidian-800">
            {maskedPreview.map((row) => (
              <div key={`${row.city}-${row.score}`} className="flex flex-wrap items-center justify-between gap-3 px-4 py-3">
                <div className="min-w-0">
                  <p className="text-sm font-medium text-parchment">{row.niche}</p>
                  <p className="text-xs text-muted">{row.city}</p>
                </div>
                <div className="flex flex-wrap items-center gap-3 text-xs">
                  <span className="kk-num text-muted">{row.email}</span>
                  <span className="kk-num text-muted">{row.phone}</span>
                  <span className="kk-num rounded-full border border-gold-500/50 bg-gold-500/15 px-2 py-0.5 text-2xs text-gold-300">
                    {row.tier} · {row.score}
                  </span>
                </div>
              </div>
            ))}
          </div>
        </section>

        <div className="flex flex-wrap items-center justify-center gap-3 pt-2">
          <Link
            href="/request-access"
            className="inline-flex h-10 items-center gap-2 rounded-[var(--radius-md)] bg-gold-500 px-5 text-sm font-semibold text-obsidian-950 hover:bg-gold-300"
          >
            <ShieldCheck className="size-4" aria-hidden />
            Unlock Full Live Workspace
          </Link>
          <Link
            href="/login"
            className="inline-flex h-10 items-center rounded-[var(--radius-md)] border kk-hairline bg-obsidian-850 px-5 text-sm font-medium text-parchment hover:bg-obsidian-800"
          >
            Client Sign In
          </Link>
        </div>
      </div>
    </main>
  );
}
