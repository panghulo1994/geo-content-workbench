import clsx from 'clsx';
import {
  AlertTriangle,
  Check,
  CheckCircle2,
  Circle,
  Eye,
  FileDiff,
  FlaskConical,
  GitCompare,
  Layers3,
  Lock,
  ShieldCheck,
  Sparkles,
} from 'lucide-react';
import ToolTracePanel from '../activity/ToolTracePanel';
import Badge from '../ui/Badge';

type StageState = 'done' | 'review' | 'stopped' | 'pending';

const previewStages: Array<{
  title: string;
  detail: string;
  status: string;
  state: StageState;
}> = [
  {
    title: '选题与资料',
    detail: '已整理官方来源，并锁定文章适用边界。',
    status: '已完成',
    state: 'done',
  },
  {
    title: '事实核查',
    detail: '6 条关键事实已附来源，2 处口径标为待核实。',
    status: '已完成',
    state: 'done',
  },
  {
    title: '创作与质检',
    detail: '绝对化表述已收敛，封面文案等待人工复核。',
    status: '等你确认',
    state: 'review',
  },
  {
    title: '平台安全填充',
    detail: '预览环境不连接平台，不写草稿，也不触发发布。',
    status: '隔离停手',
    state: 'stopped',
  },
];

const previewOperations: unknown[] = [
  {
    operation_id: 'preview-op-003',
    operation_key: 'preview:safe-fill:blocked',
    stage_id: 'safe_fill',
    actor: 'preview-safety-gate',
    status: 'prepared',
    error_code: 'PREVIEW_ONLY',
    error_message: '隔离预览不连接平台，操作在执行前停手。',
    updated_at: '2026-09-01T03:18:00Z',
  },
  {
    operation_id: 'preview-op-002',
    operation_key: 'preview:draft:reconciled',
    stage_id: 'draft',
    actor: 'content-agent',
    status: 'reconciled',
    updated_at: '2026-09-01T03:16:00Z',
  },
  {
    operation_id: 'preview-op-001',
    operation_key: 'preview:fact-check:applied',
    stage_id: 'fact_check',
    actor: 'research-agent',
    status: 'applied',
    updated_at: '2026-09-01T03:12:00Z',
  },
];

const diffRows = [
  {
    field: '标题',
    before: '所有客户都适用同一套方案',
    after: '先确认目标客户和适用条件，再说明方案差异',
    reason: '补充适用边界',
  },
  {
    field: '政策口径',
    before: '新规已覆盖所有地区',
    after: '以下依据公开资料整理，地区差异仍需核实',
    reason: '标出待核信息',
  },
  {
    field: '行动建议',
    before: '现在立即购买',
    after: '先比较需求、成本和限制条件，再作决定',
    reason: '保留人工决策',
  },
];

const stageTone: Record<StageState, {
  icon: string;
  chip: string;
  rail: string;
}> = {
  done: {
    icon: 'bg-brand-teal text-white ring-brand-teal/20',
    chip: 'bg-brand-tealSubtle text-brand-teal ring-brand-teal/15',
    rail: 'bg-brand-teal',
  },
  review: {
    icon: 'bg-brand-amberSubtle text-brand-amber ring-brand-amber/20',
    chip: 'bg-brand-amberSubtle text-brand-amber ring-brand-amber/15',
    rail: 'bg-brand-amber',
  },
  stopped: {
    icon: 'bg-brand-redSubtle text-brand-red ring-brand-red/20',
    chip: 'bg-brand-redSubtle text-brand-red ring-brand-red/15',
    rail: 'bg-brand-red',
  },
  pending: {
    icon: 'bg-brand-elevated text-brand-tertiary ring-brand-ink/8',
    chip: 'bg-brand-elevated text-brand-tertiary ring-brand-ink/8',
    rail: 'bg-brand-line',
  },
};

function StageIcon({ state }: { state: StageState }) {
  if (state === 'done') return <Check size={16} strokeWidth={3} />;
  if (state === 'review') return <AlertTriangle size={16} />;
  if (state === 'stopped') return <Lock size={15} />;
  return <Circle size={14} />;
}

function SectionHeading({
  index,
  icon,
  title,
  subtitle,
  verdict,
  verdictTone = 'success',
}: {
  index: string;
  icon: React.ReactNode;
  title: string;
  subtitle: string;
  verdict: string;
  verdictTone?: 'success' | 'warning' | 'neutral';
}) {
  return (
    <header className="flex flex-col gap-3 border-b border-brand-ink/6 px-5 py-5 sm:flex-row sm:items-center sm:justify-between">
      <div className="flex min-w-0 items-center gap-3">
        <span className="grid h-10 w-10 flex-none place-items-center rounded-2xl bg-brand-tealSubtle text-brand-teal ring-1 ring-inset ring-brand-teal/12">
          {icon}
        </span>
        <div className="min-w-0">
          <p className="text-[10px] font-bold uppercase tracking-[0.18em] text-brand-tertiary">
            {index} · AI-NATIVE PATTERN
          </p>
          <h2 className="mt-1 text-[16px] font-bold tracking-tight text-brand-primary">{title}</h2>
          <p className="mt-1 text-[11px] leading-relaxed text-brand-tertiary">{subtitle}</p>
        </div>
      </div>
      <Badge tone={verdictTone}>{verdict}</Badge>
    </header>
  );
}

