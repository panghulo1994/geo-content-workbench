import React, { useEffect, useState } from 'react';
import clsx from 'clsx';

export type MetricCardProps = {
  title: string;
  value: string | number;
  subtext?: string;
  status?: 'success' | 'warning' | 'neutral' | 'error';
  statusLabel?: string;
  progress?: number; // 0 - 100
  progressColor?: string;
  icon?: React.ReactNode;
  className?: string;
  badge?: React.ReactNode;
};

export function MetricCard({
  title,
  value,
  subtext,
  status,
  statusLabel,
  progress,
  progressColor = 'bg-brand-teal',
  icon,
  className,
  badge,
}: MetricCardProps) {
  // 平滑数字跳动递增动效 (Count-up Animation)
  const [displayValue, setDisplayValue] = useState<string | number>(() => {
    if (typeof value === 'number') return 0;
    const match = String(value).match(/^(\d+)(\s*.*)$/);
    return match ? `0${match[2]}` : value;
  });

  useEffect(() => {
    if (typeof value === 'number') {
      if (value === 0 || !Number.isFinite(value)) {
        setDisplayValue(value);
        return;
      }
      let start = 0;
      const end = value;
      const duration = 600;
      const stepTime = 20;
      const totalSteps = duration / stepTime;
      const increment = (end - start) / totalSteps;
      let steps = 0;

      const timer = setInterval(() => {
        steps += 1;
        start += increment;
        if (steps >= totalSteps || (increment > 0 && start >= end) || (increment < 0 && start <= end)) {
          setDisplayValue(end);
          clearInterval(timer);
        } else {
          setDisplayValue(Math.round(start));
        }
      }, stepTime);

      return () => clearInterval(timer);
    }

    // 处理诸如 "8.2 / 10" 或 "78.5%" 等字符串开头的数值
    const match = String(value).match(/^(\d+(?:\.\d+)?)(\s*.*)$/);
    if (match) {
      const endNum = parseFloat(match[1]);
      const suffix = match[2];
      if (endNum === 0 || !Number.isFinite(endNum)) {
        setDisplayValue(value);
        return;
      }
      let current = 0;
      const duration = 600;
      const stepTime = 20;
      const totalSteps = duration / stepTime;
      const increment = endNum / totalSteps;
      let steps = 0;

      const timer = setInterval(() => {
        steps += 1;
        current += increment;
        if (steps >= totalSteps || current >= endNum) {
          setDisplayValue(value);
          clearInterval(timer);
        } else {
          const formatted = Number.isInteger(endNum)
            ? Math.round(current)
            : current.toFixed(1);
          setDisplayValue(`${formatted}${suffix}`);
        }
      }, stepTime);

      return () => clearInterval(timer);
    }

    setDisplayValue(value);
  }, [value]);

  const dotColor =
    status === 'success'
      ? 'bg-brand-teal ring-brand-teal/20'
      : status === 'warning'
      ? 'bg-brand-amber ring-brand-amber/20'
      : status === 'error'
      ? 'bg-brand-red ring-brand-red/20'
      : 'bg-brand-tertiary ring-brand-tertiary/20';
  return (
    <div
      className={clsx(
        'relative flex flex-col justify-between overflow-hidden rounded-xl border border-brand-line bg-brand-surface p-3.5 shadow-2xs transition-all hover:border-brand-borderStrong',
        className,
      )}
    >
      <div className="flex items-center justify-between gap-2">
        <span className="flex items-center gap-1.5 text-xs font-medium text-brand-secondary">
          {icon && <span className="text-brand-tertiary">{icon}</span>}
          {title}
        </span>
        <div className="flex items-center gap-1.5">
          {badge}
          {status && (
            <span className="inline-flex items-center gap-1.5 text-[11px] font-medium text-brand-secondary">
              <span className={clsx('h-1.5 w-1.5 rounded-full ring-2', dotColor)} />
              {statusLabel}
            </span>
          )}
        </div>
      </div>

      <div className="mt-2 flex items-baseline justify-between gap-2">
        <div className="tabular-nums text-xl font-semibold tracking-tight text-brand-primary">{displayValue}</div>
        {subtext && <div className="text-[11px] text-brand-tertiary">{subtext}</div>}
      </div>

      {typeof progress === 'number' && (
        <div className="mt-2.5 h-1.5 w-full overflow-hidden rounded-full bg-brand-subtle">
          <div
            className={clsx('h-full rounded-full transition-all duration-500 ease-out', progressColor)}
            style={{ width: `${Math.min(100, Math.max(0, progress))}%` }}
          />
        </div>
      )}
    </div>
  );
}

export default MetricCard;
