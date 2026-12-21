import { clsx } from 'clsx';
import { density } from '../../lib/tokens';

export function Skeleton({ className }: { className?: string }) {
  return <span aria-hidden className={clsx('kk-skeleton block', className)} />;
}

export function TableSkeleton({ rows = 12, columns = 6 }: { rows?: number; columns?: number }) {
  return (
    <div role="status" aria-label="Loading rows" className="divide-y divide-[var(--color-obsidian-800)]">
      {Array.from({ length: rows }, (_, r) => (
        <div key={r} className="flex items-center gap-3 px-3" style={{ height: density.rowHeight }}>
          {Array.from({ length: columns }, (_, c) => (
            <Skeleton
              key={c}
              className={clsx('h-3', c === 0 ? 'w-[22%]' : c === columns - 1 ? 'w-[10%]' : 'w-[14%]')}
            />
          ))}
        </div>
      ))}
      <span className="sr-only">Loading rows from the gateway.</span>
    </div>
  );
}

export function CardSkeleton({ lines = 3 }: { lines?: number }) {
  return (
    <div role="status" className="kk-panel space-y-2.5 p-4">
      <Skeleton className="h-3 w-24" />
      <Skeleton className="h-7 w-32" />
      {Array.from({ length: lines }, (_, i) => (
        <Skeleton key={i} className="h-3 w-full" />
      ))}
      <span className="sr-only">Loading.</span>
    </div>
  );
}
