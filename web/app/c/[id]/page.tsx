'use client';

import { use, useState } from 'react';
import { CheckCircle2, Compass, ShieldCheck, Sparkles } from 'lucide-react';
import { Button } from '../../../components/ui/button';
import { Field, TextInput } from '../../../components/ui/field';

export default function TrackBOptInPage({ params }: { params: Promise<{ id: string }> }) {
  const { id } = use(params);
  const [name, setName] = useState('');
  const [whatsapp, setWhatsapp] = useState('');
  const [email, setEmail] = useState('');
  const [city, setCity] = useState('');
  const [topic, setTopic] = useState('astrology');
  const [detail, setDetail] = useState('');
  const [consent, setConsent] = useState(true);
  const [submitted, setSubmitted] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const onSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    const digits = whatsapp.replace(/\D/g, '');
    if (!name.trim()) {
      setError('Please enter your name.');
      return;
    }
    if (digits.length < 10) {
      setError('Please enter a valid 10-digit WhatsApp number.');
      return;
    }
    if (!consent) {
      setError('Please confirm consent to receive your check on WhatsApp/Email.');
      return;
    }
    setError(null);
    setSubmitted(true);
  };

  return (
    <main className="min-h-dvh bg-obsidian-950 px-4 py-10 text-parchment">
      <div className="mx-auto max-w-md space-y-5">
        <header className="space-y-2 text-center">
          <span className="inline-flex items-center gap-1.5 rounded-full border border-gold-500/40 bg-gold-500/10 px-3 py-1 text-2xs font-medium uppercase tracking-wider text-gold-300">
            <Compass className="size-3.5" aria-hidden />
            Free 30-Second Quick Check
          </span>
          <h1 className="kk-display text-2xl font-semibold text-parchment">
            Get Your Personalized Snapshot
          </h1>
          <p className="text-xs text-muted">
            Ref <span className="kk-num text-parchment-dim">{id}</span> · Share your basic details below so we can send your tailored guidance directly.
          </p>
        </header>

        {submitted ? (
          <section className="kk-panel space-y-3 p-6 text-center">
            <CheckCircle2 className="mx-auto size-10 text-[#14B8A6]" aria-hidden />
            <h2 className="text-lg font-semibold text-parchment">Thank you, {name}!</h2>
            <p className="text-sm text-muted">
              Your quick check request (<span className="kk-num">{topic}</span>) is queued. Watch your WhatsApp or Email for your response.
            </p>
          </section>
        ) : (
          <form onSubmit={onSubmit} className="kk-panel space-y-4 p-5" noValidate>
            <Field label="Your Name" required>
              {(fid) => <TextInput id={fid} value={name} onChange={(e) => setName(e.target.value)} placeholder="e.g. Riya Biswas" />}
            </Field>
            <Field label="WhatsApp Number" required hint="10-digit Indian mobile or +91 format">
              {(fid) => <TextInput id={fid} inputMode="tel" value={whatsapp} onChange={(e) => setWhatsapp(e.target.value)} placeholder="+91 98XXXXXXXX" />}
            </Field>
            <Field label="Email (optional)" hint="For receiving your summary report">
              {(fid) => <TextInput id={fid} type="email" value={email} onChange={(e) => setEmail(e.target.value)} placeholder="you@example.com" />}
            </Field>
            <Field label="City / PIN Code">
              {(fid) => <TextInput id={fid} value={city} onChange={(e) => setCity(e.target.value)} placeholder="e.g. Indore, 452001" />}
            </Field>
            <Field label="What would you like checked?">
              {(fid) => (
                <select
                  id={fid}
                  value={topic}
                  onChange={(e) => setTopic(e.target.value)}
                  className="h-9 w-full rounded-[var(--radius-md)] border kk-hairline bg-obsidian-950 px-2.5 text-sm text-parchment"
                >
                  <option value="astrology">Kundli / Career / Marriage Timing</option>
                  <option value="vastu">Home / Plot / Office Vastu Facing</option>
                  <option value="business">Business Growth / Lead Automation</option>
                </select>
              )}
            </Field>
            <Field label={topic === 'vastu' ? 'Property Facing / Issue' : 'DOB / Time / Short Question'}>
              {(fid) => (
                <TextInput
                  id={fid}
                  value={detail}
                  onChange={(e) => setDetail(e.target.value)}
                  placeholder={topic === 'vastu' ? 'e.g. East-facing 2BHK, entrance concern' : 'e.g. 14 May 1995, career switch'}
                />
              )}
            </Field>

            <label className="flex items-start gap-2.5 text-2xs text-muted">
              <input
                type="checkbox"
                checked={consent}
                onChange={(e) => setConsent(e.target.checked)}
                className="mt-0.5 accent-gold-500"
              />
              <span>I agree to receive this requested snapshot via WhatsApp/Email. Opt out anytime.</span>
            </label>

            {error ? <p role="alert" className="text-xs text-verdict-no">{error}</p> : null}

            <Button type="submit" variant="primary" size="md" className="w-full" icon={<Sparkles className="size-4" aria-hidden />}>
              Send My Free Check
            </Button>

            <p className="flex items-center justify-center gap-1.5 text-[10px] text-faint">
              <ShieldCheck className="size-3 text-[#14B8A6]" aria-hidden />
              Private &amp; DPDP-compliant opt-in · powered by ASTRADESK
            </p>
          </form>
        )}
      </div>
    </main>
  );
}
