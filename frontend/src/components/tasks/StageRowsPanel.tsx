import clsx from 'clsx';
import { AlertTriangle, Check, ChevronRight, Circle, Hand, ListTree, Loader2, ShieldCheck } from 'lucide-react';
import type { TaskView } from '../../api/types';
import { buildStageRows, type StageRowState } from '../../utils/stageRows';

const STATE_STYLES: Record<StageRowState, { badge: string; dot: string }> = {
  completed: {
    badge: 'border-brand-teal/15 bg-brand-tealSubtle text-brand-teal',
    dot: 'bg-brand-teal text-white',
  },
  running: {
    badge: 'border-brand-blue/15 bg-brand-blueSubtle text-brand-blue',
    dot: 'bg-brand-blue text-white',
  },
  idle: {
    badge: 'border-brand-ink/8 bg-brand-soft text-brand-secondary',
    dot: 'bg-brand-ink/8 text-brand-secondary',
  },
  waiting: {
    badge: 'border-brand-amber/20 bg-brand-amberSubtle text-brand-amber',
    dot: 'bg-brand-amber text-white',
  },
  attention: {
    badge: 'border-brand-red/20 bg-brand-redSubtle text-brand-red',
    dot: 'bg-brand-red text-white',
  },
  pending: {
    badge: 'border-brand-ink/8 bg-brand-soft text-brand-tertiary',
    dot: 'bg-brand-ink/8 text-brand-tertiary',
  },
};

function StateIcon({ state }: { state: StageRowState }) {
  if (state === 'completed') return <Check size={13} strokeWidth={3} />;
  if (state === 'running') return <Loader2 size={13} className="animate-spin motion-reduce:animate-none" />;
  if (state === 'idle') return <Circle size={10} />;
  if (state === 'waiting') return <Hand size={13} />;
  if (state === 'attention') return <AlertTriangle size={13} />;
  return <Circle size={10} />;
}

/** 只读阶段详情：按需展开真实阶段、人工门禁和异常证据，不提供任何流程动作。 */
export default function StageRowsPanel({ taskView }: { taskView: TaskView }) {
  const rows = buildStageRows(taskView);
  if (rows.length === 0) return null;
  const completedMilestones = rows.filter((row) => row.state === 'completed').length;
  const attentionCount = rows.filter((row) => row.state === 'attention').length;
  const activeRow = rows.find((row) => row.currentStageId);

  return (
    <details
      aria-label="阶段详情"
      className="group overflow-hidden rounded-2xl border border-brand-ink/8 bg-brand-surface shadow-platform-card"
    >
      <summary className="flex cursor-pointer list-none items-center justify-between gap-3 px-4 py-3 transition-colors hover:bg-brand-ink/[0.02] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand-teal/35 sm:px-5">
        <div className="flex min-w-0 items-center gap-2.5">
          <span className="grid h-8 w-8 flex-none place-items-center rounded-xl bg-brand-soft text-brand-secondary">
            <ListTree size={16} />
          </span>
          <div className="min-w-0">
            <h2 className="text-[13px] font-semibold text-brand-primary">阶段详情</h2>
            <p className="mt-0.5 truncate text-[11px] text-brand-tertiary">
              工作流阶段已完成 {completedMilestones}/{rows.length}
              {activeRow ? ' · 当前：' + activeRow.label : ''}
            </p>
          </div>
        </div>
        <div className="flex flex-none items-center gap-2">
          <span
            className={clsx(
              'rounded-full border px-2.5 py-1 text-[10px] font-semibold tracking-wide',
              attentionCount > 0
                ? 'border-brand-red/20 bg-brand-redSubtle text-brand-red'
                : 'border-brand-ink/8 bg-brand-soft text-brand-tertiary',
            )}
          >
            {attentionCount > 0 ? attentionCount + ' 项需关注' : '只读'}
          </span>
          <ChevronRight
            size={15}
            aria-hidden="true"
            className="text-brand-tertiary transition-transform group-open:rotate-90"
          />
        </div>
      </summary>

      <ol className="divide-y divide-brand-ink/6 border-t border-brand-ink/6">
        {rows.map((row, index) => {
          const styles = STATE_STYLES[row.state];
          const progress = row.totalStages > 0 ? (row.completedStages / row.totalStages) * 100 : 0;
          return (
            <li key={row.id} className="grid gap-3 px-4 py-3 sm:grid-cols-[minmax(150px,0.8fr)_minmax(220px,1.5fr)_auto] sm:items-center sm:px-5">
              <div className="flex min-w-0 items-center gap-3">
                <span className={clsx('grid h-7 w-7 flex-none place-items-center rounded-full', styles.dot)}>
                  <StateIcon state={row.state} />
                </span>
                <div className="min-w-0">
                  <p className="truncate text-[12px] font-semibold text-brand-primary">
                    <span className="mr-2 text-brand-faint">{String(index + 1).padStart(2, '0')}</span>
                    {row.label}
                  </p>
                  <div
                    role="progressbar"
                    aria-label={`${row.label}完成进度`}
                    aria-valuemin={0}
                    aria-valuemax={row.totalStages}
                    aria-valuenow={row.completedStages}
                    className="mt-1.5 h-1 overflow-hidden rounded-full bg-brand-ink/8"
                  >
                    <span
                      className="block h-full rounded-full bg-brand-teal"
                      style={{ width: `${progress}%` }}
                    />
                  </div>
                </div>
              </div>

              <p className="min-w-0 whitespace-normal break-words text-[11px] leading-relaxed text-brand-secondary sm:truncate" title={row.detail}>
                {row.detail}
              </p>

              <div className="flex items-center justify-between gap-2 sm:justify-end">
                <span className="text-[10px] tabular-nums text-brand-tertiary">
                  {row.completedStages}/{row.totalStages}
                </span>
                {(row.isHardGate || row.isSecurityBound) && (
                  <span
                    role="img"
                    aria-label={row.isSecurityBound ? '平台安全边界' : '包含人工门禁'}
                    className="text-brand-tertiary"
                    title={row.isSecurityBound ? '平台安全边界' : '包含人工门禁'}
                  >
                    <ShieldCheck size={13} aria-hidden="true" />
                  </span>
                )}
                <span className={clsx('rounded-full border px-2.5 py-1 text-[10px] font-semibold', styles.badge)}>
                  {row.statusLabel}
                </span>
              </div>
            </li>
          );
        })}
      </ol>
    </details>
  );
}
