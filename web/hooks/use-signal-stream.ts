'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { EMPTY_LIVE_STATE, type LiveDotState, type MapFilters } from '../lib/map-signals';
import { SignalStream, type SignalStreamState } from '../lib/signal-stream';

export interface UseSignalStreamResult {
  state: SignalStreamState;
  /** Newest ≤50 dots: the blinking HTML markers. */
  markers: LiveDotState['markers'];
  /** Demoted dots that stay on the WebGL layer. */
  history: LiveDotState['history'];
  /** Force a fresh connection (used by the "Reconnect" control when the stream is idle). */
  restart: () => void;
}

/**
 * Owns one filtered /stream/map connection for the lifetime of the filter set.
 * Changing filters tears the old EventSource down before a new one opens, and the
 * dot state is reset with it so dots from a previous filter can never linger.
 */
export function useSignalStream(filters: MapFilters): UseSignalStreamResult {
  const [state, setState] = useState<SignalStreamState>('connecting');
  const [dots, setDots] = useState<LiveDotState>(EMPTY_LIVE_STATE);
  const streamRef = useRef<SignalStream | null>(null);
  const filtersKey = `${filters.platform}|${filters.signalType}|${filters.minScore}|${filters.strictBoth ? 1 : 0}`;

  useEffect(() => {
    setDots(EMPTY_LIVE_STATE);
    const stream = new SignalStream({ filters, onState: setState, onDots: setDots });
    streamRef.current = stream;
    stream.start();
    return () => {
      stream.stop();
      if (streamRef.current === stream) streamRef.current = null;
    };
    // filtersKey is the serialized identity of filters; filters itself is a fresh object each render.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [filtersKey]);

  const restart = useCallback(() => {
    const stream = streamRef.current;
    if (!stream) return;
    stream.stop();
    stream.start();
  }, []);

  return { state, markers: dots.markers, history: dots.history, restart };
}
