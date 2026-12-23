import { useEffect, useRef, useState } from 'react';
import { Check } from 'lucide-react';
import { clsx } from 'clsx';
import { matrixById } from '../lib/actions';
import { useAction } from '../hooks/use-action';
import { usePermission } from '../hooks/use-permission';
import { Button } from './ui/button';
import { Modal } from './ui/dialog';

export interface ActionButtonProps {
  /** id from BUTTON_MATRIX — the label, verb and path all come from the same row. */
  action: string;
  params?: Record<string, string | undefined>;
  body?: Record<string, unknown>;
  query?: Record<string, string | number | boolean | undefined>;
  /** Appended to the matrix label for specifics: "Approve and send" + " to 1 recipient". */
  detail?: string;
  variant?: 'primary' | 'outline' | 'ghost' | 'danger' | 'quiet';
  size?: 'xs' | 'sm' | 'md';
  icon?: React.ReactNode;
  /** A page-level reason the control cannot run right now, e.g. no rows selected. */
  blocked?: string | null;
  /** Nothing to save / nothing selected. Kept separate from permission so the hint stays honest. */
  disabled?: boolean;
  optimistic?: () => () => void;
  invalidate?: readonly (readonly string[])[];
  onDone?: (result: unknown) => void;
  /** Overrides the matrix success copy, e.g. a result-specific sentence. */
  success?: string;
  /** Keeps the accessible name but collapses the visible label to the icon under 640px. */
  iconOnlyOnMobile?: boolean;
  className?: string;
}

/**
 * The only way a named control reaches the network. It takes its accessible name, verb and path
 * from the matrix row, refuses when the role lacks the capability (which is the same table the
 * gateway enforces with a 403), and demands a stated-consequence dialog where the row carries one.
 */
export function ActionButton({
  action,
  params,
  body,
  query,
  detail,
  variant = 'outline',
  size = 'sm',
  icon,
  blocked,
  disabled,
  optimistic,
  invalidate,
  onDone,
  success,
  iconOnlyOnMobile,
  className,
}: ActionButtonProps) {
  const spec = matrixById.get(action);
  const { run, isPending } = useAction(action);
  const { can, reason } = usePermission();
  const [confirming, setConfirming] = useState(false);
  // The tail of the morph: press -> spinner -> drawn checkmark, then back to normal.
  const [settled, setSettled] = useState(false);
  const settleTimer = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => () => {
    if (settleTimer.current) clearTimeout(settleTimer.current);
  }, []);

  if (!spec) return null;

  const name = detail ? `${spec.label} ${detail}` : spec.label;
  const allowed = can(spec.capability);
  const hint = !allowed ? reason(spec.capability) : (blocked ?? null);

  const fire = async () => {
    const result = await run({ params, body, query, optimistic, invalidate, success });
    if (result !== null) {
      setSettled(true);
      if (settleTimer.current) clearTimeout(settleTimer.current);
      settleTimer.current = setTimeout(() => setSettled(false), 1400);
      onDone?.(result);
    }
  };

  return (
    <>
      <Button
        type="button"
        variant={variant}
        size={size}
        icon={
          settled ? (
            <svg viewBox="0 0 16 16" className="ux-check size-3.5 text-verdict-yes" fill="none" aria-hidden>
              <path d="M3 8.5 6.5 12 13 4.5" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" />
            </svg>
          ) : (
            icon
          )
        }
        pending={isPending}
        disabled={!allowed || Boolean(blocked) || Boolean(disabled)}
        title={hint ?? undefined}
        aria-label={iconOnlyOnMobile ? name : undefined}
        aria-describedby={hint ? `${action}-hint` : undefined}
        className={clsx(className)}
        onClick={() => {
          if (spec.confirm) setConfirming(true);
          else void fire();
        }}
      >
        {iconOnlyOnMobile ? <span className="max-sm:sr-only">{name}</span> : name}
      </Button>
      {hint ? (
        <span id={`${action}-hint`} className="sr-only">
          {hint}
        </span>
      ) : null}
      {spec.confirm ? (
        <Modal
          open={confirming}
          onOpenChange={setConfirming}
          title={spec.label}
          description={spec.confirm}
          footer={
            <>
              <Button variant="ghost" onClick={() => setConfirming(false)}>
                Not now
              </Button>
              <Button
                variant={spec.capability === 'tap.approve' ? 'primary' : 'danger'}
                onClick={() => {
                  setConfirming(false);
                  void fire();
                }}
              >
                {spec.label}
              </Button>
            </>
          }
        >
          <p className="text-sm text-parchment-dim">
            The gateway writes who ran this, when and against which record. This control changes your own
            workspace; it never sends, publishes or spends anything.
          </p>
        </Modal>
      ) : null}
    </>
  );
}
