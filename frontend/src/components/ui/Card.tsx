import type { ReactNode } from 'react';
import clsx from 'clsx';

export function Card({
  className,
  children,
}: {
  className?: string;
  children: ReactNode;
}) {
  return (
    <section
      className={clsx(
        'rounded-2xl border border-brand-ink/6 bg-brand-surface shadow-[0_1px_2px_rgba(15,20,18,0.04)]',
        className,
      )}
    >
      {children}
    </section>
  );
}

export function CardHeader({
  icon,
  title,
  subtitle,
  action,
}: {
  icon?: ReactNode;
  title: ReactNode;
  subtitle?: ReactNode;
  action?: ReactNode;
}) {
  return (
    <header className="flex items-center justify-between gap-4 border-b border-brand-ink/6 px-5 py-4">
      <div className="flex items-center gap-3 min-w-0">
        {icon && (
          <div className="grid h-9 w-9 flex-none place-items-center rounded-xl bg-brand-tealSubtle text-brand-teal">
            {icon}
          </div>
        )}
        <div className="min-w-0">
          <h2 className="text-[14px] font-semibold tracking-tight text-brand-primary truncate">{title}</h2>
          {subtitle && <p className="mt-0.5 text-[12px] text-brand-tertiary truncate">{subtitle}</p>}
        </div>
      </div>
      {action && <div className="flex-none">{action}</div>}
    </header>
  );
}

export function CardBody({
  className,
  children,
}: {
  className?: string;
  children: ReactNode;
}) {
  return <div className={clsx('px-5 py-5', className)}>{children}</div>;
}
