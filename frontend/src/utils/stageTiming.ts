import type { TaskView } from '../api/types';

export function buildStageTimings(view: TaskView) {
  return [...(view.stage_runs || [])]
    .sort((a, b) => (Date.parse(a.started_at || '') || Infinity) - (Date.parse(b.started_at || '') || Infinity) || a.stage_run_id.localeCompare(b.stage_run_id))
    .map(run => {
      const start = Date.parse(run.started_at || '');
      const end = Date.parse(run.finished_at || '');
      return { id: run.stage_run_id, stageId: run.stage_id, epoch: run.execution_epoch,
        attempt: run.attempt_number, status: run.status, startedAt: run.started_at,
        finishedAt: run.finished_at,
        seconds: Number.isFinite(start) && Number.isFinite(end) && end >= start ? Math.floor((end - start) / 1000) : null };
    });
}

export function formatStageMoment(value?: string | null): string {
  const ms = Date.parse(value || '');
  if (!Number.isFinite(ms)) return '未记录';
  const parts = new Intl.DateTimeFormat('en-GB', { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23' }).formatToParts(ms);
  const part = (name: string) => parts.find(p => p.type === name)?.value;
  return `${part('year')}-${part('month')}-${part('day')} ${part('hour')}:${part('minute')}:${part('second')}`;
}
