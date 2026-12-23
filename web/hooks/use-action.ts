import { useQueryClient } from '@tanstack/react-query';
import { useCallback, useRef, useState } from 'react';
import { ApiError } from '../lib/api';
import { matrixById, type ButtonSpec } from '../lib/actions';
import { invokeAction } from '../lib/invoke';
import { can, deniedBecause } from '../lib/permissions';
import { dismissToast, pushToast, updateToast } from '../lib/toast';
import { useSession } from './use-permission';
import type { Role } from '../types/api';

export interface RunArgs {
  params?: Record<string, string | undefined>;
  body?: Record<string, unknown>;
  query?: Record<string, string | number | boolean | undefined>;
  /** Applied before the request leaves. Must return an exact undo. */
  optimistic?: () => () => void;
  /** Query prefixes invalidated whether the call lands or not. */
  invalidate?: readonly (readonly string[])[];
  /** Overrides the matrix copy, e.g. "Approve and send to 1 recipient". */
  success?: string;
  /** Suppresses the matrix toast when the caller renders its own result state. */
  quiet?: boolean;
}

function jobRef(value: unknown): string | undefined {
  if (value && typeof value === 'object' && 'job_id' in value) {
    return String((value as { job_id: unknown }).job_id);
  }
  return undefined;
}

function effectiveRole(role: Role | null, impersonatingRole?: Role): Role | null {
  return impersonatingRole ?? role;
}

/**
 * The optimistic engine behind every named control: apply the local patch, send the documented
 * request, then settle the same toast on the real result — or undo the patch verbatim and show a
 * sentence the client can act on. Permission is checked here as well as in the render, so a
 * keyboard path cannot bypass the table that pairs with the gateway's 403.
 */
export function useControlRunner() {
  const queryClient = useQueryClient();
  const { role, impersonating } = useSession();
  const activeRole = effectiveRole(role, impersonating?.role);
  const counter = useRef(0);

  return useCallback(
    async <T = unknown,>(id: string, args: RunArgs = {}): Promise<T | null> => {
      const spec: ButtonSpec | undefined = matrixById.get(id);
      if (!spec) return null;

      if (!can(activeRole, spec.capability)) {
        pushToast({
          id: `${id}-denied`,
          tone: 'warn',
          title: 'Not allowed',
          body: deniedBecause(activeRole, spec.capability),
        });
        return null;
      }

      counter.current += 1;
      const toastId = `${id}-${counter.current}`;
      if (!args.quiet) {
        pushToast({
          id: toastId,
          tone: 'neutral',
          title: spec.async ? 'Started' : 'Applying',
          body: spec.async ? 'Waiting for the worker to report back.' : undefined,
          pending: true,
          ttlMs: 0,
        });
      }

      let undo: (() => void) | null = null;
      try {
        undo = args.optimistic?.() ?? null;
        const result = (await invokeAction(id, args)) as T;
        for (const prefix of args.invalidate ?? []) {
          void queryClient.invalidateQueries({ queryKey: prefix as string[] });
        }
        if (!args.quiet) {
          updateToast(toastId, {
            tone: 'good',
            pending: false,
            title: spec.async ? 'Job accepted' : 'Done',
            body: args.success ?? spec.success,
            ref: jobRef(result),
            ttlMs: 4500,
          });
        }
        // A decided approval must not leave its "Approval waiting" toast behind forever.
        if ((id === 'taps.approve' || id === 'taps.reject') && args.params?.id) {
          dismissToast(`tap-${args.params.id}`);
        }
        return result;
      } catch (error) {
        undo?.();
        for (const prefix of args.invalidate ?? []) {
          void queryClient.invalidateQueries({ queryKey: prefix as string[] });
        }
        if ((error as Error)?.name === 'AbortError') return null;
        const message =
          error instanceof ApiError ? error.plain : ((error as Error)?.message ?? 'The request failed.');
        if (!args.quiet) {
          updateToast(toastId, {
            tone: error instanceof ApiError && error.kind === 'permission' ? 'warn' : 'bad',
            pending: false,
            title:
              error instanceof ApiError && error.kind === 'permission'
                ? 'Not allowed'
                : 'Change rolled back',
            body: message,
            ref: error instanceof ApiError ? error.requestId || undefined : undefined,
            ttlMs: 8000,
          });
        }
        return null;
      }
    },
    [activeRole, queryClient],
  );
}

/** Bound to one matrix row: the common case of a single control on a row, a card or a form. */
export function useAction(id: string) {
  const runControl = useControlRunner();
  const spec = matrixById.get(id);
  const { role, impersonating } = useSession();
  const activeRole = impersonating?.role ?? role;
  const allowed = spec ? can(activeRole, spec.capability) : false;
  const [pending, setPending] = useState(false);

  const run = useCallback(
    async <T = unknown,>(args: RunArgs = {}): Promise<T | null> => {
      setPending(true);
      try {
        return await runControl<T>(id, args);
      } finally {
        setPending(false);
      }
    },
    [id, runControl],
  );

  return {
    spec,
    run,
    isPending: pending,
    allowed,
    reason: spec ? deniedBecause(activeRole, spec.capability) : '',
  };
}
