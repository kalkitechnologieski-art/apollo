'use client';

import { useEffect } from 'react';
import { EmptyState } from '../../components/empty-state';
import { Button } from '../../components/ui/button';

/**
 * Route-level net for the console segment. A page that throws still leaves the shell and the
 * navigation usable: this renders inside the layout with a reset instead of the bare Next
 * "This page couldn't load" screen.
 */
export default function ConsoleError({ error, reset }: { error: Error & { digest?: string }; reset: () => void }) {
  useEffect(() => {
    console.error('[console]', error);
  }, [error]);

  return (
    <div className="mx-auto max-w-2xl py-8">
      <EmptyState
        title="This screen could not be displayed"
        nextStep="The rest of the console is still running. Try again; if it keeps failing, the request behind it is the problem and the request id in the console log is the join key."
        action={
          <Button size="sm" onClick={reset}>
            Try again
          </Button>
        }
      />
    </div>
  );
}
