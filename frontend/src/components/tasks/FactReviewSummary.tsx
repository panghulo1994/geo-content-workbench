import clsx from 'clsx';
import type { TaskView } from '../../api/types';

export default function FactReviewSummary({ gate }: { gate: NonNullable<TaskView['open_gates']>[0] }) {
  const review = gate?.review;
  
  if (!review) {
    return <div className="p-4 bg-brand-elevated border border-brand-ink/10 rounded-xl text-[13px] text-brand-secondary">事实核查结果暂不可用，请退回上一步后重试。</div>;
  }

  const { mode, source_document, quick_pass, summary, facts = [], risks = [] } = review as any;
  const sourceLabel = source_document 
    ? `上传文档：${source_document.filename} ${source_document.char_count ? '· ' + source_document.char_count + ' 字' : ''}`
    : '未上传 MD 文档，按普通脱稿分析处理';

  const gaps = facts.filter((f: any) => f.has_evidence_gap);
  // 长文与微头条是两个独立选题，任一槽位没有事实条目，该平台的文案就没有事实基准。
  const slotCounts = summary?.topic_slot_counts;
  const slotRows = slotCounts
    ? [
        { label: '长文选题', value: slotCounts.long_form || 0 },
        { label: '微头条选题', value: slotCounts.micro_headline || 0 },
      ]
    : [];
  const hasSlotData = slotRows.some((row) => row.value > 0);
  
  return (
    <div className="flex flex-col gap-4 mt-2 mb-6">
      <div className="flex items-center justify-between p-3.5 bg-brand-tealSubtle text-brand-teal rounded-xl">
        <strong className="text-[14px]">
          {mode === 'document' ? '文档创作核验模式' : '普通创作核验模式'}
        </strong>
        <span className="text-[12px] opacity-80">{sourceLabel}</span>
      </div>
      
      <div className="grid grid-cols-4 gap-3">
        {[
          { label: '事实条目', value: summary?.fact_count || 0 },
          { label: '字段完整', value: summary?.verified_count || 0 },
          { label: '证据缺口', value: summary?.evidence_gap_count || 0, isWarn: summary?.evidence_gap_count > 0 },
          { label: '高风险项', value: summary?.high_risk_count || 0, isWarn: summary?.high_risk_count > 0 },
        ].map((item, idx) => (
          <div key={idx} className={clsx(
            "flex flex-col p-3 rounded-lg border bg-brand-elevated",
            item.isWarn ? "border-brand-amber/30 text-brand-amber" : "border-brand-ink/5 text-brand-primary"
          )}>
            <strong className="text-[18px] font-extrabold mb-0.5">{item.value}</strong>
            <span className="text-[11px] text-brand-secondary font-medium">{item.label}</span>
          </div>
        ))}
      </div>

      {hasSlotData && (
        <div className="flex items-center gap-3 px-4 py-2.5 rounded-xl border border-brand-ink/5 bg-brand-elevated">
          <span className="text-[12px] text-brand-secondary font-medium">选题槽位覆盖</span>
          {slotRows.map((row) => (
            <span
              key={row.label}
              className={clsx(
                "text-[12px] font-semibold",
                row.value > 0 ? "text-brand-primary" : "text-brand-amber"
              )}
            >
              {row.label} {row.value} 条{row.value > 0 ? '' : '（缺，该选题无事实基准）'}
            </span>
          ))}
        </div>
      )}

      {quick_pass && (
        <div className={clsx(
          "px-4 py-3 rounded-xl border text-[13px] font-medium",
          quick_pass.available ? "bg-brand-tealSubtle border-brand-teal/20 text-brand-teal" : "bg-brand-amberSubtle border-brand-amber/20 text-brand-amber"
        )}>
           {quick_pass.reason || "需人工进一步核对后再决定。"}
        </div>
      )}

      {(risks.length > 0 || gaps.length > 0) && (
        <div className="flex flex-col gap-3 mt-2">
           <h4 className="text-[13.5px] font-bold text-brand-primary">遗留高风险与未完整证据</h4>
           {risks.map((r: any, i: number) => (
              <div key={`risk-${i}`} className="p-3.5 bg-brand-surface border border-brand-amber/30 rounded-lg shadow-sm">
                 <strong className="block text-[13px] text-brand-primary mb-1">{r.index || i+1}. {r.claim}</strong>
                 <p className="text-[12px] text-brand-secondary leading-relaxed">{r.reason || r.suggested_action}</p>
              </div>
           ))}
           {gaps.map((g: any, i: number) => (
              <div key={`gap-${i}`} className="p-3.5 bg-brand-surface border border-brand-amber/30 rounded-lg shadow-sm">
                 <strong className="block text-[13px] text-brand-primary mb-1">{g.index || i+1}. {g.claim}</strong>
                 <p className="text-[12px] text-brand-amber font-medium">包含证据缺口</p>
              </div>
           ))}
        </div>
      )}
    </div>
  );
}
