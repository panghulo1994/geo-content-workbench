import type { ReactNode } from 'react';
import clsx from 'clsx';

type Tone = 'success' | 'warning' | 'danger' | 'neutral' | 'info' | 'outline' | 'slate' | 'held';

const toneClasses: Record<Tone, string> = {
  success: 'bg-brand-tealSubtle text-brand-teal border-brand-teal/20',
  warning: 'bg-brand-amberSubtle text-brand-amber border-brand-amber/25',
  danger: 'bg-brand-redSubtle text-brand-red border-brand-red/25',
  neutral: 'bg-brand-canvas text-brand-secondary border-brand-line',
  info: 'bg-brand-tealSubtle/60 text-brand-teal border-brand-teal/15',
  outline: 'bg-brand-surface text-brand-secondary border-brand-line shadow-2xs',
  slate: 'bg-brand-subtle text-brand-secondary border-brand-line',
  held: 'bg-brand-heldSubtle text-brand-held border-brand-held/25',
};

const dotClasses: Record<Tone, string> = {
  success: 'bg-brand-teal',
  warning: 'bg-brand-amber',
  danger: 'bg-brand-red',
  neutral: 'bg-brand-tertiary',
  info: 'bg-brand-tealLight',
  outline: 'bg-brand-tertiary',
  slate: 'bg-brand-tertiary',
  held: 'bg-brand-held',
};
export default function Badge({
  tone = 'neutral',
  dot = false,
  dotColor,
  pulse = false,
  className,
  children,
}: {
  tone?: Tone;
  dot?: boolean;
  dotColor?: string;
  pulse?: boolean;
  className?: string;
  children: ReactNode;
}) {
  return (
    <span
      className={clsx(
        'inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-[11px] font-semibold whitespace-nowrap',
        toneClasses[tone],
        className,
      )}
    >
      {dot && (
        <span
          className={clsx(
            'h-1.5 w-1.5 rounded-full',
            dotColor || dotClasses[tone],
            pulse && 'animate-pulse',
          )}
        />
      )}
      {children}
    </span>
  );
}
