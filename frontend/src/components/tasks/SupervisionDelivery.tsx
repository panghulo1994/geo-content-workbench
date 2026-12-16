import { useState } from 'react';
import { toast } from 'sonner';
import {
  AlertTriangle,
  ClipboardCheck,
  FileSearch,
  MonitorSmartphone,
  RefreshCw,
} from 'lucide-react';
import { platformLabels } from '../../utils/formatters';
import { labelStage } from '../../utils/labels';
import { fetcher, useTasks } from '../../api/fetcher';
import { autoAdvanceTask } from '../../utils/advance';
import type { Artifact, TaskView } from '../../api/types';
import Badge from '../ui/Badge';
import Button from '../ui/Button';
import { Card, CardBody, CardHeader } from '../ui/Card';

type ContentRecord = Record<string, unknown>;

function asRecord(value: unknown): ContentRecord | null {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as ContentRecord)
    : null;
}

function asText(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value.trim() : null;
}

function stringList(value: unknown): string[] {
  return Array.isArray(value)
    ? value.filter((item): item is string => typeof item === 'string' && item.trim().length > 0)
    : [];
}

function interventionArtifact(taskView: TaskView, artifacts: Artifact[]): Artifact | undefined {
  const reportContent = asRecord(taskView.supervision?.current?.content);
  const checks = Array.isArray(reportContent?.checks) ? reportContent.checks : [];
  const checkedArtifactType = checks
    .map(asRecord)
    .map((check) => asText(check?.artifact_type))
    .find(Boolean);
  if (checkedArtifactType) {
    return artifacts.find((artifact) => artifact.artifact_type === checkedArtifactType);
  }

  const stageId = taskView.supervision?.report?.stage_id;
  return artifacts.find((artifact) => artifact.producer_agent && stageId && artifact.artifact_type === stageId);
}

function interventionTitle(artifact: Artifact | undefined, stageId: string | undefined): string {
  if (artifact?.artifact_type === 'outline') return '大纲初稿';
  if (artifact?.artifact_type === 'draft_copy') return '内容初稿';
  if (artifact?.artifact_type === 'platform_copy') return '多平台文案';
  if (artifact?.artifact_type === 'media_package') return '封面与媒体素材';
  return labelStage(stageId);
}

/** Errors are returned oldest first. Older projections may omit category. */
export function latestStageExecutionError(errors: TaskView['errors']) {
  const latest = [...(errors || [])].reverse().find((error) =>
    !('category' in error) || error.category === 'stage_execution' || error.category === 'stage_supervision',
  );
  return latest && 'category' in latest && latest.category === 'stage_supervision' ? undefined : latest;
}
export function SupervisionDiagnostics({ supervision }: { supervision?: TaskView['supervision'] }) {
  const content = asRecord(supervision?.current?.content);
  const violations = Array.isArray(content?.violations) ? content.violations.map(asRecord).filter((item): item is ContentRecord => item !== null) : [];
  const checks = Array.isArray(content?.checks) ? content.checks.map(asRecord).filter((item): item is ContentRecord =>
    item !== null && (asText(item.surface) !== null || asText(item.topic_slot) !== null || asText(item.evidence_reason) !== null),
  ) : [];
  if (!violations.length && !checks.length) return null;
  return (
    <ul className="mt-3 space-y-1 text-[12px] leading-relaxed">
      {violations.map((violation, index) => {
        const platform = asText(violation.platform);
        const message = asText(violation.message);
        const field = asText(violation.field);
        const actual = violation.actual;
        const limit = violation.limit;
        const details = [
          field ? `字段 ${field}` : null,
          actual !== undefined && actual !== null ? `实际 ${String(actual)}` : null,
          limit !== undefined && limit !== null ? `限制 ${String(limit)}` : null,
        ].filter(Boolean).join('；');
        return (
          <li key={index}>
            {platform ? `${platformLabels[platform] || platform}：` : ''}
            {message || asText(violation.code) || '内容不符合要求'}
            {details && `（${details}）`}
          </li>
        );
      })}
      {checks.map((check, index) => {
        const details = [
          asText(check.surface) ? `内容面 ${asText(check.surface)}` : null,
          asText(check.topic_slot) ? `选题槽 ${asText(check.topic_slot)}` : null,
          asText(check.evidence_reason) ? `依据原因 ${asText(check.evidence_reason)}` : null,
        ].filter(Boolean).join('；');
        return (
          <li key={`check-${index}`}>
            {asText(check.message) || asText(check.issue) || asText(check.code) || '核查详情'}
            {details && `（${details}）`}
          </li>
        );
      })}
    </ul>
  );
}

