'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  flexRender,
  getCoreRowModel,
  useReactTable,
  type ColumnDef,
  type VisibilityState,
} from '@tanstack/react-table';
import { useVirtualizer } from '@tanstack/react-virtual';
import { Columns3 } from 'lucide-react';
import { clsx } from 'clsx';
import { density } from '../lib/tokens';
import { num } from '../lib/format';
import { Button } from './ui/button';
import { PopoverPanel } from './ui/popover';
import { TableSkeleton } from './ui/skeleton';

export interface KalkiTableProps<T> {
  rows: T[];
  columns: ColumnDef<T>[];
  getId: (row: T) => string;
  /** Accessible name for the grid, e.g. "Signal rules". */
  label: string;
  /** Noun in the status line, e.g. "rules" reads "40 of 612 rules loaded". Defaults to "leads". */
  rowNoun?: string;
  /** Opens the row detail surface. Also bound to Enter on a focused row. */
  onOpenRow?: (row: T) => void;
  selected?: ReadonlySet<string>;
  onToggleRow?: (id: string, on: boolean) => void;
  onToggleAll?: (on: boolean) => void;
  loading?: boolean;
  hasNextPage?: boolean;
  fetchNextPage?: () => void;
  loadingMore?: boolean;
  /** Controlled column visibility; the caller owns persistence so saved views can override it. */
  columnVisibility?: VisibilityState;
  onColumnVisibilityChange?: (next: VisibilityState) => void;
  toolbarRight?: React.ReactNode;
  empty?: React.ReactNode;
  /** Row count reported in the status line; falls back to rows.length. */
  total?: number | null;
  rowSummary?: (row: T) => string;
}

/**
 * Column ids a saved view can name, in grid order: explicit `id`, else the string `accessorKey`.
 * The select column is added internally and is never part of a view.
 */
export function tableColumnIds<T>(columns: ColumnDef<T>[]): string[] {
  const ids: string[] = [];
  for (const def of columns) {
    const keyed = def as { id?: unknown; accessorKey?: unknown };
    const id = typeof keyed.id === 'string' ? keyed.id : typeof keyed.accessorKey === 'string' ? keyed.accessorKey : null;
    if (id) ids.push(id);
  }
  return ids;
}

/**
 * The lead grid: TanStack Table v8 for the row model and column visibility, the v3 virtualizer for
 * 10k rows, a roving tabindex so the grid is operable without a mouse, and a scroll sentinel that pages.
 */
