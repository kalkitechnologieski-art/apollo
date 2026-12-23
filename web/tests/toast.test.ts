import { beforeEach, describe, expect, it } from 'vitest';
import { clearToasts, dismissToast, getToasts, pushToast, updateToast } from '../lib/toast';

beforeEach(() => {
  clearToasts();
});

describe('toast store', () => {
  it('replaces a toast with the same id instead of stacking a duplicate', () => {
    pushToast({ id: 'same', tone: 'neutral', title: 'Applying', pending: true, ttlMs: 0 });
    pushToast({ id: 'same', tone: 'good', title: 'Done', pending: false, ttlMs: 0 });

    expect(getToasts()).toHaveLength(1);
    expect(getToasts()[0]?.title).toBe('Done');
    expect(getToasts()[0]?.tone).toBe('good');
  });

  it('keeps the newest five and drops the oldest', () => {
    for (let i = 0; i < 7; i += 1) {
      pushToast({ id: `t-${i}`, tone: 'neutral', title: `Toast ${i}`, ttlMs: 0 });
    }

    const titles = getToasts().map((toast) => toast.title);
    expect(titles).toHaveLength(5);
    expect(titles[0]).toBe('Toast 6');
    expect(titles).not.toContain('Toast 1');
  });

  it('updates in place and dismisses by id', () => {
    pushToast({ id: 'job-1', tone: 'neutral', title: 'Started', pending: true, ttlMs: 0 });
    updateToast('job-1', { pending: false, tone: 'good', title: 'Job accepted' });

    expect(getToasts()[0]?.title).toBe('Job accepted');
    dismissToast('job-1');
    expect(getToasts()).toHaveLength(0);
  });
});
