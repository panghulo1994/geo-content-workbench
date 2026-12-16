import { useEffect, useMemo, useRef, useState } from 'react';
import { toast } from 'sonner';
import { Check, MousePointerClick } from 'lucide-react';
import { labelTaskStatus, platformLabels } from '../../utils/formatters';
import { fetcher, useTasks, useTopicCandidateEvidence } from '../../api/fetcher';
import { autoAdvanceTask } from '../../utils/advance';
import type { Artifact, TaskView } from '../../api/types';
import { selectTopicCandidateEvidence } from '../../utils/topicCandidateEvidence';
import { isTopicSelectionPending } from '../../utils/taskState';
import Button from '../ui/Button';
import { Card } from '../ui/Card';
import { CANDIDATE_GROUPS, extractCandidateId } from '../../utils/topicCandidateGroups';
import CandidateEvidencePanel from './CandidateEvidencePanel';

type TopicCandidate = {
  id: string;
  title?: string;
  research_direction?: string;
  proposed_direction?: string;
  topic?: string;
  angle?: string;
  entry_angle?: string;
  reader_value?: string;
  risk_boundary?: string;
  risk?: string;
  platform_fit?: string[];
  history_reference?: {
    status?: string;
    source?: string;
    sample_count?: number;
    mean_reads?: number;
    confidence?: string;
  };
  publication_history_check?: string | {
    status?: string;
    reason?: string;
  };
};

type TopicContent = {
  missing_information?: unknown;
  [key: string]: unknown;
};

type CandidateGroup = {
  key: string;
  sourceKeys: readonly string[];
  label: string;
  candidates: TopicCandidate[];
};

function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function asCandidates(value: unknown, fallbackPrefix: string): TopicCandidate[] {
  if (!Array.isArray(value)) return [];
  return value
    .map((item, index): TopicCandidate | null => {
      const record = asRecord(item);
      if (!record) return null;
      const hasAnyIdKey = 'id' in record || 'candidate_id' in record || 'topic_id' in record || 'code' in record;
      const extracted = extractCandidateId(record);
      const id = extracted ?? (hasAnyIdKey ? null : `${fallbackPrefix}-${index + 1}`);
      if (!id) return null;
      return {
        ...record,
        id,
      } as TopicCandidate;
    })
    .filter((item): item is TopicCandidate => item !== null);
}

function candidateTitle(candidate: TopicCandidate): string {
  return (
    candidate.title ||
    candidate.research_direction ||
    candidate.proposed_direction ||
    candidate.topic ||
    candidate.id
  );
}

function candidateDetail(candidate: TopicCandidate): string {
  return (
    candidate.angle ||
    candidate.entry_angle ||
    candidate.reader_value ||
    candidate.research_direction ||
    '确认后进入事实核查。'
  );
}

function findCandidates(content: TopicContent | null, sourceKeys: readonly string[], groupKey: string): TopicCandidate[] {
  if (!content) return [];
  const prefix = groupKey === 'micro_headline_candidates' ? 'M' : 'L';
  for (const key of sourceKeys) {
    const candidates = asCandidates(content[key], prefix);
    if (candidates.length > 0) return candidates;
  }
  return [];
}

