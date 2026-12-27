/** Smart notifications: batching discipline + Hinglish templates + store. */

import { describe, expect, it } from 'vitest';

import {
  JobBatcher,
  NotificationStore,
  browserPermission,
  digestText,
  jobFailedText,
  tapRequestText,
  type NotifItem,
} from '../lib/notifications';

describe('JobBatcher', () => {
  it('batches successes: nothing before 8, one digest at 8', () => {
    const flushed: Omit<NotifItem, 'id' | 'at' | 'read'>[][] = [];
    const b = new JobBatcher({ batchSize: 8, onFlush: (items) => flushed.push(items) });
    for (let i = 0; i < 7; i++) b.push({ kind: 'enrich', status: 'done' });
    expect(flushed).toHaveLength(0);
    expect(b.pendingCount).toBe(7);
    b.push({ kind: 'enrich', status: 'done' });
    expect(flushed).toHaveLength(1);
    expect(flushed[0]?.[0]?.body).toContain('8 kaam ho gaye');
    expect(flushed[0]?.[0]?.kind).toBe('digest');
    expect(b.pendingCount).toBe(0);
  });

  it('flushes remainder after the interval via tick()', () => {
    let now = 1_000;
    const flushed: Omit<NotifItem, 'id' | 'at' | 'read'>[][] = [];
    const b = new JobBatcher({
      flushIntervalMs: 60_000,
      now: () => now,
      onFlush: (items) => flushed.push(items),
    });
    b.push({ kind: 'verify', status: 'done' });
    b.tick();
    expect(flushed).toHaveLength(0);
    now += 61_000;
    b.tick();
    expect(flushed).toHaveLength(1);
    expect(flushed[0]?.[0]?.body).toContain('Verification');
  });

  it('failures coalesce: 2 silent, 3rd flushes one prime item', () => {
    const flushed: Omit<NotifItem, 'id' | 'at' | 'read'>[][] = [];
    const b = new JobBatcher({ onFlush: (items) => flushed.push(items) });
    b.push({ kind: 'enrich', status: 'failed' });
    b.push({ kind: 'enrich', status: 'failed' });
    expect(flushed).toHaveLength(0);
    b.push({ kind: 'enrich', status: 'failed' });
    expect(flushed).toHaveLength(1);
    expect(flushed[0]?.[0]?.prime).toBe(true);
    expect(flushed[0]?.[0]?.body).toContain('3');
  });

  it('running statuses are ignored', () => {
    const flushed: unknown[] = [];
    const b = new JobBatcher({ onFlush: (items) => flushed.push(items) });
    b.push({ kind: 'enrich', status: 'running' });
    b.flush();
    expect(flushed).toHaveLength(0);
  });
});

describe('templates (short Hinglish)', () => {
  it('digestText counts per kind', () => {
    const t = digestText({ enrich: 5, verify: 3 });
    expect(t.body).toContain('8 kaam ho gaye');
    expect(t.body).toContain('Enrichment');
    expect(t.body).toContain('Verification');
  });

  it('failure and tap texts are short and clear', () => {
    expect(jobFailedText('enrich').body).toContain('fail hua');
    expect(jobFailedText('enrich', 4).title).toContain('atke');
    expect(tapRequestText().body).toContain('tap');
  });
});

describe('NotificationStore', () => {
  it('push/unread/markAllRead + dedupe by id', () => {
    const s = new NotificationStore();
    s.push({ id: 'a', title: 'T1', body: 'B1', kind: 'digest', prime: false, at: 1 });
    s.push({ id: 'b', title: 'T2', body: 'B2', kind: 'system', prime: false, at: 2 });
    expect(s.unreadCount).toBe(2);
    s.push({ id: 'a', title: 'T1-new', body: 'B1', kind: 'digest', prime: false, at: 3 });
    expect(s.items).toHaveLength(2);
    expect(s.items[0]?.title).toBe('T1-new');
    s.markAllRead();
    expect(s.unreadCount).toBe(0);
  });

  it('subscribers are notified', () => {
    const s = new NotificationStore();
    const seen: number[] = [];
    const off = s.subscribe((items) => seen.push(items.length));
    s.push({ title: 'X', body: 'Y', kind: 'system', prime: false });
    off();
    s.push({ title: 'Z', body: 'W', kind: 'system', prime: false });
    expect(seen).toEqual([1]);
  });
});

describe('browser permission helpers', () => {
  it('unsupported when Notification is absent', () => {
    expect(browserPermission()).toBe('unsupported');
  });

  it('fireOsNotification is a no-op without permission', async () => {
    const { fireOsNotification } = await import('../lib/notifications');
    expect(fireOsNotification('t', 'b', true)).toBe(false);
  });
});

