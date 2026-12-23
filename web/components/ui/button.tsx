import { forwardRef } from 'react';
import type { ButtonHTMLAttributes } from 'react';
import { Loader2 } from 'lucide-react';
import { clsx } from 'clsx';

type Variant = 'primary' | 'outline' | 'ghost' | 'danger' | 'quiet';
type Size = 'xs' | 'sm' | 'md';

const VARIANTS: Record<Variant, string> = {
  // Gold fill carries navy text: 7.6:1, so it is safe at every size.
  primary:
    'bg-gold-500 text-obsidian-950 border-transparent hover:bg-gold-400 font-medium',
  outline:
    'bg-obsidian-850 text-parchment border-obsidian-600 hover:border-gold-600 hover:text-gold-300',
  ghost: 'bg-transparent text-parchment-dim border-transparent hover:bg-obsidian-800 hover:text-parchment',
  danger: 'bg-transparent text-verdict-no border-obsidian-600 hover:border-verdict-no hover:bg-verdict-no/10',
  quiet: 'bg-obsidian-800 text-parchment-dim border-transparent hover:bg-obsidian-700 hover:text-parchment',
};

const SIZES: Record<Size, string> = {
  xs: 'h-7 px-2.5 text-2xs gap-1.5 rounded-[var(--radius-sm)]',
  sm: 'h-8 px-3 text-sm gap-2 rounded-[var(--radius-md)]',
  md: 'h-10 px-4 text-base gap-2 rounded-[var(--radius-md)]',
};

export interface ButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: Variant;
  size?: Size;
  pending?: boolean;
  icon?: React.ReactNode;
}

export const Button = forwardRef<HTMLButtonElement, ButtonProps>(function Button(
  { variant = 'outline', size = 'sm', pending, icon, className, children, disabled, type = 'button', ...rest },
  ref,
) {
  return (
    <button
      ref={ref}
      type={type}
      disabled={disabled || pending}
      aria-busy={pending || undefined}
      className={clsx(
        'ux-btn ux-press inline-flex shrink-0 touch-manipulation items-center justify-center border font-sans transition-colors duration-150',
        'disabled:cursor-not-allowed disabled:opacity-45',
        VARIANTS[variant],
        SIZES[size],
        className,
      )}
      {...rest}
    >
      {pending ? <Loader2 className="size-3.5 animate-spin" aria-hidden /> : icon}
      {children}
    </button>
  );
});

export function IconButton({
  label,
  className,
  ...props
}: ButtonProps & { label: string }) {
  return (
    <Button
      aria-label={label}
      title={label}
      size={props.size ?? 'xs'}
      className={clsx('aspect-square px-0', className)}
      {...props}
    />
  );
}
