import type { ReactNode } from 'react';

export function PageHeader({
  title,
  blurb,
  actions,
  meta,
}: {
  title: string;
  blurb: string;
  actions?: ReactNode;
  meta?: ReactNode;
}) {
  return (
    <header className="mb-5 flex flex-wrap items-end justify-between gap-3">
      <div className="min-w-0">
        <h1 className="text-xl tracking-[-0.01em] text-parchment">{title}</h1>
        <p className="mt-1 max-w-prose text-sm text-muted">{blurb}</p>
        {meta ? <div className="mt-2 flex flex-wrap items-center gap-x-4 gap-y-1">{meta}</div> : null}
      </div>
      {actions ? <div className="flex flex-wrap items-center gap-2">{actions}</div> : null}
    </header>
  );
}

export function Panel({
  title,
  hint,
  right,
  children,
  className,
}: {
  title: string;
  hint?: string;
  right?: ReactNode;
  children: ReactNode;
  className?: string;
}) {
  return (
    <section className={`kk-panel ${className ?? ''}`}>
      <div className="flex flex-wrap items-start justify-between gap-3 border-b kk-hairline px-4 py-2.5">
        <div>
          <h2 className="flex items-center gap-2 text-sm font-medium text-parchment">
            <span aria-hidden className="size-1 rounded-full bg-silver-500/80" />
            {title}
          </h2>
          {hint ? <p className="mt-0.5 pl-3 text-2xs text-muted">{hint}</p> : null}
        </div>
        {right}
      </div>
      <div className="p-4">{children}</div>
    </section>
  );
}
