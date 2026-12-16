import {
  AlertTriangle,
  CheckCircle2,
  CircleDot,
  Clock3,
  Loader2,
  ShieldCheck,
  XCircle,
} from 'lucide-react';
import { formatTimestamp } from '../../utils/formatters';
import {
  buildToolTraceItems,
  summarizeToolTrace,
  type ToolTraceItem,
  type ToolTraceTone,
} from './toolTrace';

const toneClasses: Record<ToolTraceTone, { chip: string; icon: string; rail: string }> = {
  neutral: {
    chip: 'bg-brand-elevated text-brand-secondary ring-brand-ink/8',
    icon: 'bg-brand-elevated text-brand-tertiary ring-brand-ink/8',
    rail: 'bg-brand-line',
  },
  info: {
    chip: 'bg-brand-tealSubtle text-brand-teal ring-brand-teal/15',
    icon: 'bg-brand-tealSubtle text-brand-teal ring-brand-teal/15',
    rail: 'bg-brand-teal',
  },
  success: {
    chip: 'bg-brand-tealSubtle text-brand-teal ring-brand-teal/15',
    icon: 'bg-brand-tealSubtle text-brand-teal ring-brand-teal/15',
    rail: 'bg-brand-teal',
  },
  warning: {
    chip: 'bg-brand-amberSubtle text-brand-amber ring-brand-amber/15',
    icon: 'bg-brand-amberSubtle text-brand-amber ring-brand-amber/15',
    rail: 'bg-brand-amber',
  },
  danger: {
    chip: 'bg-brand-redSubtle text-brand-red ring-brand-red/15',
    icon: 'bg-brand-redSubtle text-brand-red ring-brand-red/15',
    rail: 'bg-brand-red',
  },
};

function TraceIcon({ item }: { item: ToolTraceItem }) {
  const className = item.displayStatus === 'executing'
    ? 'animate-spin motion-reduce:animate-none'
    : '';

  if (item.displayStatus === 'executing') return <Loader2 size={15} className={className} />;
  if (item.displayStatus === 'reconciled') return <CheckCircle2 size={15} />;
  if (item.displayStatus === 'blocked') return <XCircle size={15} />;
  if (
    item.displayStatus === 'stale_executing'
    || item.displayStatus === 'in_doubt'
    || item.displayStatus === 'preflight_stopped'
  ) {
    return <AlertTriangle size={15} />;
  }
  if (item.displayStatus === 'applied') return <CircleDot size={15} />;
  if (item.displayStatus === 'prepared') return <Clock3 size={15} />;
  return <CircleDot size={15} />;
}

function compactId(value: string): string {
  if (!value) return '—';
  if (value.length <= 28) return value;
  return `${value.slice(0, 12)}…${value.slice(-10)}`;
}

