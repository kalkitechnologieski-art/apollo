import { AlertTriangle, Check, ShieldAlert, X } from 'lucide-react';
import { clsx } from 'clsx';
import { dismissToast, useToastStore, type ToastTone } from '../lib/toast';

const TONE_STYLE: Record<ToastTone, string> = {
  neutral: 'border-obsidian-600',
  good: 'border-verdict-yes/50',
  bad: 'border-verdict-no/55',
  warn: 'border-verdict-warn/55',
  tap: 'border-gold-500/70',
};

const TONE_ICON: Record<ToastTone, React.ReactNode> = {
  neutral: null,
  good: <Check className="size-3.5 text-verdict-yes" aria-hidden />,
  bad: <AlertTriangle className="size-3.5 text-verdict-no" aria-hidden />,
  warn: <AlertTriangle className="size-3.5 text-verdict-warn" aria-hidden />,
  tap: <ShieldAlert className="size-3.5 text-gold-500" aria-hidden />,
};

export function ToastHost() {
  const toasts = useToastStore();

  return (
    <div
      aria-live="polite"
      aria-relevant="additions text"
      className="ux-toast-host pointer-events-none fixed right-4 z-[60] flex w-[min(24rem,calc(100vw-2rem))] flex-col gap-2"
    >
      {toasts.map((toast) => (
        <article
          key={toast.id}
          className={clsx(
            'kk-panel ux-toast pointer-events-auto border bg-obsidian-850/95 px-3.5 py-3 shadow-[var(--shadow-pop)] backdrop-blur-xl',
            TONE_STYLE[toast.tone],
          )}
        >
          <div className="flex items-start gap-2.5">
            <span className="mt-0.5 flex size-4 shrink-0 items-center justify-center">
              {toast.pending ? (
                <span
                  aria-hidden
                  className="size-2 animate-[var(--animate-breathe)] rounded-full bg-gold-500"
                />
              ) : (
                TONE_ICON[toast.tone]
              )}
            </span>
            <div className="min-w-0 flex-1">
              <h4 className="text-sm font-medium text-parchment">{toast.title}</h4>
              {toast.body ? <p className="mt-0.5 text-2xs leading-relaxed text-muted">{toast.body}</p> : null}
              {toast.ref ? (
                <p className="kk-num mt-1 text-2xs text-faint">ref {toast.ref.slice(0, 18)}</p>
              ) : null}
            </div>
            <button
              type="button"
              onClick={() => dismissToast(toast.id)}
              aria-label={`Dismiss: ${toast.title}`}
              className="-mr-1 -mt-1 rounded-[var(--radius-sm)] p-1 text-faint hover:bg-obsidian-800 hover:text-parchment"
            >
              <X className="size-3.5" aria-hidden />
            </button>
          </div>
        </article>
      ))}
    </div>
  );
}
