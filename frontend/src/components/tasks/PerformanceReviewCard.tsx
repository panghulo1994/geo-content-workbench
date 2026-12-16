import { useEffect, useRef, useState } from 'react';
import { toast } from 'sonner';
import {
  BarChart3,
  RefreshCw,
  FileCheck2,
  Sparkles,
} from 'lucide-react';
import { Card, CardBody, CardHeader } from '../ui/Card';
import Button from '../ui/Button';
import Badge from '../ui/Badge';
import { fetcher, useTasks } from '../../api/fetcher';
import type { Artifact, TaskView } from '../../api/types';
import {
  asReviewRecord, displayCount, displayHours, displayMetric, displayReviewDate,
  displayReviewPlatform, getReviewDisplay, reviewMetricLabels, reviewText,
} from './performanceReviewDisplay';

export default function PerformanceReviewCard({
  taskView,
  artifacts,
}: {
  taskView: TaskView;
  artifacts: Artifact[];
}) {
  const { mutate } = useTasks();
  const [isRefreshing, setIsRefreshing] = useState(false);
  const task = taskView.task;
  const refreshGeneration = useRef(0);
  const refreshTimer = useRef<number | undefined>(undefined);
  useEffect(() => {
    refreshGeneration.current += 1;
    setIsRefreshing(false);
    return () => {
      refreshGeneration.current += 1;
      window.clearTimeout(refreshTimer.current);
    };
  }, [task?.task_id]);

  if (!task) return null;

  const reviewArtifact = artifacts.find((a) => a.artifact_type === 'performance_review');

  if (!reviewArtifact && task.current_stage !== 'data_review' && task.status !== 'completed') {
    return null;
  }

  const content = asReviewRecord(reviewArtifact?.content) || {};
  const display = getReviewDisplay(content);

  const handleRefreshMetrics = async () => {
    if (isRefreshing) return;
    const generation = ++refreshGeneration.current;
    setIsRefreshing(true);
    try {
      // 调用专用的刷新复盘接口，后端秒返回后异步跑 LLM 复盘
      await fetcher(`/api/tasks/${task.task_id}/refresh-review`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({}),
      });
      if (refreshGeneration.current !== generation) return;
      toast.success('已启动数据同步与智能复盘，正在后台拉取最新指标并分析...');
      
      let pollCount = 0;
      const poll = async () => {
        if (refreshGeneration.current !== generation) return;
        pollCount += 1;
        try {
          await mutate();
        } catch (error) {
          if (refreshGeneration.current === generation && pollCount >= 6) {
            toast.error(error instanceof Error ? error.message : '复盘状态读取失败，请稍后刷新核对');
          }
        } finally {
          if (refreshGeneration.current === generation) {
            if (pollCount >= 6) setIsRefreshing(false);
            else refreshTimer.current = window.setTimeout(() => void poll(), 2000);
          }
        }
      };
      refreshTimer.current = window.setTimeout(() => void poll(), 2000);
    } catch (err: unknown) {
      if (refreshGeneration.current !== generation) return;
      toast.error('启动失败: ' + (err instanceof Error ? err.message : String(err)));
      setIsRefreshing(false);
    }
  };

  return (
    <Card className="border-brand-teal/30 bg-brand-surface">
      <CardHeader
        icon={<BarChart3 size={16} className="text-brand-teal" />}
        title="数据复盘与观测报告"
        subtitle={
          content.review_time
            ? `复盘时间：${String(content.review_time)} · 阶段：数据复盘`
            : '阶段：数据复盘验收'
        }
        action={
          <div className="flex items-center gap-2">
            <Badge tone={display.works.some((work) => work.observed) ? 'info' : 'neutral'}>
              <FileCheck2 size={12} className="mr-1 inline" />
              {display.manual ? '人工提供指标' : display.works.some((work) => work.observed && !work.manual) ? '已有真实指标观测' : '观测证据待补充'}
            </Badge>
            <Button
              size="sm"
              variant="secondary"
              onClick={handleRefreshMetrics}
              disabled={isRefreshing}
            >
              <RefreshCw size={13} className={isRefreshing ? 'animate-spin' : ''} />
              {isRefreshing ? '同步并复盘中...' : '同步最新数据并复盘'}
            </Button>
          </div>
        }
      />
      <CardBody className="space-y-4">
        <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
          {[
            ['已确认作品', display.confirmedCount], ['已有观测作品', display.observedCount],
            [display.manual ? '提供的观测点' : '真实观测点', display.observationCount], ['未观测已确认作品', display.unobservedCount],
          ].map(([label, value]) => (
            <div key={String(label)} className="rounded-xl border border-brand-border-light bg-brand-surface-card p-3">
              <p className="text-[11px] text-brand-secondary">{label}</p>
              <p className="mt-1 text-lg font-bold text-brand-primary">{displayCount(value)}</p>
            </div>
          ))}
        </div>

        <div className="rounded-xl border border-brand-border-light bg-brand-surface-card p-3.5 text-[12px] text-brand-secondary">
          <p className="font-semibold text-brand-primary">全局采集包络</p>
          <p className="mt-1 break-words">
            {displayReviewDate(display.globalWindow?.start)} → {displayReviewDate(display.globalWindow?.end)}
          </p>
          <p className="mt-1">采集跨度 {displayHours(display.globalWindow?.elapsed_hours)}；各作品窗口与发布龄见下方。</p>
          {display.unconfirmed.length > 0 && (
            <p className="mt-2 text-brand-amber">未确认发布：{display.unconfirmed.map(displayReviewPlatform).join('、')}</p>
          )}
        </div>

        {display.works.length ? (
          <div className="space-y-3">
            {display.works.map((work, idx) => (
              <article key={`${work.platform}:${work.workId}:${idx}`} className="rounded-xl border border-brand-border-light bg-brand-surface-card p-3.5">
                <div className="flex flex-wrap items-center gap-2">
                  <h3 className="text-[12px] font-semibold text-brand-primary">{work.platform} {work.contentType}</h3>
                  <Badge tone={work.confirmed ? 'info' : 'warning'}>
                    {work.confirmed ? '发布已确认' : work.explicitlyUnconfirmed ? '发布未确认' : '发布确认未知'}
                  </Badge>
                  {work.manual && <Badge tone="neutral">人工提供指标</Badge>}
                </div>
                <p className="mt-1 break-all text-[11px] text-brand-tertiary">作品：{work.workId}</p>
                <dl className="mt-3 grid grid-cols-2 gap-2 text-[12px] sm:grid-cols-5">
                  {reviewMetricLabels.map(([field, label]) => (
                    <div key={field}>
                      <dt className="text-brand-secondary">{label}</dt>
                      <dd className="mt-0.5 font-semibold text-brand-primary">{displayMetric(field, work.metrics[field])}</dd>
                    </div>
                  ))}
                </dl>
                <dl className="mt-3 grid grid-cols-1 gap-2 border-t border-brand-border-light pt-3 text-[12px] sm:grid-cols-3">
                  <div><dt className="text-brand-secondary">采集跨度</dt><dd className="mt-0.5 text-brand-primary">{displayHours(work.captureHours)}</dd></div>
                  <div><dt className="text-brand-secondary">采集时发布龄</dt><dd className="mt-0.5 text-brand-primary">{displayHours(work.ageHours)}</dd></div>
                  <div><dt className="text-brand-secondary">观测点</dt><dd className="mt-0.5 text-brand-primary">{displayCount(work.observationCount)}</dd></div>
                </dl>
                {work.capture && <p className="mt-2 break-words text-[11px] text-brand-tertiary">采集：{displayReviewDate(work.capture.start)} → {displayReviewDate(work.capture.end)}</p>}
                {work.adjacentHours !== undefined && <p className="mt-1 text-[11px] text-brand-tertiary">最近相邻采集间隔：{displayHours(work.adjacentHours)}</p>}
                {work.note && <p className="mt-2 text-[11px] text-brand-secondary">{work.note}</p>}
              </article>
            ))}
          </div>
        ) : <p className="text-[12px] text-brand-secondary">暂无真实观测事实；未知指标不计为零。</p>}

        {typeof content.summary === 'string' && <p className="text-[12px] leading-relaxed text-brand-secondary">{content.summary}</p>}
        {(display.inferences.length > 0 || display.insights.length > 0) && (
          <div className="rounded-xl border border-brand-border-light bg-brand-surface-card p-3.5">
            <p className="flex items-center gap-1.5 text-[12px] font-semibold text-brand-primary"><Sparkles size={14} className="text-brand-amber" />分析与依据</p>
            <ul className="mt-2 space-y-2 text-[12px] leading-relaxed text-brand-secondary">
              {display.inferences.map((inference, idx) => (
                <li key={`inference:${idx}`}>
                  <p>{reviewText(inference, ['statement', 'caveat'])}</p>
                  {typeof inference.basis === 'string' && <p className="mt-1 text-[11px] text-brand-tertiary">{display.hasTimeContract ? '程序生成依据：' : '历史模型原文，未做时间口径校验：'}{inference.basis}</p>}
                </li>
              ))}
              {display.insights.map((insight, idx) => <li key={`insight:${idx}`}>{insight}</li>)}
            </ul>
          </div>
        )}

        {display.recommendations.length > 0 && (
          <div className="rounded-xl bg-brand-tealSubtle p-3.5 border border-brand-teal/20">
            <p className="text-[12px] font-semibold text-brand-primary">智能体运营建议：</p>
            <ul className="mt-1.5 space-y-1 text-[12px] text-brand-secondary">
              {display.recommendations.map((rec, idx) => (
                <li key={idx} className="flex items-start gap-1.5">
                  <span className="mt-1 h-1.5 w-1.5 flex-none rounded-full bg-brand-teal" />
                  <span>{rec}</span>
                </li>
              ))}
            </ul>
          </div>
        )}
        {display.limitations.length > 0 && <p className="text-[11px] leading-relaxed text-brand-tertiary">观测限制：{display.limitations.join('；')}</p>}
      </CardBody>
    </Card>
  );
}
