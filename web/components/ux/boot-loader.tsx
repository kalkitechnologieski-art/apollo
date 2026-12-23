/**
 * The one boot state for the whole console: a silent orbital ring with a silver
 * sweep around the K mark, grain, and a progress shimmer. Pure CSS/SVG (no
 * dependencies, no JS), one composited layer per ring, and the whole thing is
 * decorative for assistive tech: a single polite status carries the words.
 */
export function BootLoader({ label = 'Opening your workspace' }: { label?: string }) {
  return (
    <div className="ux3-boot" role="status" aria-live="polite">
      <div className="ux3-boot-stage" aria-hidden>
        <span className="ux3-boot-ring" />
        <span className="ux3-boot-ring ux3-boot-ring--inner" />
        <span className="ux3-boot-mark">
          <span>K</span>
        </span>
      </div>
      <p className="ux3-boot-word" aria-hidden>
        KALKI OS
      </p>
      <span className="ux3-boot-bar" aria-hidden />
      <p className="ux3-boot-label" aria-hidden>
        {label}
      </p>
      <span className="sr-only">{label}. The console appears as soon as your session is ready.</span>
    </div>
  );
}
