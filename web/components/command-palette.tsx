import { useRouter } from 'next/navigation';
import { useEffect, useId, useMemo, useRef, useState } from 'react';
import * as Dialog from '@radix-ui/react-dialog';
import { CornerDownLeft, Search } from 'lucide-react';
import { BUTTON_MATRIX } from '../lib/actions';
import { can } from '../lib/permissions';
import { useControlRunner } from '../hooks/use-action';
import { useSession } from '../hooks/use-permission';

const DESTINATIONS = [
  { label: 'Overview', hint: 'funnel, live counters, taps waiting', href: '/' },
  { label: 'Leads', hint: 'grid, views, bulk stage', href: '/leads' },
  { label: 'Signals', hint: 'rules and the live feed', href: '/signals' },
  { label: 'India radar', hint: 'live PIN collection map', href: '/map' },
  { label: 'Competitors', hint: 'watchlist and visibility', href: '/competitors' },
  { label: 'Lists and views', hint: 'saved selections, CSV export', href: '/lists' },
  { label: 'Collection sessions', hint: 'verify, open screen, pause', href: '/sessions' },
  { label: 'CRM sync', hint: 'sync, reconcile, webhook health', href: '/crm-sync' },
  { label: 'Approvals', hint: 'staged actions awaiting a tap', href: '/taps' },
  { label: 'Settings', hint: 'caps, send window, members, credentials', href: '/settings' },
  { label: 'Password reset', hint: 'request a single-use reset link', href: '/reset' },
  { label: 'Two-step setup', hint: 'enrol an authenticator, recovery codes', href: '/mfa' },
  { label: 'Platform requests', hint: 'approve and suspend organisations', href: '/admin' },
];

interface Item {
  key: string;
  label: string;
  hint: string;
  kind: 'go' | 'run';
  href?: string;
  actionId?: string;
}

/**
 * Cmd/Ctrl+K. Go anywhere, and run any context-free control the role is allowed to run — the
 * palette reads the same matrix as the screens, so a control cannot be reachable by keyboard
 * while hidden from the pointer.
 */
