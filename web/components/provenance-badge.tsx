import { clsx } from 'clsx';
import { tierMeta, type SourceTier } from '../lib/tokens';

export function ProvenanceBadge({
  tier,
  confidence,
  compactMode,
}: {
  tier: SourceTier;
  confidence?: number;
  compactMode?: boolean;
}) {
  const meta = tierMeta[tier] ?? { label: tier, color: '#96A3C4' };
  return (
    <span
      className={clsx(
        'inline-flex items-center gap-1.5 whitespace-nowrap rounded-[var(--radius-sm)] border px-1.5 py-0.5 text-2xs',
        'border-obsidian-600 bg-obsidian-950 text-parchment-dim',
      )}
      title={`${meta.label}${confidence !== undefined ? ` · confidence ${confidence}/100` : ''}`}
    >
      <span aria-hidden className="size-1.5 rounded-[1px]" style={{ background: meta.color }} />
      {compactMode ? meta.label.split(' ')[0] : meta.label}
      {confidence !== undefined ? <span className="kk-num text-muted">{confidence}</span> : null}
    </span>
  );
}