export function buildCandidateHistoryView(candidate: TopicCandidate) {
  const reference = candidate.history_reference;
  const rawSampleCount = reference?.sample_count;
  const sampleCount = typeof rawSampleCount === 'number' && Number.isFinite(rawSampleCount)
    ? Math.max(0, Math.trunc(rawSampleCount))
    : 0;
  const hasHistory = reference?.status === 'ok' && sampleCount > 0;
  const source = typeof reference?.source === 'string' && reference.source.trim()
    ? reference.source.trim()
    : '数据系统历史发布表现';
  const confidenceLabels: Record<string, string> = {
    high: '高',
    medium: '中',
    low: '低',
  };
  const confidenceLabel = hasHistory
    ? confidenceLabels[String(reference?.confidence || '').toLowerCase()] || '未标注'
    : '暂无';
  const rawMeanReads = reference?.mean_reads;
  const meanReads = hasHistory && typeof rawMeanReads === 'number' && Number.isFinite(rawMeanReads)
    ? rawMeanReads
    : null;

  const rawPublicationCheck = candidate.publication_history_check;
  const legacyPublicationCheckText = typeof rawPublicationCheck === 'string'
    ? rawPublicationCheck.trim()
    : '';
  const publicationCheck = typeof rawPublicationCheck === 'object'
    ? rawPublicationCheck
    : undefined;
  const publicationStatus = publicationCheck?.status;
  let publicationStatusLabel = '未提供检查结果';
  let publicationTone = 'neutral';
  if (legacyPublicationCheckText) {
    publicationStatusLabel = '已有历史检查说明';
  } else if (publicationStatus === 'possible_match') {
    publicationStatusLabel = '可能重复，需人工判断';
    publicationTone = 'warning';
  } else if (publicationStatus === 'no_possible_match') {
    publicationStatusLabel = '未发现明显重复';
    publicationTone = 'safe';
  } else if (publicationStatus === 'not_checked') {
    publicationStatusLabel = '未完成检查';
  } else if (publicationStatus === 'unavailable') {
    publicationStatusLabel = '检查不可用';
  } else if (publicationStatus === 'ready') {
    publicationStatusLabel = '历史目录扫描已完成';
  } else if (publicationStatus) {
    publicationStatusLabel = '检查状态未知';
  }

  return {
    performance: {
      hasHistory,
      source,
      sampleCount,
      confidenceLabel,
      meanReads,
      statusLabel: hasHistory ? '有历史样本' : '暂无可用历史样本',
    },
    publicationCheck: {
      statusLabel: publicationStatusLabel,
      reason: legacyPublicationCheckText || (
        typeof publicationCheck?.reason === 'string' && publicationCheck.reason.trim()
        ? publicationCheck.reason.trim()
        : null
      ),
      tone: publicationTone,
    },
  };
}

