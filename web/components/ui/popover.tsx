import * as Popover from '@radix-ui/react-popover';
import type { ReactNode } from 'react';
import { clsx } from 'clsx';

export function PopoverPanel({
  trigger,
  children,
  align = 'end',
  side = 'bottom',
  panelClassName,
}: {
  trigger: ReactNode;
  children: ReactNode;
  align?: 'start' | 'center' | 'end';
  side?: 'top' | 'bottom' | 'right' | 'left';
  panelClassName?: string;
}) {
  return (
    <Popover.Root>
      <Popover.Trigger asChild>{trigger}</Popover.Trigger>
      <Popover.Portal>
        <Popover.Content
          align={align}
          sideOffset={6}
          className={clsx(
            'kk-panel z-50 max-h-[min(70dvh,32rem)] overflow-y-auto p-2.5',
            'data-[state=open]:animate-none',
            panelClassName,
          )}
        >
          {children}
        </Popover.Content>
      </Popover.Portal>
    </Popover.Root>
  );
}