export function KalkiTable<T>({
  rows,
  columns,
  getId,
  label,
  rowNoun = 'leads',
  onOpenRow,
  selected,
  onToggleRow,
  onToggleAll,
  loading,
  hasNextPage,
  fetchNextPage,
  loadingMore,
  columnVisibility,
  onColumnVisibilityChange,
  toolbarRight,
  empty,
  total,
  rowSummary,
}: KalkiTableProps<T>) {
  const [internalVisibility, setInternalVisibility] = useState<VisibilityState>({});
  const [activeRow, setActiveRow] = useState(0);
  const scrollRef = useRef<HTMLDivElement>(null);

  const visibility = columnVisibility ?? internalVisibility;

  const setVisibility = useCallback(
    (updater: VisibilityState | ((prev: VisibilityState) => VisibilityState)) => {
      const next = typeof updater === 'function' ? (updater as (prev: VisibilityState) => VisibilityState)(visibility) : updater;
      if (columnVisibility) onColumnVisibilityChange?.(next);
      else setInternalVisibility(next);
    },
    [columnVisibility, onColumnVisibilityChange, visibility],
  );

  const selectColumn = useMemo<ColumnDef<T>>(
    () => ({
      id: '__select',
      size: 34,
      header: () => (
        <input
          type="checkbox"
          aria-label={`Select every ${rowNoun.replace(/s$/, '')} loaded in this grid`}
          checked={Boolean(selected?.size) && selected?.size === rows.length}
          ref={(el) => {
            if (el) el.indeterminate = Boolean(selected?.size) && (selected?.size ?? 0) < rows.length;
          }}
          onChange={(event) => onToggleAll?.(event.target.checked)}
          className="size-3.5 accent-[var(--color-gold-500)]"
        />
      ),
      cell: ({ row }) => {
        const id = getId(row.original);
        return (
          <input
            type="checkbox"
            aria-label={`Select ${rowSummary?.(row.original) ?? id}`}
            checked={Boolean(selected?.has(id))}
            onChange={(event) => onToggleRow?.(id, event.target.checked)}
            className="size-3.5 accent-[var(--color-gold-500)]"
          />
        );
      },
    }),
    [getId, onToggleAll, onToggleRow, rowNoun, rowSummary, rows.length, selected],
  );

  const allColumns = useMemo<ColumnDef<T>[]>(
    () => (onToggleRow ? [selectColumn, ...columns] : columns),
    [columns, onToggleRow, selectColumn],
  );

  const table = useReactTable({
    data: rows,
    columns: allColumns,
    state: { columnVisibility: visibility },
    onColumnVisibilityChange: setVisibility,
    getCoreRowModel: getCoreRowModel(),
    getRowId: (row) => getId(row),
  });

  const flat = table.getRowModel().rows;
  const rowVirtualizer = useVirtualizer({
    count: flat.length,
    getScrollElement: () => scrollRef.current,
    estimateSize: () => density.rowHeight,
    overscan: density.overscan,
  });

  useEffect(() => {
    if (activeRow > flat.length - 1) setActiveRow(Math.max(0, flat.length - 1));
  }, [activeRow, flat.length]);

  const items = rowVirtualizer.getVirtualItems();
  const tailIndex = items.length > 0 ? (items[items.length - 1]?.index ?? 0) : 0;

  // Paging is triggered from an effect, never during render, so a fast scroll cannot loop.
  useEffect(() => {
    if (!hasNextPage || loadingMore || flat.length === 0) return;
    if (tailIndex >= flat.length - 25) void fetchNextPage?.();
  }, [fetchNextPage, flat.length, hasNextPage, loadingMore, tailIndex]);

  const visibleLeaf = table.getVisibleLeafColumns();
  const headersById = new Map(table.getFlatHeaders().map((header) => [header.column.id, header]));

  return (
    <div className="kk-panel overflow-hidden">
      <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-2 border-b kk-hairline px-3 py-2">
        <p role="status" className="kk-num text-2xs text-muted">
          {num(rows.length)} of {total === null || total === undefined ? 'an unknown number of' : num(total)} {rowNoun} loaded
          {loadingMore ? ' · loading more' : ''}
        </p>
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <PopoverPanel
            panelClassName="w-60"
            trigger={
              <Button variant="quiet" size="xs" icon={<Columns3 className="size-3.5" aria-hidden />}>
                Choose columns
              </Button>
            }
          >
            <p className="kk-label px-1 pb-1.5">Columns</p>
            <ul className="space-y-0.5">
              {table
                .getAllLeafColumns()
                .filter((column) => column.id !== '__select')
                .map((column) => (
                  <li key={column.id}>
                    <label className="flex items-center gap-2 rounded-[var(--radius-sm)] px-1.5 py-1 text-sm text-parchment-dim hover:bg-obsidian-800">
                      <input
                        type="checkbox"
                        checked={column.getIsVisible()}
                        onChange={column.getToggleVisibilityHandler()}
                        className="size-3.5 accent-[var(--color-gold-500)]"
                      />
                      {typeof column.columnDef.header === 'string' ? column.columnDef.header : column.id}
                    </label>
                  </li>
                ))}
            </ul>
          </PopoverPanel>
          {toolbarRight}
        </div>
      </div>

      {loading ? (
        <TableSkeleton rows={14} columns={Math.min(7, visibleLeaf.length || 6)} />
      ) : rows.length === 0 ? (
        <div className="p-4">{empty}</div>
      ) : (
        <div
          ref={scrollRef}
          className="ux-dense relative max-h-[calc(100dvh-20rem)] min-h-[24rem] overflow-auto overscroll-contain lg:max-h-[calc(100dvh-17rem)]"
          onKeyDown={(event) => {
            // Keys pressed inside a cell control (checkbox, action button, link) belong to it,
            // not to the grid's roving row cursor.
            if ((event.target as HTMLElement).closest('input, button, a, select, textarea')) return;
            if (event.key === 'ArrowDown') {
              event.preventDefault();
              setActiveRow((i) => Math.min(flat.length - 1, i + 1));
            } else if (event.key === 'ArrowUp') {
              event.preventDefault();
              setActiveRow((i) => Math.max(0, i - 1));
            } else if (event.key === 'PageDown') {
              event.preventDefault();
              setActiveRow((i) => Math.min(flat.length - 1, i + 20));
            } else if (event.key === 'PageUp') {
              event.preventDefault();
              setActiveRow((i) => Math.max(0, i - 20));
            } else if (event.key === 'Home') {
              event.preventDefault();
              setActiveRow(0);
            } else if (event.key === 'End') {
              event.preventDefault();
              setActiveRow(flat.length - 1);
            } else if (event.key === 'Enter') {
              const row = flat[activeRow];
              if (row) onOpenRow?.(row.original);
            } else if (event.key === ' ') {
              const row = flat[activeRow];
              if (row && onToggleRow) {
                event.preventDefault();
                const id = getId(row.original);
                onToggleRow(id, !selected?.has(id));
              }
            }
          }}
        >
          <div
            role="grid"
            aria-rowcount={(total ?? flat.length) + 1}
            aria-colcount={visibleLeaf.length}
            aria-multiselectable={onToggleRow ? true : undefined}
            tabIndex={0}
            aria-label={label}
            className="relative outline-offset-[-2px]"
          >
            <div
              role="rowgroup"
              className="sticky top-0 z-10 grid border-b kk-hairline bg-obsidian-850/95 backdrop-blur-sm"
              style={{ gridTemplateColumns: gridTemplate(visibleLeaf) }}
            >
              {visibleLeaf.map((column, index) => {
                const header = headersById.get(column.id);
                return (
                  <div
                    key={column.id}
                    role="columnheader"
                    aria-colindex={index + 1}
                    className="kk-label truncate px-2.5 py-2"
                    style={{ textAlign: numericColumn(column.id) ? 'right' : 'left' }}
                  >
                    {header ? flexRender(header.column.columnDef.header, header.getContext()) : column.id}
                  </div>
                );
              })}
            </div>

            <div role="rowgroup" style={{ height: rowVirtualizer.getTotalSize(), position: 'relative' }}>
              {items.map((virtualRow) => {
                const row = flat[virtualRow.index];
                if (!row) return null;
                const isActive = virtualRow.index === activeRow;
                const id = getId(row.original);
                return (
                  <div
                    key={id}
                    role="row"
                    // Row 1 of the grid is the header group, so data rows start at index 2.
                    aria-rowindex={virtualRow.index + 2}
                    aria-selected={Boolean(selected?.has(id))}
                    data-index={virtualRow.index}
                    ref={rowVirtualizer.measureElement}
                    tabIndex={isActive ? 0 : -1}
                    onFocus={() => setActiveRow(virtualRow.index)}
                    onClick={(event) => {
                      // A checkbox, button or link inside a cell owns the click; the row must not
                      // also open the drawer underneath it.
                      if ((event.target as HTMLElement).closest('input, button, a, select, textarea')) return;
                      onOpenRow?.(row.original);
                    }}
                    className={clsx(
                      'absolute inset-x-0 grid items-center border-b border-[var(--color-obsidian-800)] px-0 transition-colors',
                      isActive && 'bg-obsidian-800/70',
                      selected?.has(id) && 'bg-gold-500/8',
                      onOpenRow && 'cursor-pointer hover:bg-obsidian-800',
                    )}
                    style={{
                      transform: `translateY(${virtualRow.start}px)`,
                      height: density.rowHeight,
                      gridTemplateColumns: gridTemplate(visibleLeaf),
                    }}
                  >
                    {row.getVisibleCells().map((cell, index) => (
                      <div
                        key={cell.id}
                        role="gridcell"
                        aria-colindex={index + 1}
                        className={clsx(
                          'truncate px-2.5 text-sm text-parchment-dim',
                          numericColumn(cell.column.id) && 'kk-num text-right',
                        )}
                        title={typeof cell.getValue() === 'string' ? (cell.getValue() as string) : undefined}
                      >
                        {flexRender(cell.column.columnDef.cell, cell.getContext())}
                      </div>
                    ))}
                  </div>
                );
              })}
            </div>
          </div>
          {loadingMore ? (
            <div className="sticky bottom-0 border-t kk-hairline bg-obsidian-850/95 px-3 py-1.5">
              <TableSkeleton rows={2} columns={4} />
            </div>
          ) : null}
        </div>
      )}
    </div>
  );
}

const NUMERIC = new Set(['consumer_score', 'signal_count', 'enrichment_stage', 'pin_code', 'row_count', 'hits_24h', 'signals_24h', 'consumers', 'signals_1h', 'collected_24h', 'leads_total', 'seats_used', 'seats_limit', 'done', 'total', 'recipients', 'confidence', 'ram_peak_mb', 'pending', 'drift', 'mirrored']);

function numericColumn(id: string): boolean {
  return NUMERIC.has(id);
}

function gridTemplate(
  columns: { id: string; columnDef: { size?: number } }[],
): string {
  return columns
    .map((column) => {
      if (column.id === '__select') return '34px';
      const declared = column.columnDef.size;
      // Columns without a declared size share the width; declared ones keep their exact px so
      // numeric columns stay aligned as the viewport changes.
      return declared ? `${declared}px` : 'minmax(7rem,1fr)';
    })
    .join(' ');
}
