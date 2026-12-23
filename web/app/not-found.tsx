import Link from 'next/link';
import { Orbit } from 'lucide-react';

/**
 * A dead href is a UX bug, not a browser default: this page keeps the skip-link target,
 * says what happened in plain words and offers the two routes that always exist.
 */
export default function NotFound() {
  return (
    <main id="kalki-main" className="grid min-h-dvh place-items-center px-6">
      <div className="kk-panel ux-view-enter w-full max-w-md p-6">
        <p className="kk-label flex items-center gap-2">
          <Orbit className="size-3.5 text-gold-500" aria-hidden /> 404 · orbital drift
        </p>
        <h1 className="mt-2 text-xl text-parchment">This screen is not on the console</h1>
        <p className="mt-2 text-sm text-muted">
          The link may be from an older build, or your seat may not have the screen. Nothing was lost: your
          workspace is one click away.
        </p>
        <div className="mt-5 flex flex-wrap items-center gap-2">
          <Link
            href="/"
            className="ux-tap ux-press inline-flex items-center rounded-[var(--radius-md)] bg-gold-500 px-3 py-1.5 text-sm text-obsidian-950 hover:bg-gold-400"
          >
            Back to the console
          </Link>
          <Link
            href="/login"
            className="ux-tap inline-flex items-center rounded-[var(--radius-md)] border kk-hairline px-3 py-1.5 text-sm text-parchment-dim hover:bg-obsidian-800"
          >
            Sign in
          </Link>
        </div>
      </div>
    </main>
  );
}
