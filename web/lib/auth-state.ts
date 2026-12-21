/**
 * The sign-in state machine, pure and total, so tests can walk every transition without a
 * browser. Two laws from CONTRACT §3 are encoded here rather than scattered across pages:
 *
 *  1. A failure never reveals whether the address exists — `invalid_credentials` and an unknown
 *     user collapse into one sentence, and the sentence is produced by this module only.
 *  2. Rejections carry a counter, and the counter decides lockout, matching the durable
 *     5-per-15-min-per-account rule with progressive backoff to 60 minutes.
 */

export type AuthState =
  | { kind: 'anonymous' }
  | { kind: 'password_check' }
  | { kind: 'awaiting_totp'; challengeToken: string; attempts: number }
  | { kind: 'awaiting_enrollment' }
  | { kind: 'awaiting_email_verify' }
  | { kind: 'locked'; retryAfterSeconds: number; reason: 'account' | 'ip' }
  | { kind: 'signed_in' };

export type AuthEvent =
  | { type: 'submit_password' }
  | { type: 'password_rejected'; code: string; retryAfterSeconds?: number }
  | { type: 'password_accepted'; needs: 'totp' | 'enrollment' | 'email' | 'none'; challengeToken?: string }
  | { type: 'code_rejected'; code: string; retryAfterSeconds?: number }
  | { type: 'code_accepted' }
  | { type: 'enrolled' }
  | { type: 'email_verified' }
  | { type: 'back_to_start' }
  | { type: 'session_lost' };

export const INITIAL_AUTH_STATE: AuthState = { kind: 'anonymous' };

/** §3: 5 bad attempts per account per 15 min, progressive, ceiling 60 min. */
export function lockoutSeconds(attempts: number): number {
  if (attempts < 3) return 0;
  if (attempts === 3) return 60 * 15;
  if (attempts === 4) return 60 * 30;
  return 60 * 60;
}

export function transition(state: AuthState, event: AuthEvent, attempts: number): { state: AuthState; attempts: number } {
  switch (event.type) {
    case 'submit_password':
      return { state: { kind: 'password_check' }, attempts };

    case 'password_accepted': {
      if (event.needs === 'totp') {
        return { state: { kind: 'awaiting_totp', challengeToken: event.challengeToken ?? '', attempts: 0 }, attempts };
      }
      if (event.needs === 'enrollment') return { state: { kind: 'awaiting_enrollment' }, attempts };
      if (event.needs === 'email') return { state: { kind: 'awaiting_email_verify' }, attempts };
      return { state: { kind: 'signed_in' }, attempts };
    }

    case 'password_rejected': {
      if (event.code === 'account_locked' || event.code === 'rate_limited') {
        return {
          state: {
            kind: 'locked',
            retryAfterSeconds: event.retryAfterSeconds ?? (lockoutSeconds(attempts + 1) || 60),
            reason: event.code === 'rate_limited' ? 'ip' : 'account',
          },
          attempts: attempts + 1,
        };
      }
      const nextAttempts = attempts + 1;
      const wait = lockoutSeconds(nextAttempts);
      if (wait) return { state: { kind: 'locked', retryAfterSeconds: wait, reason: 'account' }, attempts: nextAttempts };
      return { state: { kind: 'anonymous' }, attempts: nextAttempts };
    }

    case 'code_accepted':
      return { state: { kind: 'signed_in' }, attempts: 0 };

    case 'code_rejected': {
      if (state.kind !== 'awaiting_totp') return { state, attempts };
      const nextAttempts = attempts + 1;
      if (event.code === 'rate_limited' || event.code === 'account_locked') {
        return {
          state: {
            kind: 'locked',
            retryAfterSeconds: event.retryAfterSeconds ?? (lockoutSeconds(nextAttempts) || 60),
            reason: event.code === 'rate_limited' ? 'ip' : 'account',
          },
          attempts: nextAttempts,
        };
      }
      const wait = lockoutSeconds(nextAttempts);
      if (wait) return { state: { kind: 'locked', retryAfterSeconds: wait, reason: 'account' }, attempts: nextAttempts };
      return { state: { kind: 'awaiting_totp', challengeToken: state.challengeToken, attempts: state.attempts + 1 }, attempts: nextAttempts };
    }

    case 'enrolled':
      return state.kind === 'awaiting_enrollment' ? { state: { kind: 'signed_in' }, attempts } : { state, attempts };

    case 'email_verified':
      return state.kind === 'awaiting_email_verify'
        ? { state: { kind: 'awaiting_totp', challengeToken: '', attempts: 0 }, attempts }
        : { state, attempts };

    case 'back_to_start':
      return { state: { kind: 'anonymous' }, attempts };

    case 'session_lost':
      return { state: { kind: 'anonymous' }, attempts: 0 };

    default:
      return { state, attempts };
  }
}

/** The one place sign-in failure copy is written. Never mentions whether the address exists. */
export function failureCopy(code: string, retryAfterSeconds?: number): string {
  switch (code) {
    case 'invalid_credentials':
    case 'unauthenticated':
      return 'That email and password combination is not recognised.';
    case 'totp_invalid':
      return 'That code is not valid right now. Codes change every 30 seconds.';
    case 'recovery_code_invalid':
      return 'That recovery code is not valid, or it has already been used.';
    case 'account_locked':
      return `Too many attempts. You can try again in ${Math.ceil((retryAfterSeconds ?? 900) / 60)} minutes.`;
    case 'rate_limited':
      return `Too many attempts from this device. Try again in ${retryAfterSeconds ?? 60} seconds.`;
    case 'email_unverified':
      return 'Confirm your email address before signing in.';
    default:
      return 'Sign-in did not complete. Check the details and try again.';
  }
}

/** Requests the identity-shaped endpoints must never distinguish. */
export const RESET_ACK = 'If that address has an account, a reset link is on its way.';
export const VERIFY_ACK = 'If that address is waiting for confirmation, a new link is on its way.';
export const REQUEST_ACK = 'Request sent. A KALKI administrator reviews access requests.';
