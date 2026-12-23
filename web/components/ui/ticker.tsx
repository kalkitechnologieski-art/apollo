import { clsx } from 'clsx';
import { num } from '../../lib/format';

/**
 * A number that rolls when it changes: the key change remounts the span, which replays the
 * CSS tick. Tabular numerals keep the width fixed, so live counters never shift their row.
 * Pure render of the real value - nothing is eased or invented on the way.
 */
export function Ticker({
  value,
  className,
}: {
  value: number | null | undefined;
  className?: string;
}) {
  return (
    <span key={String(value)} className={clsx('ux-num ux-num-tick', className)}>
      {num(value)}
    </span>
  );
}