export function CommandPalette({ open, onOpenChange }: { open: boolean; onOpenChange: (next: boolean) => void }) {
  const router = useRouter();
  const runControl = useControlRunner();
  const { role, impersonating } = useSession();
  const activeRole = impersonating?.role ?? role;
  const [query, setQuery] = useState('');
  const [index, setIndex] = useState(0);
  const listRef = useRef<HTMLDivElement>(null);
  const listId = useId();
  const optionId = (i: number) => `${listId}-option-${i}`;

  const items = useMemo<Item[]>(() => {
    const runnable = BUTTON_MATRIX.filter((spec) => !spec.params?.length && spec.verb !== 'GET').map<Item>(
      (spec) => ({
        key: `run:${spec.id}`,
        label: spec.label,
        hint: `${spec.verb} ${spec.path} · ${spec.stage}`,
        kind: 'run',
        actionId: spec.id,
      }),
    );
    const going = DESTINATIONS.map<Item>((d) => ({
      key: `go:${d.href}`,
      label: d.label,
      hint: d.hint,
      kind: 'go',
      href: d.href,
    }));
    const needle = query.trim().toLowerCase();
    const all = [...going, ...runnable];
    if (!needle) return all.slice(0, 40);
    return all.filter((item) => `${item.label} ${item.hint}`.toLowerCase().includes(needle)).slice(0, 40);
  }, [query]);

  useEffect(() => setIndex(0), [query]);

  // Arrow keys must keep the highlighted row visible in a 52dvh list.
  useEffect(() => {
    const node = listRef.current?.querySelector<HTMLElement>(`[data-index="${index}"]`);
    node?.scrollIntoView({ block: 'nearest' });
  }, [index]);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k') {
        event.preventDefault();
        onOpenChange(!open);
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open, onOpenChange]);

  const activate = async (item: Item) => {
    onOpenChange(false);
    if (item.kind === 'go' && item.href) {
      router.push(item.href);
      return;
    }
    if (item.actionId) await runControl(item.actionId, { invalidate: [['leads'], ['taps'], ['signals']] });
  };

  return (
    <Dialog.Root open={open} onOpenChange={onOpenChange}>
      <Dialog.Portal>
        <Dialog.Overlay className="ux-overlay fixed inset-0 z-[70] bg-obsidian-950/72 backdrop-blur-[6px]" />
        <Dialog.Content
          aria-describedby={undefined}
          onKeyDown={(event) => {
            if (event.key === 'ArrowDown') {
              event.preventDefault();
              setIndex((i) => Math.min(items.length - 1, i + 1));
            } else if (event.key === 'ArrowUp') {
              event.preventDefault();
              setIndex((i) => Math.max(0, i - 1));
            } else if (event.key === 'Enter') {
              event.preventDefault();
              const item = items[index];
              if (item) void activate(item);
            }
          }}
          className="kk-panel ux-palette fixed left-1/2 top-[14dvh] z-[71] w-[min(38rem,calc(100vw-2rem))] -translate-x-1/2 overflow-hidden p-0 shadow-[var(--shadow-pop)]"
        >
          <Dialog.Title className="sr-only">Command palette</Dialog.Title>
          <div className="flex items-center gap-2 border-b kk-hairline px-3.5 py-2.5">
            <Search className="size-4 text-faint" aria-hidden />
            <input
              autoFocus
              value={query}
              onChange={(event) => setQuery(event.target.value)}
              placeholder="Go to a screen, or run a control"
              aria-label="Search screens and controls"
              role="combobox"
              aria-expanded
              aria-controls={listId}
              aria-activedescendant={items[index] ? optionId(index) : undefined}
              aria-autocomplete="list"
              className="w-full bg-transparent text-base text-parchment placeholder:text-faint focus:outline-none"
            />
            <kbd className="kk-num rounded border border-obsidian-600 px-1.5 py-0.5 text-2xs text-faint">esc</kbd>
          </div>
          <div id={listId} ref={listRef} role="listbox" aria-label="Results" className="max-h-[52dvh] overflow-y-auto p-1.5">
            {items.length === 0 ? (
              <p className="px-2.5 py-6 text-sm text-muted">
                Nothing matches “{query}”. Controls that need a selected row are only offered from that row.
              </p>
            ) : (
              items.map((item, i) => {
                const spec = item.actionId ? BUTTON_MATRIX.find((s) => s.id === item.actionId) : undefined;
                const blocked = spec ? !can(activeRole, spec.capability) : false;
                return (
                  <button
                    key={item.key}
                    id={optionId(i)}
                    data-index={i}
                    type="button"
                    role="option"
                    aria-selected={i === index}
                    disabled={blocked}
                    onMouseEnter={() => setIndex(i)}
                    onClick={() => void activate(item)}
                    className={
                      i === index
                        ? 'flex w-full items-center gap-3 rounded-[var(--radius-sm)] bg-obsidian-800 px-2.5 py-2 text-left shadow-[inset_0_0_0_1px_rgb(205_212_223/0.1)]'
                        : 'flex w-full items-center gap-3 rounded-[var(--radius-sm)] px-2.5 py-2 text-left hover:bg-obsidian-800'
                    }
                  >
                    <span className="kk-label w-8 shrink-0 text-faint">{item.kind === 'go' ? 'go' : 'run'}</span>
                    <span className="min-w-0 flex-1">
                      <span className="block truncate text-sm text-parchment">{item.label}</span>
                      <span className="kk-num block truncate text-2xs text-faint">{item.hint}</span>
                    </span>
                    {blocked ? (
                      <span className="text-2xs text-verdict-warn">role cannot</span>
                    ) : i === index ? (
                      <CornerDownLeft className="size-3.5 shrink-0 text-silver-300" aria-hidden />
                    ) : null}
                  </button>
                );
              })
            )}
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
