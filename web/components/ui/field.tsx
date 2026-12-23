import { useId } from 'react';
import type { InputHTMLAttributes, ReactNode, SelectHTMLAttributes, TextareaHTMLAttributes } from 'react';
import * as Switch from '@radix-ui/react-switch';
import { clsx } from 'clsx';

const CONTROL =
  'w-full rounded-[var(--radius-md)] border border-obsidian-600 bg-obsidian-950 px-2.5 text-base text-parchment placeholder:text-faint transition-[border-color,box-shadow] hover:border-obsidian-600 focus:border-silver-500 focus:shadow-[0_0_0_3px_rgb(205_212_223/0.08)] disabled:opacity-50';

export function Field({
  label,
  hint,
  error,
  required,
  children,
  className,
}: {
  label: string;
  hint?: ReactNode;
  error?: string | null;
  required?: boolean;
  children: (id: string) => ReactNode;
  className?: string;
}) {
  const id = useId();
  return (
    <div className={clsx('flex flex-col gap-1.5', className)}>
      <label htmlFor={id} className="kk-label flex items-center gap-1.5">
        {label}
        {required ? <span aria-hidden className="text-gold-500">*</span> : null}
      </label>
      {children(id)}
      {error ? (
        <p role="alert" className="text-xs text-verdict-no">
          {error}
        </p>
      ) : hint ? (
        <p className="text-xs text-muted">{hint}</p>
      ) : null}
    </div>
  );
}

export function TextInput({ className, invalid, ...props }: InputHTMLAttributes<HTMLInputElement> & { invalid?: boolean }) {
  return (
    <input
      id={props.id}
      aria-invalid={invalid || undefined}
      className={clsx(CONTROL, 'h-9', invalid && 'border-verdict-no', className)}
      {...props}
    />
  );
}

export function TextArea({ className, ...props }: TextareaHTMLAttributes<HTMLTextAreaElement>) {
  return <textarea className={clsx(CONTROL, 'min-h-20 py-2 leading-relaxed', className)} {...props} />;
}

export function Select({ className, children, ...props }: SelectHTMLAttributes<HTMLSelectElement>) {
  return (
    <select className={clsx(CONTROL, 'h-9 appearance-none pr-8', className)} {...props}>
      {children}
    </select>
  );
}

export function Toggle({
  checked,
  onCheckedChange,
  label,
  disabled,
}: {
  checked: boolean;
  onCheckedChange: (next: boolean) => void;
  label: string;
  disabled?: boolean;
}) {
  return (
    <div className="flex items-center gap-2.5">
      <Switch.Root
        checked={checked}
        onCheckedChange={onCheckedChange}
        disabled={disabled}
        aria-label={label}
        className={clsx(
          'relative h-5 w-9 shrink-0 rounded-full border transition-colors',
          checked ? 'border-silver-500 bg-silver-400/25' : 'border-obsidian-600 bg-obsidian-950',
          disabled && 'opacity-45',
        )}
      >
        <Switch.Thumb
          className={clsx(
            'block size-3.5 translate-x-1 rounded-full transition-transform duration-150',
            checked ? 'translate-x-[19px] bg-silver-200' : 'bg-muted',
          )}
        />
      </Switch.Root>
      <span className="text-sm text-parchment-dim">{label}</span>
    </div>
  );
}

export function Readout({ label, value, mono }: { label: string; value: ReactNode; mono?: boolean }) {
  return (
    <div className="flex flex-col gap-0.5">
      <span className="kk-label">{label}</span>
      <span className={clsx('text-md text-parchment', mono && 'kk-num')}>{value}</span>
    </div>
  );
}