export function failureCountLabel(retryCount: number, maxRetries: number): string {
  return `监督失败 ${retryCount} 次（含首次失败${maxRetries > 0 ? `；同错最多自动返工 ${maxRetries} 次` : ''}）`;
}


export function SupervisionPanel({
  taskView,
  onOpenReview,
}: {
  taskView: TaskView;
  onOpenReview?: () => void;
}) {
  const supervision = taskView.supervision;
  if (!supervision || supervision.status === 'not_started') return null;

  const { status } = supervision;
  const report = supervision.report;
  const retryCount = report?.retry_count ?? supervision.retry_count ?? 0;
  const maxRetries = report?.max_retries ?? supervision.max_retries ?? 0;
  const needsHuman = status === 'needs_human';
  const statusMeta: Record<string, { label: string; tone: 'success' | 'warning' | 'neutral' }> = {
    pass: { label: '已通过', tone: 'success' },
    auto_rework: { label: '系统要求重试', tone: 'warning' },
    needs_human: { label: '需要你处理', tone: 'warning' },
  };
  const meta = statusMeta[status] || { label: status, tone: 'neutral' as const };
  const taskFailed = taskView.task?.status === 'blocked' || taskView.task?.status === 'needs_revision';
  const currentError = taskFailed ? latestStageExecutionError(taskView.errors) : undefined;
  const previousPass = taskFailed && status === 'pass';

  return (
    <Card className={needsHuman ? 'border-brand-amber/30' : undefined}>
      <CardHeader
        icon={needsHuman ? <AlertTriangle size={16} /> : <ClipboardCheck size={16} />}
        title={needsHuman ? '需要你处理当前产物' : '系统验收'}
        subtitle={report?.stage_id ? `${previousPass ? '上一条验收记录' : '阶段'}：${labelStage(report.stage_id)}` : '等待阶段产物'}
        action={
          needsHuman ? (
            <Button size="sm" onClick={onOpenReview}>
              <FileSearch size={14} />
              查看并处理
            </Button>
          ) : (
            <Badge tone={meta.tone}>{meta.label}</Badge>
          )
        }
      />
      <CardBody>
        {previousPass && (
          <p className="mb-2 text-[13px] leading-relaxed text-brand-red">
            当前任务未通过执行{currentError?.stage_id ? `（${labelStage(currentError.stage_id)}）` : ''}
            {currentError?.code ? `：${currentError.code}` : ''}
            {currentError?.message ? `：${currentError.message}` : ''}。
            下方是此前阶段的验收记录。
          </p>
        )}
        <p className="text-[13px] leading-relaxed text-brand-secondary">
          {report?.summary || '系统已生成审阅结果，请查看当前产物。'}
        </p>
        <SupervisionDiagnostics supervision={supervision} />
        {needsHuman && (
          <p className="mt-3 text-[12px] leading-relaxed text-brand-amber">
            已自动打开审阅预览。请查看缺失信息和当前产物，补充要求后点击“重新生成”。
          </p>
        )}
        {retryCount > 0 && status !== 'pass' && (
          <div className="mt-4 flex flex-wrap items-center gap-2 text-[12px] font-medium">
            <Badge tone="warning">{failureCountLabel(retryCount, maxRetries)}</Badge>
          </div>
        )}
      </CardBody>
    </Card>
  );
}

