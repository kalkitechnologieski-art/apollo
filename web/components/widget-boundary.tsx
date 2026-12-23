import { Component } from 'react';
import type { ErrorInfo, ReactNode } from 'react';
import { AlertTriangle } from 'lucide-react';
import { EmptyState } from './empty-state';
import { Button } from './ui/button';

interface WidgetBoundaryProps {
  /** Names the card in the fallback sentence, e.g. "Approvals waiting". */
  what: string;
  children: ReactNode;
  /** Runs alongside the reset so a failed query is refetched, not just re-rendered. */
  onRetry?: () => void;
}

interface WidgetBoundaryState {
  error: Error | null;
}

/**
 * One dashboard card must never own the page. A render error (a payload field the card
 * assumed, a formatter fed undefined) is caught here and replaced by an inline, retryable
 * fallback; every sibling card keeps rendering.
 */
export class WidgetBoundary extends Component<WidgetBoundaryProps, WidgetBoundaryState> {
  override state: WidgetBoundaryState = { error: null };

  static getDerivedStateFromError(error: Error): WidgetBoundaryState {
    return { error };
  }

  override componentDidCatch(error: Error, info: ErrorInfo): void {
    // The boundary is the recovery, not the diagnosis: keep the detail in the console.
    console.error(`[widget:${this.props.what}]`, error, info.componentStack);
  }

  private readonly retry = (): void => {
    this.props.onRetry?.();
    this.setState({ error: null });
  };

  override render(): ReactNode {
    if (!this.state.error) return this.props.children;
    return (
      <EmptyState
        size="sm"
        icon={<AlertTriangle className="size-5" aria-hidden />}
        title={`${this.props.what} could not be displayed`}
        nextStep="This card failed to render, so it was isolated and the rest of the page was kept. Try again; if it keeps failing, the read behind it is the problem."
        action={
          <Button size="xs" onClick={this.retry}>
            Try again
          </Button>
        }
      />
    );
  }
}
