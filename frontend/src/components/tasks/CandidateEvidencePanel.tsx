import { BookOpenCheck, Database, ShieldCheck } from 'lucide-react';
import type { TopicCandidateEvidenceSelection } from '../../utils/topicCandidateEvidence';

const CONFIDENCE_LABELS: Record<string, string> = {
  high: '高',
  medium: '中',
  low: '低',
};

function formatNumber(value: number | null): string {
  return value === null ? '—' : value.toLocaleString('zh-CN');
}

function unavailableMessage(status: TopicCandidateEvidenceSelection['status']): string {
  if (status === 'loading') return '正在读取当前产物的持久化依据…';
  if (status === 'transport_error') return '持久化依据读取失败，请稍后刷新；本卡不会改用实时补算数据。';
  if (status === 'contract_mismatch') return '证据契约版本不匹配，本卡已停止展示。';
  if (status === 'identity_mismatch') return '证据与当前任务或产物版本不一致，本卡已停止展示。';
  if (status === 'not_found') return '当前候选没有可精确匹配的证据。';
  return '当前候选的证据尚未准备好。';
}

export default function CandidateEvidencePanel({
  selection,
}: {
  selection: TopicCandidateEvidenceSelection;
}) {
  return (
    <section
      aria-label="选题依据详情"
      className="mt-3 rounded-xl border border-brand-ink/8 bg-brand-canvas/55 p-3 text-[11px] leading-relaxed text-brand-secondary"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-1.5 font-bold text-brand-primary">
          <BookOpenCheck size={13} aria-hidden="true" />
          选题依据
        </div>
        <span className="rounded-full bg-brand-ink/5 px-2 py-0.5 text-[10px] font-semibold text-brand-tertiary">
          只读参考
        </span>
      </div>

      {selection.status !== 'ready' ? (
        <p className="mt-2 whitespace-normal break-words text-brand-tertiary">
          {unavailableMessage(selection.status)}
        </p>
      ) : (
        <div className="mt-2 grid grid-cols-1 gap-2 sm:grid-cols-2">
          <div className="rounded-lg border border-brand-ink/6 bg-brand-surface p-2.5">
            <div className="flex items-center gap-1.5 font-semibold text-brand-primary">
              <Database size={12} aria-hidden="true" />
              历史表现快照
            </div>
            <dl className="mt-1.5 space-y-1 whitespace-normal break-words">
              <div className="flex flex-wrap justify-between gap-x-3">
                <dt>样本数</dt>
                <dd>{formatNumber(selection.evidence.historyReference.sampleCount)} 篇</dd>
              </div>
              <div className="flex flex-wrap justify-between gap-x-3">
                <dt>平均阅读</dt>
                <dd>{formatNumber(selection.evidence.historyReference.meanReads)}</dd>
              </div>
              <div className="flex flex-wrap justify-between gap-x-3">
                <dt>置信度</dt>
                <dd>
                  {selection.evidence.historyReference.confidence
                    ? CONFIDENCE_LABELS[selection.evidence.historyReference.confidence] || '未标注'
                    : '—'}
                </dd>
              </div>
            </dl>
          </div>

          <div className="rounded-lg border border-brand-ink/6 bg-brand-surface p-2.5">
            <div className="flex items-center gap-1.5 font-semibold text-brand-primary">
              <ShieldCheck size={12} aria-hidden="true" />
              发布历史检查
            </div>
            <p className="mt-1.5 whitespace-normal break-words">
              {selection.evidence.publicationHistoryCheck.message || '未提供可展示的检查说明。'}
            </p>
            <p className="mt-1 text-brand-tertiary">
              结构化匹配：{formatNumber(selection.evidence.publicationHistoryCheck.matchCount)} 条
              {selection.evidence.publicationHistoryCheck.matchesTruncated ? '（仅显示部分）' : ''}
            </p>
          </div>

          {selection.evidence.publicationHistoryCheck.matches.length > 0 && (
            <div className="rounded-lg border border-brand-amber/20 bg-brand-amberSubtle p-2.5 sm:col-span-2">
              <p className="font-semibold text-brand-amber">可能相关的历史标题</p>
              <ul className="mt-1.5 space-y-1 whitespace-normal break-words">
                {selection.evidence.publicationHistoryCheck.matches.map((match) => (
                  <li key={match.recordId}>
                    {match.title} · {match.platform}
                  </li>
                ))}
              </ul>
            </div>
          )}

          <div className="rounded-lg border border-brand-ink/6 bg-brand-surface p-2.5 sm:col-span-2">
            <p className="font-semibold text-brand-primary">知识库与来源映射</p>
            <p className="mt-1 whitespace-normal break-words text-brand-tertiary">
              {selection.evidence.sourceContext.message || '当前没有可核验的候选级来源映射。'}
            </p>
          </div>
        </div>
      )}

      <p className="mt-2 whitespace-normal break-words text-[10px] text-brand-tertiary">
        这些信息只帮助人工判断，不会替你选择，也不会触发任何写入。
      </p>
    </section>
  );
}
