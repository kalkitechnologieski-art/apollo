import { forwardRef } from 'react';
import type { ButtonHTMLAttributes } from 'react';
import { Loader2 } from 'lucide-react';
import { clsx } from 'clsx';

type Variant = 'primary' | 'outline' | 'ghost' | 'danger' | 'quiet';
type Size = 'xs' | 'sm' | 'md';

const VARIANTS: Record<Variant, string> = {
  // Silver fill carries near-black ink: 16.8:1, so it is safe at every size.
  primary:
    'bg-silver-200 text-obsidian-950 border-transparent hover:bg-silver-100 font-medium shadow-[inset_0_1px_0_rgb(255_255_255/0.65),0_1px_2px_rgb(0_0_0/0.45)]',
  outline:
    'bg-obsidian-850 text-parchment border-obsidian-600 hover:border-silver-500 hover:text-parchment',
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
        'ux-btn ux-press inline-flex shrink-0 touch-manipulation items-center justify-center border font-sans transition-[color,background-color,border-color,box-shadow] duration-150',
        'disabled:cursor-not-allowed disabled:opacity-45',
        VARIANTS[variant],
        SIZES[size],
        className,
      )}
      {...rest}
    >
      {pending ? <Loader2 className="ux3-spin-in size-3.5 animate-spin" aria-hidden /> : icon}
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
