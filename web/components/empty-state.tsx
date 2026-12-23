import type { ReactNode } from 'react';
import { clsx } from 'clsx';

/**
 * An empty state always names the next move. "No data" is not allowed to ship — the
 * copy guard test fails on it. `nextStep` is required for exactly that reason.
 */
export function EmptyState({
  title,
  nextStep,
  action,
  icon,
  size = 'md',
  className,
}: {
  title: string;
  nextStep: ReactNode;
  action?: ReactNode;
  icon?: ReactNode;
  size?: 'sm' | 'md';
  className?: string;
}) {
  return (
    <div
      className={clsx(
        'flex flex-col items-start gap-2 border border-dashed kk-hairline rounded-[var(--radius-lg)] bg-obsidian-950/40',
        size === 'md' ? 'px-5 py-6' : 'px-4 py-4',
        className,
      )}
    >
      {icon ? (
        <span
          aria-hidden
          className="mb-1 grid size-8 place-items-center rounded-[var(--radius-md)] border kk-hairline bg-obsidian-900 text-silver-400"
        >
          {icon}
        </span>
      ) : null}
      <h3 className={clsx(size === 'md' ? 'text-md' : 'text-base', 'text-parchment')}>{title}</h3>
      <p className="max-w-prose text-sm text-muted">{nextStep}</p>
      {action ? <div className="mt-1.5 flex flex-wrap items-center gap-2">{action}</div> : null}
    </div>
  );
}

/** A read the gateway does not expose yet. Honest, and never a crash. */
export function MissingRead({ what, gapId }: { what: string; gapId?: string }) {
  return (
    <EmptyState
      title={`${what} is not available from this gateway build`}
      nextStep={
        gapId
          ? `The console asks for it at a path the contract does not document (${gapId}). Nothing was invented in its place — the moment the read lands, this panel fills.`
          : 'The gateway answered that this read does not exist yet. Nothing was invented in its place — the moment it lands, this panel fills.'
      }
    />
  );
}
