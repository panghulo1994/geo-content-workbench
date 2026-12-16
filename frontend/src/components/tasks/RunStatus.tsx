import { useEffect, useState } from 'react';
import { AlertTriangle, Bot, Clock3, PauseCircle, PlugZap, Radio, RotateCw } from 'lucide-react';
import clsx from 'clsx';
import { labelStage, labelEvent } from '../../utils/labels';
import { formatElapsed, resolveRunState, type RunStateKind } from '../../utils/runState';
import type { AgentsView, TaskView } from '../../api/types';
import { formatStageMoment } from '../../utils/stageTiming';

function useNow(intervalMs = 1000) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), intervalMs);
    return () => window.clearInterval(timer);
  }, [intervalMs]);
  return now;
}

function formatTime(value: string | undefined): string {
  if (!value) return '';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return '';
  return new Intl.DateTimeFormat('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false }).format(date);
}

type Tone = 'teal' | 'amber' | 'red';

const TONE_STYLES: Record<Tone, { wrap: string; dot: string; icon: string }> = {
  teal: {
    wrap: 'border-brand-teal/15 bg-brand-tealSubtle/50',
    dot: 'bg-brand-teal',
    icon: 'text-brand-teal',
  },
  amber: {
    wrap: 'border-brand-amber/25 bg-brand-amberSubtle/60',
    dot: 'bg-brand-amber',
    icon: 'text-brand-amber',
  },
  red: {
    wrap: 'border-brand-red/25 bg-brand-redSubtle/60',
    dot: 'bg-brand-red',
    icon: 'text-brand-red',
  },
};

function toneOf(kind: RunStateKind, slow: boolean): Tone {
  if (kind === 'lease_expired' || kind === 'stalled') return 'red';
  if (kind === 'idle' || kind === 'waiting' || kind === 'attention') return 'amber';
  return slow ? 'amber' : 'teal';
}

/**
 * 运行状态条：常驻四态，永远告诉人现在到底是什么处境。
 *
 * 过去这里只在 `status === 'running'` 时渲染，其余一律 return null——
 * 于是「在等你」「停摆了」「上一步没跑完」看起来全都一样（什么都没有），
 * 只能靠猜。现在四种处境各有各的颜色、文案和动作按钮。
 */
export default function RunStatus({
  taskView,
  agentsView,
  isRunning = false,
  onContinue,
}: {
  taskView: TaskView;
  agentsView?: AgentsView;
  isRunning?: boolean;
  onContinue?: () => void;
}) {
  const now = useNow();
  const state = resolveRunState(taskView, { now });

  // 终态交给头部徽标，这里不再重复占一行
  if (state.kind === 'terminal') return null;

  const tone = toneOf(state.kind, state.slow);
  const styles = TONE_STYLES[tone];

  const stage = taskView.stage;
  const currentAgent = agentsView?.items.find((agent) => agent.id === stage?.owner);
  const actorName =
    currentAgent?.name ||
    (stage?.owner === 'system' ? '系统' : stage?.owner === 'human' ? '人工复核' : null);

  const startedMs = state.since ? new Date(state.since).getTime() : Number.NaN;
  const elapsedSeconds = Number.isNaN(startedMs) ? null : Math.floor((now - startedMs) / 1000);

  const events = taskView.events || [];
  const latestEvent = events.length > 0 ? events[events.length - 1] : undefined;

  const Icon =
    state.kind === 'running'
      ? Bot
      : state.kind === 'idle'
        ? PauseCircle
      : state.kind === 'waiting'
        ? PauseCircle
        : state.kind === 'stalled'
          ? PlugZap
          : AlertTriangle;

  const headline =
    state.kind === 'running'
      ? state.stageId
        ? `${actorName || '智能体'} 正在执行「${labelStage(state.stageId)}」`
        : '正在推进'
      : state.kind === 'idle'
        ? '等待后台接续'
      : state.kind === 'waiting'
        ? '等你确认'
        : state.kind === 'attention'
          ? '需要你处理'
          : state.kind === 'lease_expired'
            ? '上一步中断了'
            : '推进已停止';

  const elapsedLabel =
    state.kind === 'running' ? '已用时' : state.kind === 'waiting' ? '已等待' : '已停留';

  return (
    <div className={clsx('flex flex-wrap items-center gap-x-4 gap-y-2 rounded-2xl border px-5 py-3.5', styles.wrap)}>
      <span className="relative flex h-2.5 w-2.5 flex-none">
        {state.kind === 'running' && (
          <span className={clsx('absolute inline-flex h-full w-full animate-ping motion-reduce:animate-none rounded-full opacity-60', styles.dot)} />
        )}
        <span className={clsx('relative inline-flex h-2.5 w-2.5 rounded-full', styles.dot)} />
      </span>

      <div className="flex min-w-0 flex-1 items-center gap-2 text-[13px]">
        <Icon size={15} className={clsx('flex-none', styles.icon)} />
        <span
          aria-live="polite"
          className="min-w-0 whitespace-normal break-words text-brand-primary sm:truncate"
          title={state.hint}
        >
          <strong className="font-semibold">{headline}</strong>
          <span className="text-brand-secondary"> · {state.hint}</span>
        </span>
      </div>

      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[12px] text-brand-secondary">
        <span className="tabular-nums">
          {state.kind === 'waiting' ? '等待开始' : state.kind === 'running' ? '开始于' : '记录时间'}：{formatStageMoment(state.since)}（北京时间）
        </span>
        {elapsedSeconds !== null && (
          <span className="inline-flex items-center gap-1.5">
            <Clock3 size={13} className="text-brand-tertiary" />
            {elapsedLabel} {formatElapsed(elapsedSeconds)}
            {state.baseline && state.kind === 'running' && (
              <span className={clsx('ml-1', state.slow ? 'font-semibold text-brand-amber' : 'text-brand-tertiary')}>
                {state.slow
                  ? `· 比平时慢，这一步通常 ${state.baseline.median} 秒`
                  : `· 通常 ${state.baseline.median} 秒`}
              </span>
            )}
          </span>
        )}

        {state.kind === 'running' && latestEvent && (
          <span className="hidden max-w-[260px] items-center gap-1.5 md:inline-flex">
            <Radio size={13} className="flex-none text-brand-tertiary" />
            <span className="truncate">
              {labelEvent(latestEvent.event_type)} · {formatTime(latestEvent.created_at)}
            </span>
          </span>
        )}

        {state.offerContinue && onContinue && (
          <button
            type="button"
            onClick={onContinue}
            disabled={isRunning}
            className="inline-flex items-center gap-1.5 rounded-xl border border-brand-red/30 bg-brand-surface px-3 py-1.5 text-[12px] font-semibold text-brand-primary transition-colors hover:border-brand-red/60 disabled:cursor-not-allowed disabled:opacity-50"
          >
            <RotateCw size={13} className={clsx(isRunning && 'animate-spin motion-reduce:animate-none')} />
            {isRunning ? '正在继续…' : state.kind === 'lease_expired' ? '重跑这一步' : '继续推进'}
          </button>
        )}
      </div>
    </div>
  );
}
