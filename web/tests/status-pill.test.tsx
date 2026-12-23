import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { StatusPill, statusFor } from '../components/status-pill';

describe('statusFor', () => {
  it('uses the shared table for a known token', () => {
    expect(statusFor('staged')).toEqual({ tone: 'gold', label: 'Awaiting tap' });
  });

  it('humanises an unmapped snake token instead of showing the raw code', () => {
    expect(statusFor('needs_more_data')).toEqual({ tone: 'neutral', label: 'needs more data' });
  });

  it.each([undefined, null, ''])('reads %s as a neutral Unknown', (value) => {
    expect(statusFor(value)).toEqual({ tone: 'neutral', label: 'Unknown' });
  });

  it('never reaches .replace with a non-string payload value', () => {
    expect(statusFor(42 as unknown as string)).toEqual({ tone: 'neutral', label: '42' });
    expect(statusFor({} as unknown as string)).toEqual({ tone: 'neutral', label: '[object Object]' });
  });
});

describe('StatusPill', () => {
  it('renders an explicit label when the value is missing', () => {
    render(<StatusPill value={undefined} label="Not reported" />);
    expect(screen.getByText('Not reported')).toBeInTheDocument();
  });

  it('renders Unknown for an empty value instead of throwing', () => {
    render(<StatusPill value={undefined} />);
    expect(screen.getByText('Unknown')).toBeInTheDocument();
  });
});