export default function AiNativePreview() {
  return (
    <main
      data-ai-native-preview="isolated"
      className="relative min-h-screen overflow-x-hidden bg-brand-canvas text-brand-primary"
    >
      <div aria-hidden="true" className="pointer-events-none absolute inset-x-0 top-0 h-[420px] overflow-hidden">
        <div className="absolute -left-24 -top-48 h-[420px] w-[420px] rounded-full bg-brand-teal/10 blur-3xl" />
        <div className="absolute right-[-140px] top-[-180px] h-[440px] w-[440px] rounded-full bg-brand-amber/8 blur-3xl" />
      </div>

      <div className="relative mx-auto w-full max-w-[1180px] px-4 pb-14 pt-5 sm:px-6 sm:pt-7 lg:px-8">
        <header className="flex flex-col gap-4 rounded-[24px] border border-brand-ink/7 bg-brand-surface/85 px-5 py-4 shadow-glass backdrop-blur-xl sm:flex-row sm:items-center sm:justify-between">
          <div className="flex min-w-0 items-center gap-3">
            <span className="grid h-11 w-11 flex-none place-items-center rounded-2xl bg-brand-inverted text-[17px] font-black text-brand-surface shadow-card-depth">
              税
            </span>
            <div className="min-w-0">
              <p className="text-[10px] font-bold uppercase tracking-[0.2em] text-brand-teal">
                TAX CONTENT AGENTS · LAB
              </p>
              <h1 className="mt-1 text-[17px] font-extrabold tracking-tight text-brand-primary sm:text-[19px]">
                AI 原生组件 · 隔离预览
              </h1>
            </div>
          </div>
          <div className="flex flex-wrap gap-2">
            <Badge tone="success" dot>仅限本地开发</Badge>
            <Badge tone="neutral">演示数据</Badge>
            <Badge tone="warning">无生产动作</Badge>
          </div>
        </header>

        <section
          aria-labelledby="preview-intro-title"
          className="mt-5 overflow-hidden rounded-[28px] border border-brand-ink/7 bg-brand-inverted text-white shadow-dark-card"
        >
          <div className="grid gap-8 px-6 py-8 sm:px-8 lg:grid-cols-[minmax(0,1.4fr)_minmax(280px,0.6fr)] lg:items-center lg:px-10 lg:py-10">
            <div>
              <div className="inline-flex items-center gap-2 rounded-full border border-white/12 bg-white/6 px-3 py-1.5 text-[10px] font-bold uppercase tracking-[0.16em] text-white/70">
                <FlaskConical size={13} aria-hidden="true" />
                ISOLATED PROTOTYPE · V1
              </div>
              <h2 id="preview-intro-title" className="mt-5 max-w-2xl text-[28px] font-black leading-[1.15] tracking-[-0.035em] sm:text-[36px]">
                把 AI 的过程说清楚，
                <span className="text-brand-tealLight">但不替人做决定。</span>
              </h2>
              <p className="mt-4 max-w-2xl text-[13px] leading-7 text-white/62 sm:text-[14px]">
                这版把外部项目里最值得借鉴的三种信息结构，换成企业营销创作智能体的真实语境。
                它不读取任务、不写数据库、不连接平台，只验证信息是否更清楚。
              </p>
            </div>

            <dl className="grid grid-cols-3 gap-2 lg:grid-cols-1">
              {[
                ['2 项', '建议接入', 'text-brand-tealLight'],
                ['1 项', '条件接入', 'text-brand-amber'],
                ['0 个', '业务动作', 'text-white'],
              ].map(([value, label, valueClass]) => (
                <div key={label} className="rounded-2xl border border-white/10 bg-white/5 px-3 py-3.5 sm:px-4">
                  <dt className="text-[10px] font-semibold text-white/45">{label}</dt>
                  <dd className={clsx('mt-1 text-[19px] font-black tracking-tight sm:text-[22px]', valueClass)}>{value}</dd>
                </div>
              ))}
            </dl>
          </div>

          <div className="grid border-t border-white/10 sm:grid-cols-3">
            {[
              [ShieldCheck, '零接口', '不初始化正式会话'],
              [Eye, '只读展示', '没有推进、重试或发布'],
              [Lock, '强制停手', '平台动作固定为不可用'],
            ].map(([Icon, title, detail]) => {
              const ItemIcon = Icon as typeof ShieldCheck;
              return (
                <div key={String(title)} className="flex items-center gap-3 border-b border-white/10 px-6 py-4 last:border-b-0 sm:border-b-0 sm:border-r sm:last:border-r-0">
                  <ItemIcon size={17} className="flex-none text-brand-tealLight" aria-hidden="true" />
                  <div>
                    <p className="text-[12px] font-bold text-white">{String(title)}</p>
                    <p className="mt-0.5 text-[10px] text-white/45">{String(detail)}</p>
                  </div>
                </div>
              );
            })}
          </div>
        </section>

        <div className="mt-5 grid items-start gap-5 lg:grid-cols-[0.84fr_1.16fr]">
          <section className="overflow-hidden rounded-[24px] border border-brand-ink/7 bg-brand-surface shadow-platform-card">
            <SectionHeading
              index="01"
              icon={<Layers3 size={19} aria-hidden="true" />}
              title="阶段总览"
              subtitle="按真实状态呈现阶段，不用位置猜进度"
              verdict="建议接入"
            />
            <ol aria-label="阶段总览演示" className="px-4 py-2 sm:px-5">
              {previewStages.map((stage, index) => {
                const colors = stageTone[stage.state];
                const isLast = index === previewStages.length - 1;
                return (
                  <li key={stage.title} className="relative grid grid-cols-[34px_minmax(0,1fr)] gap-3 py-3.5">
                    {!isLast && (
                      <span className={clsx('absolute bottom-[-2px] left-[16px] top-[42px] w-px', colors.rail)} aria-hidden="true" />
                    )}
                    <span className={clsx('grid h-8 w-8 place-items-center rounded-xl ring-1 ring-inset', colors.icon)} aria-hidden="true">
                      <StageIcon state={stage.state} />
                    </span>
                    <div className="min-w-0 pt-0.5">
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <strong className="text-[13px] font-bold text-brand-primary">{stage.title}</strong>
                        <span className={clsx('rounded-full px-2 py-0.5 text-[10px] font-bold ring-1 ring-inset', colors.chip)}>
                          {stage.status}
                        </span>
                      </div>
                      <p className="mt-1 text-[11px] leading-relaxed text-brand-tertiary">{stage.detail}</p>
                    </div>
                  </li>
                );
              })}
            </ol>
            <div className="border-t border-brand-ink/6 bg-brand-elevated/55 px-5 py-3.5">
              <p className="flex items-start gap-2 text-[10px] leading-relaxed text-brand-secondary">
                <ShieldCheck size={13} className="mt-0.5 flex-none text-brand-teal" aria-hidden="true" />
                正式接入时，执行中状态还需叠加 stage_runs 租约；不能只看任务总状态。
              </p>
            </div>
          </section>

          <article className="min-w-0">
            <div className="mb-3 flex flex-col gap-2 px-1 sm:flex-row sm:items-end sm:justify-between">
              <div>
                <p className="text-[10px] font-bold uppercase tracking-[0.18em] text-brand-tertiary">02 · AI-NATIVE PATTERN</p>
                <h2 className="mt-1 text-[16px] font-bold tracking-tight text-brand-primary">可解释的工具轨迹</h2>
                <p className="mt-1 text-[11px] text-brand-tertiary">复用系统现有的安全白名单投影，不泄露正文与原始载荷</p>
              </div>
              <Badge tone="success">已具备，可扩展</Badge>
            </div>
            <ToolTracePanel demo operations={previewOperations} />
          </article>
        </div>

        <section className="mt-5 overflow-hidden rounded-[24px] border border-brand-ink/7 bg-brand-surface shadow-platform-card">
          <SectionHeading
            index="03"
            icon={<FileDiff size={19} aria-hidden="true" />}
            title="内容修订对比"
            subtitle="让事实口径和措辞变化可审阅，而不是只给最终稿"
            verdict="条件接入"
            verdictTone="warning"
          />

          <div className="border-b border-brand-ink/6 bg-brand-amberSubtle/55 px-5 py-3">
            <p className="flex items-start gap-2 text-[10px] leading-relaxed text-brand-amber">
              <AlertTriangle size={13} className="mt-0.5 flex-none" aria-hidden="true" />
              以下为演示数据，不代表当前任务。正式接入前需补一条只读的产物版本历史契约。
            </p>
          </div>

          <div className="hidden overflow-x-auto sm:block">
            <table className="w-full table-fixed border-collapse text-left">
              <caption className="sr-only">内容修订对比演示数据</caption>
              <thead className="bg-brand-elevated/60 text-[10px] font-bold uppercase tracking-[0.08em] text-brand-tertiary">
                <tr>
                  <th className="w-[12%] px-5 py-3">变化位置</th>
                  <th className="w-[29%] px-5 py-3">当前稿</th>
                  <th className="w-[39%] px-5 py-3">建议稿</th>
                  <th className="w-[20%] px-5 py-3">修订判断</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-brand-ink/6">
                {diffRows.map((row) => (
                  <tr key={row.field} className="align-top">
                    <th scope="row" className="px-5 py-4 text-[11px] font-bold text-brand-primary">{row.field}</th>
                    <td className="px-5 py-4 text-[11px] leading-relaxed text-brand-secondary">
                      <span className="rounded bg-brand-redSubtle px-1 py-0.5 text-brand-red line-through decoration-brand-red/35">{row.before}</span>
                    </td>
                    <td className="px-5 py-4 text-[11px] leading-relaxed text-brand-primary">
                      <span className="rounded bg-brand-tealSubtle px-1 py-0.5">{row.after}</span>
                    </td>
                    <td className="px-5 py-4">
                      <span className="inline-flex rounded-full bg-brand-tealSubtle px-2 py-1 text-[10px] font-bold text-brand-teal ring-1 ring-inset ring-brand-teal/15">
                        {row.reason}
                      </span>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          <div className="divide-y divide-brand-ink/6 sm:hidden">
            {diffRows.map((row) => (
              <article key={row.field} className="px-5 py-4">
                <div className="flex items-center justify-between gap-3">
                  <h3 className="text-[12px] font-bold text-brand-primary">{row.field}</h3>
                  <span className="rounded-full bg-brand-tealSubtle px-2 py-0.5 text-[9px] font-bold text-brand-teal">{row.reason}</span>
                </div>
                <div className="mt-3 grid gap-2 text-[11px] leading-relaxed">
                  <p className="rounded-xl bg-brand-redSubtle/65 px-3 py-2 text-brand-red">
                    <span className="mr-2 text-[9px] font-bold opacity-60">原</span>{row.before}
                  </p>
                  <p className="rounded-xl bg-brand-tealSubtle px-3 py-2 text-brand-primary">
                    <span className="mr-2 text-[9px] font-bold text-brand-teal">新</span>{row.after}
                  </p>
                </div>
              </article>
            ))}
          </div>
        </section>

        <section aria-labelledby="preview-verdict-title" className="mt-5 rounded-[24px] border border-brand-ink/7 bg-brand-surface px-5 py-5 shadow-card-depth sm:px-6">
          <div className="flex items-center gap-3">
            <span className="grid h-9 w-9 place-items-center rounded-xl bg-brand-inverted text-white">
              <Sparkles size={17} aria-hidden="true" />
            </span>
            <div>
              <p className="text-[10px] font-bold uppercase tracking-[0.16em] text-brand-tertiary">PREVIEW VERDICT</p>
              <h2 id="preview-verdict-title" className="mt-0.5 text-[15px] font-bold text-brand-primary">这版建议怎么接</h2>
            </div>
          </div>
          <div className="mt-4 grid gap-3 md:grid-cols-3">
            {[
              [CheckCircle2, '先接阶段总览', '替换“只看位置”的进度感知，保留人工门禁。', 'text-brand-teal', 'bg-brand-tealSubtle'],
              [GitCompare, '再补修订对比', '先有只读版本历史，再展示真实差异。', 'text-brand-amber', 'bg-brand-amberSubtle'],
              [Lock, '不接自动批准', '倒计时、自动推进、自动发布继续排除。', 'text-brand-red', 'bg-brand-redSubtle'],
            ].map(([Icon, title, detail, iconColor, iconBackground]) => {
              const ItemIcon = Icon as typeof CheckCircle2;
              return (
                <div key={String(title)} className="flex gap-3 rounded-2xl border border-brand-ink/6 bg-brand-elevated/45 p-4">
                  <span className={clsx('grid h-8 w-8 flex-none place-items-center rounded-xl', String(iconColor), String(iconBackground))}>
                    <ItemIcon size={15} aria-hidden="true" />
                  </span>
                  <div>
                    <h3 className="text-[12px] font-bold text-brand-primary">{String(title)}</h3>
                    <p className="mt-1 text-[10px] leading-relaxed text-brand-tertiary">{String(detail)}</p>
                  </div>
                </div>
              );
            })}
          </div>
        </section>

        <footer className="mt-5 flex flex-col gap-2 px-1 text-[10px] text-brand-tertiary sm:flex-row sm:items-center sm:justify-between">
          <p>企业营销创作智能体 · AI Native UI Exploration</p>
          <p>隔离预览 / 演示数据 / 无生产动作</p>
        </footer>
      </div>
    </main>
  );
}
