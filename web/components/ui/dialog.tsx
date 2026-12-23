import * as Dialog from '@radix-ui/react-dialog';
import { X } from 'lucide-react';
import type { ReactNode } from 'react';
import { clsx } from 'clsx';
import { IconButton } from './button';

/**
 * Both dialogs and the lead drawer are Radix dialogs: focus trap, Esc, aria-modal and a
 * restored trigger come from Radix rather than from us.
 */
export function Modal({
  open,
  onOpenChange,
  title,
  description,
  children,
  footer,
  width = 'max-w-lg',
}: {
  open: boolean;
  onOpenChange: (next: boolean) => void;
  title: string;
  description?: ReactNode;
  children: ReactNode;
  footer?: ReactNode;
  width?: string;
}) {
  return (
    <Dialog.Root open={open} onOpenChange={onOpenChange}>
      <Dialog.Portal>
        <Dialog.Overlay className="ux-overlay fixed inset-0 z-50 bg-obsidian-950/72 backdrop-blur-[6px]" />
        <Dialog.Content
          className={clsx(
            'kk-panel ux-modal fixed left-1/2 top-1/2 z-50 w-[calc(100vw-2rem)] -translate-x-1/2 -translate-y-1/2 shadow-[var(--shadow-pop)]',
            'max-h-[min(86dvh,46rem)] overflow-y-auto p-5 pb-[max(1.25rem,env(safe-area-inset-bottom))]',
            width,
          )}
        >
          <div className="mb-4 flex items-start justify-between gap-4">
            <div>
              <Dialog.Title className="text-lg">{title}</Dialog.Title>
              {description ? (
                <Dialog.Description className="mt-1 text-sm text-muted">{description}</Dialog.Description>
              ) : null}
            </div>
            <IconButton label="Close" onClick={() => onOpenChange(false)} className="ux-tap border-transparent">
              <X className="size-4" aria-hidden />
            </IconButton>
          </div>
          {children}
          {footer ? <div className="mt-5 flex flex-wrap items-center justify-end gap-2 border-t kk-hairline pt-4">{footer}</div> : null}
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

export function Drawer({
  open,
  onOpenChange,
  title,
  subtitle,
  children,
  aside,
}: {
  open: boolean;
  onOpenChange: (next: boolean) => void;
  title: ReactNode;
  subtitle?: ReactNode;
  children: ReactNode;
  aside?: ReactNode;
}) {
  return (
    <Dialog.Root open={open} onOpenChange={onOpenChange}>
      <Dialog.Portal>
        <Dialog.Overlay className="ux-overlay fixed inset-0 z-40 bg-obsidian-950/70 backdrop-blur-sm" />
        <Dialog.Content
          aria-describedby={undefined}
          className={clsx(
            'ux-drawer fixed right-0 top-0 z-50 flex h-dvh w-full max-w-[58rem] flex-col border-l kk-hairline bg-[linear-gradient(180deg,var(--color-obsidian-850),var(--color-obsidian-900))]',
            'shadow-[var(--shadow-pop)]',
          )}
        >
          <div className="flex items-start justify-between gap-4 border-b kk-hairline px-5 py-4 pt-[max(1rem,env(safe-area-inset-top))]">
            <div className="min-w-0">
              <Dialog.Title className="truncate text-lg">{title}</Dialog.Title>
              {subtitle ? <div className="mt-0.5 text-sm text-muted">{subtitle}</div> : null}
            </div>
            <div className="flex items-center gap-2">
              {aside}
              <IconButton label="Close lead" onClick={() => onOpenChange(false)} className="ux-tap border-transparent">
                <X className="size-4" aria-hidden />
              </IconButton>
            </div>
          </div>
          <div className="min-h-0 flex-1 overflow-y-auto px-5 py-4 pb-[max(1rem,env(safe-area-inset-bottom))]">{children}</div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