export default function ToolTracePanel({
  operations,
  isLoading = false,
  loadFailed = false,
  hasMore = false,
  snapshotAt,
  demo = false,
}: {
  operations: unknown[];
  isLoading?: boolean;
  loadFailed?: boolean;
  hasMore?: boolean;
  snapshotAt?: string;
  demo?: boolean;
}) {
  const items = buildToolTraceItems(operations);
  const summary = summarizeToolTrace(items);

  return (
    <section
      aria-labelledby="tool-trace-title"
      className="overflow-hidden rounded-[22px] border border-brand-ink/7 bg-brand-surface shadow-platform-card"
    >
      <header className="flex flex-col gap-4 border-b border-brand-ink/6 bg-brand-elevated/55 px-5 py-4 sm:flex-row sm:items-center sm:justify-between">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <h3 id="tool-trace-title" className="text-[15px] font-bold tracking-tight text-brand-primary">
              工具操作轨迹
            </h3>
            <span className="inline-flex items-center gap-1 rounded-full bg-brand-tealSubtle px-2 py-1 text-[10px] font-bold text-brand-teal ring-1 ring-inset ring-brand-teal/15">
              <ShieldCheck size={11} aria-hidden="true" />
              {demo ? '演示轨迹' : '只读轨迹'}
            </span>
          </div>
          <p className="mt-1.5 text-[12px] leading-relaxed text-brand-secondary">
            {demo
              ? '示例数据仅用于验证信息层级，不读取任务，也不提供任何业务动作。'
              : '仅呈现已落库的操作事实，不提供重试、推进、发送或发布入口。'}
          </p>
          {!demo && (
            <p className="mt-1 text-[10px] text-brand-tertiary">
              只读快照，截至 {snapshotAt ? formatTimestamp(snapshotAt) : '读取时刻'}；刷新页面或重新进入后更新。
            </p>
          )}
        </div>

        <dl className="flex flex-wrap items-center gap-2 text-[11px]">
          <div className="rounded-full bg-brand-surface px-2.5 py-1.5 text-brand-secondary ring-1 ring-inset ring-brand-ink/7">
            <dt className="sr-only">全部操作</dt>
            <dd>{hasMore ? '最近' : '全部'} {summary.total}</dd>
          </div>
          {summary.active > 0 && (
            <div className="rounded-full bg-brand-tealSubtle px-2.5 py-1.5 font-semibold text-brand-teal ring-1 ring-inset ring-brand-teal/15">
              <dt className="sr-only">执行中</dt>
              <dd>执行中 {summary.active}</dd>
            </div>
          )}
          {summary.needsAttention > 0 && (
            <div className="rounded-full bg-brand-amberSubtle px-2.5 py-1.5 font-semibold text-brand-amber ring-1 ring-inset ring-brand-amber/15">
              <dt className="sr-only">需要核对</dt>
              <dd>需核对 {summary.needsAttention}</dd>
            </div>
          )}
          {summary.applied > 0 && (
            <div className="rounded-full bg-brand-tealSubtle px-2.5 py-1.5 font-semibold text-brand-teal ring-1 ring-inset ring-brand-teal/15">
              <dt className="sr-only">已应用但尚未核验</dt>
              <dd>已应用 {summary.applied}</dd>
            </div>
          )}
          {summary.verified > 0 && (
            <div className="rounded-full bg-brand-tealSubtle px-2.5 py-1.5 font-semibold text-brand-teal ring-1 ring-inset ring-brand-teal/15">
              <dt className="sr-only">已核验</dt>
              <dd>已核验 {summary.verified}</dd>
            </div>
          )}
        </dl>
      </header>

      {hasMore && !isLoading && !loadFailed && (
        <p className="border-b border-brand-amber/15 bg-brand-amberSubtle/60 px-5 py-2.5 text-[10px] text-brand-amber" role="status">
          只显示最近 {summary.total} 条操作，更早记录未载入。
        </p>
      )}

      {isLoading ? (
        <div className="px-5 py-9 text-center" role="status">
          <p className="text-[13px] font-medium text-brand-secondary">正在读取只读操作摘要...</p>
        </div>
      ) : loadFailed ? (
        <div className="px-5 py-9 text-center" role="status">
          <p className="text-[13px] font-medium text-brand-amber">工具操作摘要暂时无法读取</p>
          <p className="mt-1 text-[11px] text-brand-tertiary">事件与错误记录仍可继续查看。</p>
        </div>
      ) : items.length === 0 ? (
        <div className="px-5 py-9 text-center">
          <p className="text-[13px] font-medium text-brand-secondary">当前任务还没有工具操作记录</p>
          <p className="mt-1 text-[11px] text-brand-tertiary">刷新页面或重新进入后，可读取新增记录。</p>
        </div>
      ) : (
        <ol aria-label="工具操作轨迹" className="divide-y divide-brand-ink/6 px-3 sm:px-5">
          {items.map((item) => {
            const colors = toneClasses[item.tone];
            return (
              <li key={item.id} className="relative grid grid-cols-[32px_minmax(0,1fr)] gap-3 py-4 sm:grid-cols-[36px_minmax(0,1fr)_auto] sm:items-start">
                <span className={`absolute inset-y-4 left-0 w-0.5 rounded-full ${colors.rail}`} aria-hidden="true" />
                <span className={`grid h-8 w-8 place-items-center rounded-xl ring-1 ring-inset ${colors.icon}`} aria-hidden="true">
                  <TraceIcon item={item} />
                </span>

                <div className="min-w-0">
                  <div className="flex flex-wrap items-center gap-2">
                    <strong className="text-[13px] font-bold text-brand-primary">{item.stageLabel}</strong>
                    <span className={`rounded-full px-2 py-0.5 text-[10px] font-bold ring-1 ring-inset ${colors.chip}`}>
                      {item.statusLabel}
                    </span>
                  </div>
                  <p className="mt-1 text-[11px] text-brand-tertiary">
                    执行方 <span className="font-mono text-brand-secondary">{item.actor}</span>
                  </p>
                  {(item.platform || item.scope) && (
                    <p className="mt-1 text-[11px] text-brand-tertiary">
                      范围{' '}
                      <span className="font-mono text-brand-secondary">
                        {[item.platform, item.scope].filter(Boolean).join(' / ')}
                      </span>
                    </p>
                  )}

                  {(item.errorCode || item.errorMessage) && (
                    <p className="mt-2 rounded-lg bg-brand-canvas px-2.5 py-2 text-[11px] leading-relaxed text-brand-secondary ring-1 ring-inset ring-brand-ink/6">
                      {item.errorCode && <code className="mr-1 font-mono font-bold text-current">{item.errorCode}</code>}
                      {item.errorMessage}
                    </p>
                  )}

                  <details className="mt-2 text-[10px] text-brand-tertiary">
                    <summary className="w-max cursor-pointer select-none rounded focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand-teal/40">
                      查看审计标识
                    </summary>
                    <dl className="mt-1.5 grid gap-1 rounded-lg bg-brand-canvas px-2.5 py-2 font-mono ring-1 ring-inset ring-brand-ink/6">
                      <div className="grid grid-cols-[72px_minmax(0,1fr)] gap-2">
                        <dt>operation</dt>
                        <dd className="truncate text-brand-secondary" title={item.id}>{compactId(item.id)}</dd>
                      </div>
                      <div className="grid grid-cols-[72px_minmax(0,1fr)] gap-2">
                        <dt>key</dt>
                        <dd className="truncate text-brand-secondary" title={item.operationKey}>{compactId(item.operationKey)}</dd>
                      </div>
                      {item.inputArtifactId && (
                        <div className="grid grid-cols-[72px_minmax(0,1fr)] gap-2">
                          <dt>artifact</dt>
                          <dd className="truncate text-brand-secondary" title={item.inputArtifactId}>{compactId(item.inputArtifactId)}</dd>
                        </div>
                      )}
                      {item.inputContentHash && (
                        <div className="grid grid-cols-[72px_minmax(0,1fr)] gap-2">
                          <dt>hash</dt>
                          <dd className="truncate text-brand-secondary" title={item.inputContentHash}>{compactId(item.inputContentHash)}</dd>
                        </div>
                      )}
                    </dl>
                  </details>
                </div>

                <time
                  dateTime={item.timestamp || undefined}
                  className="col-start-2 whitespace-nowrap text-[10px] font-mono text-brand-tertiary sm:col-start-3 sm:row-start-1"
                >
                  {item.timestamp ? formatTimestamp(item.timestamp, { includeYear: false }) : '时间未记录'}
                </time>
              </li>
            );
          })}
        </ol>
      )}
    </section>
  );
}