export default function TopicResultPanel({
  taskView,
  artifacts,
}: {
  taskView: TaskView;
  artifacts: Artifact[];
}) {
  const [isSubmitting, setIsSubmitting] = useState(false);
  const submissionLock = useRef(false);
  const [selections, setSelections] = useState<Record<string, string>>({});
  const [activeTab, setActiveTab] = useState<string>('long_form_candidates');
  const { mutate } = useTasks();
  const {
    data: candidateEvidence,
    error: candidateEvidenceError,
    isLoading: candidateEvidenceLoading,
  } = useTopicCandidateEvidence(taskView.task?.task_id);

  const artifact = artifacts.find((item) => item.artifact_type === 'topic_brief');
  const content = asRecord(artifact?.content) as TopicContent | null;
  const platforms = taskView.task?.target_platforms || [];
  const requiredGroupKeys = useMemo(
    () => [
      ...(platforms.some((platform) => platform !== 'toutiao_micro') ? ['long_form_candidates'] : []),
      ...(platforms.includes('toutiao_micro') ? ['micro_headline_candidates'] : []),
    ],
    [platforms],
  );

  const groups: CandidateGroup[] = useMemo(
    () =>
      CANDIDATE_GROUPS
        .map((group) => ({
          ...group,
          candidates: findCandidates(content, group.sourceKeys, group.key),
        }))
        .filter((group) => requiredGroupKeys.includes(group.key) && group.candidates.length > 0),
    [content, requiredGroupKeys],
  );

  useEffect(() => {
    setSelections({});
  }, [taskView.task?.task_id, artifact?.artifact_id]);

  useEffect(() => {
    if (groups.length > 0 && !groups.some((g) => g.key === activeTab)) {
      setActiveTab(groups[0].key);
    }
  }, [groups, activeTab]);

  const platformText = platforms.length
    ? platforms.map((platform) => platformLabels[platform] || platform).join('、')
    : '当前任务平台';
  const selectionReady = requiredGroupKeys.every((key) =>
    groups.find((group) => group.key === key)?.candidates.some((candidate) => candidate.id === selections[key]),
  );
  const selectedCandidates = groups.flatMap((group) => {
    const candidate = group.candidates.find((item) => item.id === selections[group.key]);
    return candidate ? [{ group: group.label, candidate }] : [];
  });
  const activeGroup = groups.find((g) => g.key === activeTab) || groups[0];

  const selectCandidate = (groupKey: string, candidateId: string) => {
    if (isSubmitting || submissionLock.current) return;
    setSelections((current) => ({ ...current, [groupKey]: candidateId }));
  };

  const handleCandidateKeyDown = (
    event: React.KeyboardEvent<HTMLElement>,
    groupKey: string,
    candidateId: string,
  ) => {
    if (event.key !== 'Enter' && event.key !== ' ') return;
    event.preventDefault();
    selectCandidate(groupKey, candidateId);
  };

  const parentReady = isTopicSelectionPending(taskView);
  const childCreated = (taskView.events || []).some(
    (event) => event.event_type === 'control.topic_child_created',
  );
  const handleCreateChild = async () => {
    if (isSubmitting || submissionLock.current || !taskView.task || !selectionReady || !parentReady) return;
    const parentId = taskView.task.task_id;
    const candidateSelections = requiredGroupKeys.map((candidateGroup) => ({
      candidate_id: selections[candidateGroup],
      candidate_group: candidateGroup,
    }));
    if (candidateSelections.some((selection) => !selection.candidate_id)) return;

    submissionLock.current = true;
    setIsSubmitting(true);
    let confirmedChildId = '';
    try {
      const created = (await fetcher(`/api/tasks/${encodeURIComponent(parentId)}/create-from-topic`, {
        method: 'POST',
        body: JSON.stringify({ candidate_selections: candidateSelections }),
      })) as TaskView & {
        baseline_child_reused?: boolean;
        baseline_action?: { status?: string };
      };
      const childId = typeof created?.task?.task_id === 'string' ? created.task.task_id.trim() : '';
      if (!childId || childId === parentId) {
        throw new Error('创建接口未返回可核对的子任务身份，请刷新任务列表核对后继续');
      }
      confirmedChildId = childId;
      if (created.baseline_action?.status === 'pending') {
        toast.warning('完整创作任务已建立，行业基线行动关联待恢复；请在原任务查看关联状态。', { duration: 12000 });
      }
      await mutate();
      if (created.baseline_child_reused === true) {
        toast.info(`已复用完整创作任务 ${childId}，请在原任务查看或继续。`, { duration: 10000 });
        return;
      }
      toast.success('选题已确认，开始自动创作');
      const result = await autoAdvanceTask(childId, { mutate });
      if (result.outcome === 'error') {
        throw result.error instanceof Error ? result.error : new Error('自动推进失败');
      }
      if (result.outcome === 'needs_operator') {
        toast.warning(result.reason || '流程已暂停，请人工核对后再继续');
      } else if (result.outcome === 'gone') {
        toast.info(`完整创作任务 ${childId} 已建立，当前工作区已切换，请打开该任务后继续。`, { duration: 10000 });
      }
    } catch (error: unknown) {
      const message = error instanceof Error ? error.message : '未知错误';
      if (message.includes('TOPIC_PARENT_NOT_READY') || message.includes('选题任务尚未完成')) {
        await mutate();
        toast.warning('父任务当前状态尚不允许创建完整创作任务，已刷新任务状态；候选选择已保留。');
        return;
      }
      toast.error(confirmedChildId
        ? `完整创作任务 ${confirmedChildId} 已建立，后续操作未完成：${message}`
        : `创建完整工作流任务失败：${message}`);
    } finally {
      submissionLock.current = false;
      setIsSubmitting(false);
    }
  };


  if (!groups.length) {
    const missing = Array.isArray(content?.missing_information)
      ? content.missing_information.filter((item): item is string => typeof item === 'string')
      : [];
    return (
      <Card>
        <div className="px-5 py-6">
          <h2 className="text-[15px] font-semibold text-brand-primary">当前没有可用的选题候选</h2>
          <p className="mt-2 text-[13px] text-brand-secondary">
            {missing.length ? `需要补充：${missing.join('、')}` : '请补充 MD 文档或选题方向后重新推进。'}
          </p>
        </div>
      </Card>
    );
  }

  return (
    <Card className="overflow-hidden border-brand-amber/25 shadow-[0_2px_14px_rgba(217,119,6,0.06)]">
      <div className="flex items-start justify-between gap-3 border-b border-brand-ink/6 bg-brand-surface px-4 py-3 sm:px-5">
        <div className="min-w-0">
          <p className="text-[11px] font-semibold text-brand-amber">{parentReady ? '下一步：选选题' : '候选选题'}</p>
          <h2 className="mt-0.5 text-[16px] font-bold tracking-tight text-brand-primary">
            长文和微头条各选 1 个
          </h2>
          <p className="mt-1 text-[12px] leading-relaxed text-brand-secondary">
            平台：{platformText}
          </p>
        </div>
        <div className="flex flex-none items-center gap-1.5 rounded-full bg-brand-amberSubtle px-2.5 py-1 text-[11px] font-semibold text-brand-amber">
          <MousePointerClick size={12} />
          {parentReady ? '等你选择' : childCreated ? '选题已确认' : '父任务尚未就绪'}
        </div>
      </div>

      {!parentReady && (
        <p role="status" className="border-b border-brand-ink/6 px-4 py-3 text-[12px] leading-relaxed text-brand-secondary sm:px-5">
          {childCreated
            ? '完整创作任务已创建，候选保留供查看。'
            : `父任务尚未就绪（当前状态：${labelTaskStatus(taskView.task?.status || '未知')}），暂不能开始创作。候选和当前选择会保留，待父任务完成或进入等待人工状态后可继续。`}
        </p>
      )}

      <div className="sticky top-0 z-20 border-b border-brand-ink/8 bg-brand-surface/95 backdrop-blur-md">
        <div className="flex flex-col gap-2.5 px-4 py-3 sm:flex-row sm:items-center sm:justify-between sm:px-5">
          <div className="min-w-0" aria-live="polite">
            {selectedCandidates.length > 0 ? (
              <>
                <p className="text-[11px] font-semibold text-brand-teal">
                  已选 {selectedCandidates.length}/{requiredGroupKeys.length}
                </p>
                <p
                  className="mt-0.5 truncate text-[12px] font-semibold text-brand-primary"
                  title={selectedCandidates
                    .map(({ group, candidate }) => `${group}：${candidateTitle(candidate)}`)
                    .join('；')}
                >
                  {selectedCandidates
                    .map(({ group, candidate }) => `${group}：${candidateTitle(candidate)}`)
                    .join('；')}
                </p>
              </>
            ) : (
              <p className="text-[12px] font-semibold text-brand-primary">
                先选长文，再切到「微头条」选一条
              </p>
            )}
          </div>
          <Button
            size="md"
            loading={isSubmitting}
            disabled={!selectionReady || !parentReady}
            onClick={() => void handleCreateChild()}
            className="w-full flex-none sm:w-auto"
          >
            {!isSubmitting && <Check size={15} />}
            {isSubmitting ? '启动中…' : '开始创作'}
          </Button>
        </div>

        {groups.length > 1 && (
          <div
            role="tablist"
            aria-label="选题候选分组"
            className="flex gap-1 px-3 pb-0 sm:px-4"
          >
            {groups.map((g) => {
              const isActive = activeTab === g.key;
              const hasSelected = Boolean(selections[g.key]);
              return (
                <button
                  key={g.key}
                  id={`${g.key}-tab`}
                  type="button"
                  role="tab"
                  aria-selected={isActive}
                  aria-controls={`${g.key}-panel`}
                  onClick={() => setActiveTab(g.key)}
                  className={`-mb-px flex items-center gap-1.5 border-b-2 px-3 py-2.5 text-[13px] font-bold transition-colors ${
                    isActive
                      ? 'border-brand-teal text-brand-primary'
                      : 'border-transparent text-brand-tertiary hover:text-brand-secondary'
                  }`}
                >
                  <span>{g.label}</span>
                  <span
                    className={`rounded-full px-1.5 py-0.5 text-[10px] font-mono ${
                      hasSelected
                        ? 'bg-brand-tealSubtle text-brand-teal'
                        : 'bg-brand-ink/5 text-brand-tertiary'
                    }`}
                  >
                    {hasSelected ? '已选' : `${g.candidates.length}`}
                  </span>
                </button>
              );
            })}
          </div>
        )}
      </div>

      {activeGroup && (
        <section
          id={`${activeGroup.key}-panel`}
          role={groups.length > 1 ? 'tabpanel' : undefined}
          className="bg-brand-canvas px-3 py-3 sm:px-4 sm:py-4"
          aria-labelledby={groups.length > 1 ? `${activeGroup.key}-tab` : `${activeGroup.key}-title`}
        >
          <div className="mb-2 flex items-center justify-between gap-2 px-1">
            <h3 id={`${activeGroup.key}-title`} className="text-[13px] font-bold text-brand-primary">
              {activeGroup.label}
              <span className="ml-1.5 font-mono text-[11px] font-semibold text-brand-tertiary">
                共 {activeGroup.candidates.length} 条
              </span>
            </h3>
            <span className="text-[11px] text-brand-tertiary">点卡片选 1 个</span>
          </div>

          <div
            role="radiogroup"
            aria-labelledby={`${activeGroup.key}-title`}
            className="grid grid-cols-1 gap-2 sm:grid-cols-2"
          >
            {activeGroup.candidates.map((candidate) => {
              const selected = selections[activeGroup.key] === candidate.id;
              const evidenceSelection = selected
                ? selectTopicCandidateEvidence(candidateEvidence, {
                    taskId: taskView.task?.task_id || '',
                    artifactId: artifact?.artifact_id || '',
                    contentHash: artifact?.content_hash || '',
                    candidateGroup: activeGroup.key,
                    candidateId: candidate.id,
                  }, {
                    error: candidateEvidenceError,
                    isLoading: candidateEvidenceLoading,
                  })
                : null;
              return (
                <article
                  key={candidate.id}
                  role="radio"
                  aria-checked={selected}
                  aria-label={`${activeGroup.label}：${candidateTitle(candidate)}`}
                  tabIndex={isSubmitting ? -1 : 0}
                  onClick={() => selectCandidate(activeGroup.key, candidate.id)}
                  onKeyDown={(event) => handleCandidateKeyDown(event, activeGroup.key, candidate.id)}
                  className={`flex cursor-pointer gap-2.5 rounded-xl border bg-brand-surface p-3 outline-none transition-all hover:border-brand-teal/40 focus-visible:ring-2 focus-visible:ring-brand-teal/30 ${
                    selected ? 'border-brand-teal ring-2 ring-brand-teal/15' : 'border-brand-ink/8'
                  }`}
                >
                  <span className="mt-0.5 inline-flex h-5 min-w-5 flex-none items-center justify-center rounded bg-brand-ink/5 px-1 font-mono text-[10px] font-bold text-brand-tertiary">
                    {candidate.id}
                  </span>
                  <div className="min-w-0 flex-1">
                    <h4 className="line-clamp-2 text-[13px] font-bold leading-snug text-brand-primary">
                      {candidateTitle(candidate)}
                    </h4>
                    <p className="mt-1 line-clamp-2 text-[11px] leading-relaxed text-brand-secondary">
                      {candidateDetail(candidate)}
                    </p>
                    {evidenceSelection && (
                      <CandidateEvidencePanel selection={evidenceSelection} />
                    )}
                  </div>
                  <span
                    className={`mt-0.5 grid h-5 w-5 flex-none place-items-center rounded-full border-2 transition-colors ${
                      selected
                        ? 'border-brand-teal bg-brand-teal text-white'
                        : 'border-brand-ink/15 text-transparent'
                    }`}
                  >
                    <Check size={12} strokeWidth={3} />
                  </span>
                </article>
              );
            })}
          </div>

          {requiredGroupKeys.length === 2 && (
            <p className="mt-3 text-center text-[11px] text-brand-tertiary">
              {activeGroup.key === 'long_form_candidates'
                ? '选完长文后，点上方「微头条选题」再选 1 条'
                : '选完微头条后，就可以启动完整流程'}
            </p>
          )}
        </section>
      )}
    </Card>
  );
}
