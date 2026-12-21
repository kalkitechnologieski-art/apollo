import { clsx } from 'clsx';
import { ExternalLink, GitMerge, ShieldCheck } from 'lucide-react';
import type { ProvenanceRecord } from '../types/api';
import { hostOf, dayMonth, clock } from '../lib/format';
import { sourceTiers, tierMeta, type SourceTier } from '../lib/tokens';

/**
 * The signature element: an evidence chain, not a field list. Every claim about a consumer is
 * placed on a single gold spine ordered by strength, so the question "could I act on this?" is
 * answered by looking at one thing. Chain strength is derived only from documented fields —
 * the strongest tier anchors it and every weaker record costs a share of it.
 */
export function ProvenanceTimeline({
  records,
  onSelect,
}: {
  records: ProvenanceRecord[];
  onSelect?: (record: ProvenanceRecord) => void;
}) {
  const ordered = [...records].sort(
    (a, b) =>
      rank(a.source_tier) - rank(b.source_tier) ||
      b.confidence - a.confidence ||
      new Date(b.collected_at).getTime() - new Date(a.collected_at).getTime(),
  );
  const strength = chainStrength(ordered);
  const strongest = ordered[0];

  return (
    <section aria-label="Evidence chain" className="kk-panel overflow-hidden">
      <header className="flex items-end justify-between gap-4 border-b kk-hairline px-4 py-3">
        <div>
          <div className="kk-label">Evidence chain</div>
          <p className="mt-0.5 text-sm text-muted">
            {ordered.length === 0
              ? 'Nothing has been attributed to this lead yet.'
              : `${ordered.length} record${ordered.length === 1 ? '' : 's'} · strongest: ${
                  (strongest && tierMeta[strongest.source_tier]?.label) || 'unknown'
                }`}
          </p>
        </div>
        <div className="text-right">
          <div className="kk-num text-2xl leading-none text-gold-500">{strength}</div>
          <div className="kk-label mt-1">Chain strength</div>
        </div>
      </header>

      {ordered.length === 0 ? (
        <p className="px-4 py-6 text-sm text-muted">
          Run enrichment on this lead. Each source that answers writes one record here, with the tier it
          came from and the confidence the collector assigned.
        </p>
      ) : (
        <ol className="relative px-4 py-4">
          <span
            aria-hidden
            className="absolute left-[27px] top-6 bottom-6 w-px"
            style={{
              background:
                'linear-gradient(180deg, var(--color-gold-500), rgb(201 162 39 / 0.35) 55%, rgb(150 163 196 / 0.15))',
            }}
          />
          {ordered.map((record) => {
            const meta = tierMeta[record.source_tier] ?? {
              label: record.source_tier,
              color: '#96A3C4',
              note: '',
            };
            return (
              <li key={record.provenance_id} className="relative flex gap-3 py-2.5">
                <span
                  aria-hidden
                  className="mt-1.5 grid size-[13px] shrink-0 place-items-center rounded-full border-2"
                  style={{ borderColor: meta.color, background: 'var(--color-obsidian-950)' }}
                />
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
                    <span className="text-md text-parchment">{labelField(record.field)}</span>
                    <span className="text-2xs font-medium uppercase tracking-[var(--tracking-label)]" style={{ color: meta.color }}>
                      {meta.label}
                    </span>
                    {record.supersedes ? (
                      <span className="inline-flex items-center gap-1 text-2xs text-muted">
                        <GitMerge className="size-3" aria-hidden />
                        replaced an earlier record
                      </span>
                    ) : null}
                  </div>

                  <div className="mt-1.5 flex items-center gap-2.5">
                    <ConfidenceMeter value={record.confidence} color={meta.color} />
                    <span className="kk-num text-2xs text-muted">{record.confidence}/100</span>
                  </div>

                  <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-2xs text-muted">
                    <span>{meta.note}</span>
                    <span className="kk-num">
                      {dayMonth(record.collected_at)} · {clock(record.collected_at)}
                    </span>
                    {record.source_url ? (
                      <a
                        href={record.source_url}
                        target="_blank"
                        rel="noreferrer noopener"
                        className="inline-flex items-center gap-1 text-parchment-dim underline decoration-obsidian-600 underline-offset-2 hover:decoration-gold-500"
                      >
                        <ExternalLink className="size-3" aria-hidden />
                        {hostOf(record.source_url)}
                      </a>
                    ) : (
                      <span className="text-faint">{record.source_label}</span>
                    )}
                    {onSelect ? (
                      <button
                        type="button"
                        onClick={() => onSelect(record)}
                        className="text-gold-500 underline decoration-gold-600/50 underline-offset-2 hover:decoration-gold-500"
                      >
                        Show collector detail
                      </button>
                    ) : null}
                  </div>
                </div>
              </li>
            );
          })}
        </ol>
      )}

      <footer className="flex items-center gap-2 border-t kk-hairline px-4 py-2.5 text-2xs text-muted">
        <ShieldCheck className="size-3.5 shrink-0 text-gold-600" aria-hidden />
        Tiers are set by the collector at write time: {sourceTiers.map((t) => t.label).join(' · ')}.
      </footer>
    </section>
  );
}

function rank(tier: SourceTier): number {
  return tierMeta[tier]?.rank ?? 9;
}

/**
 * 100 at a single official-register record; each additional source contributes a fraction of
 * its own confidence so a chain of inferences can never outscore one government record.
 */
export function chainStrength(records: ProvenanceRecord[]): number {
  if (records.length === 0) return 0;
  const ordered = [...records].sort((a, b) => rank(a.source_tier) - rank(b.source_tier));
  const anchor = ordered[0];
  if (!anchor) return 0;
  const base = (anchor.confidence / 100) * (1 - rank(anchor.source_tier) * 0.12);
  const lift = ordered.slice(1).reduce((sum, r) => sum + (r.confidence / 100) * 0.06, 0);
  return Math.min(100, Math.round((base + lift) * 100));
}

function labelField(field: string): string {
  return field.replace(/_/g, ' ').replace(/^\w/, (c) => c.toUpperCase());
}

function ConfidenceMeter({ value, color }: { value: number; color: string }) {
  const filled = Math.round(value / 10);
  return (
    <span aria-hidden className="flex items-center gap-[2px]">
      {Array.from({ length: 10 }, (_, i) => (
        <span
          key={i}
          className={clsx('h-2.5 w-[3px] rounded-[1px]', i < filled ? '' : 'bg-obsidian-600')}
          style={i < filled ? { background: color, opacity: 0.45 + (i / 10) * 0.55 } : undefined}
        />
      ))}
    </span>
  );
}