/** 人工介入时打开的审阅工作区，避免用户在原始 JSON 中寻找需要处理的内容。 */
export function HumanInterventionReview({
  taskView,
  artifacts,
  onClose,
}: {
  taskView: TaskView;
  artifacts: Artifact[];
  onClose: () => void;
}) {
  const [feedback, setFeedback] = useState('');
  const [isSubmitting, setIsSubmitting] = useState(false);
  const { mutate } = useTasks();
  const task = taskView.task;
  const stageId = taskView.supervision?.report?.stage_id;
  const artifact = interventionArtifact(taskView, artifacts);
  const content = asRecord(artifact?.content);
  const missingInformation = stringList(content?.missing_information);
  const titleOptions = Array.isArray(content?.title_options)
    ? content.title_options.map(asRecord).filter((item): item is ContentRecord => item !== null)
    : [];
  const structure = Array.isArray(content?.structure)
    ? content.structure.map(asRecord).filter((item): item is ContentRecord => item !== null)
    : [];
  const workingTitle = asText(content?.working_title);
  const approvalLabel = stageId === 'outline'
    ? '确认当前大纲，进入初稿写作'
    : stageId === 'draft'
      ? '确认当前初稿，进入平台改写'
      : null;

  const submitRework = async () => {
    if (!task || isSubmitting) return;
    setIsSubmitting(true);
    try {
      const reason = feedback.trim() || '已查看当前产物，请按现有事实依据重新生成，并严格保留风险边界。';
      await fetcher(`/api/tasks/${encodeURIComponent(task.task_id)}/rework`, {
        method: 'POST',
        body: JSON.stringify({ reason }),
      });
      toast.success(`已按你的要求重新生成${interventionTitle(artifact, stageId)}`);
      onClose();
      const result = await autoAdvanceTask(task.task_id, { mutate });
      if (result.outcome === 'needs_operator') {
        toast.warning(result.reason || '流程已暂停，请人工核对后再继续');
      }
    } catch (error: unknown) {
      toast.error(`重新生成失败：${error instanceof Error ? error.message : '未知错误'}`);
    } finally {
      setIsSubmitting(false);
    }
  };

  const approveCurrent = async () => {
    if (!task || isSubmitting || !approvalLabel) return;
    setIsSubmitting(true);
    try {
      await fetcher(`/api/tasks/${encodeURIComponent(task.task_id)}/human-intervention/approve`, {
        method: 'POST',
        body: JSON.stringify({ evidence: feedback.trim() }),
      });
      toast.success(`${approvalLabel}，正在自动推进`);
      onClose();
      // 确认之后直接跑到底，直到下一个必须人工的节点
      const result = await autoAdvanceTask(task.task_id, { mutate });
      if (result.outcome === 'needs_operator') {
        toast.warning(result.reason || '流程已暂停，请人工核对后再继续');
      }
    } catch (error: unknown) {
      toast.error(`确认失败：${error instanceof Error ? error.message : '未知错误'}`);
    } finally {
      setIsSubmitting(false);
    }
  };

  return (
    <div className="flex flex-col gap-5 p-5 sm:p-6">
      <div className="rounded-2xl border border-brand-amber/25 bg-brand-amberSubtle px-4 py-3">
        <p className="text-[11px] font-semibold uppercase tracking-wider text-brand-amber">人工介入</p>
        <h2 className="mt-1 text-[17px] font-bold text-brand-primary">请审阅：{interventionTitle(artifact, stageId)}</h2>
        <p className="mt-1 text-[13px] leading-relaxed text-brand-secondary">
          你可以确认当前产物并进入下一创作阶段，也可以补充要求后重新生成；两种操作都不会发布或填充平台。
        </p>
      </div>

      {missingInformation.length > 0 && (
        <section>
          <h3 className="mb-2 text-[13px] font-semibold text-brand-primary">需要你确认或补充的信息</h3>
          <ul className="grid gap-2">
            {missingInformation.map((item, index) => (
              <li key={`${item}-${index}`} className="rounded-xl border border-brand-amber/20 bg-brand-amberSubtle/50 px-3.5 py-3 text-[12px] leading-relaxed text-brand-secondary">
                {item}
              </li>
            ))}
          </ul>
        </section>
      )}

      <section>
        <h3 className="mb-2 text-[13px] font-semibold text-brand-primary">当前产物预览</h3>
        <div className="rounded-2xl border border-brand-ink/8 bg-brand-surface p-4">
          {workingTitle && (
            <div className="mb-4 border-b border-brand-ink/6 pb-3">
              <p className="text-[11px] font-semibold text-brand-tertiary">建议工作标题</p>
              <p className="mt-1 text-[15px] font-semibold leading-relaxed text-brand-primary">{workingTitle}</p>
            </div>
          )}

          {titleOptions.length > 0 && (
            <div className="mb-4">
              <p className="mb-2 text-[11px] font-semibold text-brand-tertiary">标题备选</p>
              <div className="grid gap-2">
                {titleOptions.map((option, index) => (
                  <div key={index} className="rounded-xl bg-brand-canvas px-3 py-2.5">
                    <p className="text-[13px] font-medium leading-relaxed text-brand-primary">{asText(option.title) || `标题方案 ${index + 1}`}</p>
                    {asText(option.risk_note) && <p className="mt-1 text-[11px] leading-relaxed text-brand-amber">边界：{asText(option.risk_note)}</p>}
                  </div>
                ))}
              </div>
            </div>
          )}

          {structure.length > 0 ? (
            <div className="grid gap-3">
              <p className="text-[11px] font-semibold text-brand-tertiary">文章结构</p>
              {structure.map((section, index) => (
                <article key={index} className="rounded-xl border border-brand-ink/6 px-3.5 py-3">
                  <h4 className="text-[13px] font-semibold text-brand-primary">{asText(section.section) || `第 ${index + 1} 节`}</h4>
                  {asText(section.purpose) && <p className="mt-1.5 text-[12px] leading-relaxed text-brand-secondary">{asText(section.purpose)}</p>}
                  {stringList(section.core_points).length > 0 && (
                    <ul className="mt-2 grid gap-1 text-[12px] leading-relaxed text-brand-secondary">
                      {stringList(section.core_points).map((point, pointIndex) => <li key={pointIndex}>• {point}</li>)}
                    </ul>
                  )}
                </article>
              ))}
            </div>
          ) : !content ? (
            <p className="text-[13px] text-brand-tertiary">暂未找到可审阅的产物内容。</p>
          ) : (
            <p className="text-[13px] text-brand-tertiary">当前产物没有可直接展示的结构化字段，请补充说明后重新生成。</p>
          )}
        </div>
      </section>

      <label className="grid gap-2">
        <span className="text-[13px] font-semibold text-brand-primary">你的补充说明或修改要求（可选）</span>
        <textarea
          value={feedback}
          onChange={(event) => setFeedback(event.target.value)}
          className="min-h-[112px] w-full resize-y rounded-xl border border-brand-ink/10 bg-brand-surface p-3 text-[13px] leading-relaxed text-brand-primary placeholder:text-brand-faint focus:border-brand-teal focus:outline-none focus:ring-2 focus:ring-brand-teal/15"
          placeholder="例如：仅围绕官方公告的明确内容写；不要把 8 月 17 日写成所有企业的法定申报期限；标题使用第 1 条。"
        />
      </label>

      <div className="sticky bottom-0 flex flex-col gap-2 border-t border-brand-ink/6 bg-brand-surface pt-4 sm:flex-row sm:justify-end">
        <Button variant="secondary" onClick={onClose}>稍后处理</Button>
        <Button variant="secondary" loading={isSubmitting} onClick={() => void submitRework()}>
          {!isSubmitting && <RefreshCw size={15} />}
          {feedback.trim() ? '按我的说明重新生成' : '按现有资料重新生成'}
        </Button>
        {approvalLabel && (
          <Button loading={isSubmitting} onClick={() => void approveCurrent()}>
            <ClipboardCheck size={15} />
            {approvalLabel}
          </Button>
        )}
      </div>
    </div>
  );
}

export function FillStatusPanel({ taskView, artifacts }: { taskView: TaskView; artifacts: Artifact[] }) {
  const isEnabled = artifacts.some((a) => a.artifact_type === 'fill_verification');
  if (!isEnabled) return null;

  const targetPlatforms = taskView.task?.target_platforms || [];

  return (
    <Card>
      <CardHeader
        icon={<MonitorSmartphone size={16} />}
        title="逐平台填充状态"
        subtitle="专用浏览器安全填充"
      />
      <CardBody className="py-4">
        <ul className="grid gap-2">
          {targetPlatforms.map((platform) => (
            <li
              key={platform}
              className="flex items-center justify-between rounded-xl border border-brand-ink/6 bg-brand-canvas px-3.5 py-2.5"
            >
              <strong className="text-[13px] font-medium text-brand-primary">
                {platformLabels[platform] || platform}
              </strong>
              <span className="inline-flex items-center gap-1.5 text-[12px] font-medium text-brand-teal">
                <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-brand-tealLight" />
                监控中
              </span>
            </li>
          ))}
        </ul>
      </CardBody>
    </Card>
  );
}
