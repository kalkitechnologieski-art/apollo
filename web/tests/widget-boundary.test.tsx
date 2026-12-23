import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { WidgetBoundary } from '../components/widget-boundary';

let explode = true;

function Flaky() {
  if (explode) throw new Error('boom');
  return <p>card content is back</p>;
}

afterEach(() => {
  explode = true;
});

describe('WidgetBoundary', () => {
  it('isolates a render error, offers retry, and recovers when the retry succeeds', async () => {
    const onRetry = vi.fn(() => {
      explode = false;
    });
    // React reports the caught error; the boundary is the expected recovery here.
    const logged = vi.spyOn(console, 'error').mockImplementation(() => {});

    render(
      <WidgetBoundary what="Approvals waiting" onRetry={onRetry}>
        <Flaky />
      </WidgetBoundary>,
    );

    expect(screen.getByText('Approvals waiting could not be displayed')).toBeInTheDocument();

    await userEvent.click(screen.getByRole('button', { name: 'Try again' }));

    expect(onRetry).toHaveBeenCalledTimes(1);
    expect(screen.getByText('card content is back')).toBeInTheDocument();
    logged.mockRestore();
  });

  it('keeps rendering children when nothing throws', () => {
    explode = false;
    render(
      <WidgetBoundary what="Platform lanes">
        <p>healthy content</p>
      </WidgetBoundary>,
    );
    expect(screen.getByText('healthy content')).toBeInTheDocument();
  });
});
