'use client';

import * as Tabs from '@radix-ui/react-tabs';
import type { CSSProperties, ReactNode } from 'react';
import { clsx } from 'clsx';

export interface TabItem {
  value: string;
  label: string;
  icon?: ReactNode;
}

/**
 * Radix tabs for semantics (roving focus, arrow keys, aria-controls) with a pure-CSS spring
 * indicator: equal-width triggers, so the pill slides by translateX alone and never measures
 * the DOM. GPU-only, and it collapses under prefers-reduced-motion like the rest of ux-*.
 */
export function SegmentedTabs({
  items,
  value,
  onValueChange,
  children,
  className,
  label = 'Sections',
}: {
  items: TabItem[];
  value: string;
  onValueChange: (next: string) => void;
  children: ReactNode;
  className?: string;
  label?: string;
}) {
  const index = Math.max(
    0,
    items.findIndex((item) => item.value === value),
  );
  const style = {
    '--ux-tabs-count': items.length,
    '--ux-tabs-index': index,
  } as CSSProperties;

  return (
    <Tabs.Root value={value} onValueChange={onValueChange} className={className}>
      <Tabs.List className="ux-tabs-list" style={style} aria-label={label}>
        <span aria-hidden className="ux-tabs-indicator" />
        {items.map((item) => (
          <Tabs.Trigger key={item.value} value={item.value} className={clsx('ux-tabs-trigger', 'ux-press')}>
            {item.icon}
            {item.label}
          </Tabs.Trigger>
        ))}
      </Tabs.List>
      {children}
    </Tabs.Root>
  );
}

export const TabsContent = Tabs.Content;
