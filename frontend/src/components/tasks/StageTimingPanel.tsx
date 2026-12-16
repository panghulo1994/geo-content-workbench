import { useEffect, useRef, useState } from 'react';
import useSWR from 'swr';
import { fetcher } from '../../api/fetcher';
import { appUrl } from '../../api/appUrl';
import { fetchTimingCsv, matchingTiming, timingDuration, timingPath, timingRecordKey, type TaskTiming, type TimingTotals } from '../../api/taskTiming';
import type { TaskView } from '../../api/types';
import { labelStage } from '../../utils/labels';
import { formatElapsed } from '../../utils/runState';
import { buildStageTimings, formatStageMoment } from '../../utils/stageTiming';

const statuses: Record<string, string> = { running: '执行中（以当前状态为准）', succeeded: '已完成', failed: '失败', blocked: '已阻断', expired: '已过期', in_doubt: '结果待核验' };

function LegacyStageTimingPanel({ taskView }: { taskView: TaskView }) {
  const rows = buildStageTimings(taskView);
  return <details className="border-t border-brand-ink/8 px-4 py-3 sm:px-5">
    <summary className="cursor-pointer text-[12px] font-semibold text-brand-primary">各环节时间记录（{rows.length} 次执行）</summary>
    <p className="my-3 text-[11px] text-brand-secondary">北京时间 · 按后台保存的时间显示，刷新或切换任务不会重新计时。保留返修与失败尝试；单次耗时不含两次执行之间的人工等待，不能相加当作全流程用时。</p>
    {rows.length === 0 ? <p className="text-[12px] text-brand-secondary">暂无阶段执行时间记录。</p> :
      <div className="overflow-x-auto">
        <table className="w-full min-w-[760px] text-left text-[12px] tabular-nums">
          <caption className="sr-only">各环节开始、完成或结束时间及单次耗时</caption>
          <thead className="text-brand-secondary"><tr>{['环节 / 轮次', '结果', '开始时间', '完成 / 结束时间', '单次耗时'].map(label => <th key={label} className="px-2 py-2 font-medium">{label}</th>)}</tr></thead>
          <tbody>{rows.map(row => <tr key={row.id} className="border-t border-brand-ink/6 text-brand-primary">
            <td className="px-2 py-2">{labelStage(row.stageId)}<div className="text-[11px] text-brand-tertiary">第 {row.epoch ?? '未知'} 轮 · 第 {row.attempt ?? '未知'} 次</div></td>
            <td className="px-2 py-2">{statuses[row.status] || '未知'}</td>
            <td className="whitespace-nowrap px-2 py-2">{formatStageMoment(row.startedAt)}</td>
            <td className="whitespace-nowrap px-2 py-2">{row.finishedAt ? `${row.status === 'succeeded' ? '完成' : '结束'} ${formatStageMoment(row.finishedAt)}` : '未记录结束'}</td>
            <td className="whitespace-nowrap px-2 py-2">{row.seconds === null ? '—' : formatElapsed(row.seconds)}</td>
          </tr>)}</tbody>
        </table>
      </div>}
    <p className="mt-2 text-[11px] text-brand-tertiary">当前人工等待起点见上方状态条；历史人工门禁等待未包含在此执行表中。</p>
  </details>;
}


function Totals({ value, round = false }: {value: TimingTotals; round?: boolean}) {
  return <dl className="grid grid-cols-2 gap-3 py-3 sm:grid-cols-3">
    {([['系统阶段历时', value.system_seconds], ['人工门禁等待', value.human_wait_seconds], [round ? '记录跨度' : '总历时', value.total_seconds], ['未分类间隔', value.uncategorized_seconds], ['交叠时间', value.overlap_seconds], ['执行片段累计', value.recorded_execution_seconds]] as const).map(([label, seconds]) =>
      <div key={label}><dt className="text-[11px] text-brand-secondary">{label}</dt><dd className="mt-1 text-[13px] font-semibold text-brand-primary">{timingDuration(seconds)}</dd></div>)}
  </dl>;
}

export default function StageTimingPanel({taskView}: {taskView: TaskView}) {
  // Remount the stateful request/download surface when a different task is selected.
  if (!taskView.task) return null;
  return <TimingLedger key={taskView.task.task_id} taskView={taskView} taskId={taskView.task.task_id} />;
}

function TimingLedger({taskView, taskId}: {taskView: TaskView; taskId: string}) {
  const [opened, setOpened] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [exportError, setExportError] = useState('');
  const downloadController = useRef<AbortController | null>(null);
  const {data, error, isLoading, mutate} = useSWR<TaskTiming>(opened ? timingPath(taskId) : null, fetcher, {refreshInterval: 30000, shouldRetryOnError:false, keepPreviousData:false});
  const timing = matchingTiming(data, taskId);
  useEffect(() => () => { downloadController.current?.abort(); downloadController.current = null; }, []);
  async function download() {
    const controller = new AbortController();
    downloadController.current = controller;
    setExporting(true); setExportError('');
    const timeout = setTimeout(() => controller.abort(), 60000);
    try {
      const blob = await fetchTimingCsv(appUrl(timingPath(taskId, true)), controller.signal);
      if (controller.signal.aborted) return;
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement('a');
      try {
        anchor.href = url; anchor.download = `task-timing-${taskId}.csv`;
        document.body.appendChild(anchor); anchor.click();
      } finally { anchor.remove(); setTimeout(() => URL.revokeObjectURL(url), 1000); }
    } catch (e) {
      if (downloadController.current === controller) setExportError(e instanceof Error ? e.message : 'CSV 导出失败，请重试。');
    } finally {
      clearTimeout(timeout);
      if (downloadController.current === controller) { downloadController.current = null; setExporting(false); }
    }
  }
  return <details className="border-t border-brand-ink/8 px-4 py-3 sm:px-5" onToggle={event => setOpened(event.currentTarget.open)}>
    <summary className="cursor-pointer text-[12px] font-semibold text-brand-primary">各环节时间记录{timing ? `（${timing.records.length} 条）` : ''}</summary>
    {opened && <>
      <div className="mt-3 flex flex-wrap items-center gap-3">
        <button type="button" className="rounded border border-brand-ink/15 px-3 py-1 text-[12px] disabled:opacity-50" disabled={exporting || !timing || !!error} onClick={download}>{exporting ? '正在导出…' : '导出时间 CSV'}</button>
        <button type="button" className="text-[12px] text-brand-teal" onClick={() => void mutate()}>刷新记录</button>
        {timing && <span className="text-[11px] text-brand-secondary">统计截至 {formatStageMoment(timing.as_of)}（北京时间）</span>}
      </div>
      {exportError && <p role="alert" className="mt-2 text-[12px] text-brand-red">{exportError}</p>}
      {isLoading && !timing && <p className="my-3 text-[12px]">正在读取完整时间台账…</p>}
      {error && <p role="alert" className="my-3 text-[12px] text-brand-red">完整时间台账暂不可用，请刷新记录重试。{timing ? '下方为上次读取的快照，可能已过时。' : '下方仅显示已有阶段记录，无法据此统计完整人工等待与总历时。'}</p>}
      {timing && <>
        <Totals value={timing.totals} />
        <p className="text-[11px] text-brand-secondary">系统阶段历时包含模型与工具等待；系统与人工等待各自去重，交叠单列。总历时还包含未分类间隔，不等于两项直接相加。执行片段累计保留并行与重试的用时。</p>
        {timing.historical_incomplete && <p className="mt-2 text-[12px] text-brand-amber">历史记录不完整：只能统计仍有时间证据的片段，缺失或曾被覆盖的执行与等待不能还原，未知不按零计算。</p>}
        <h3 className="mt-4 text-[12px] font-semibold">每轮汇总</h3>
        <p className="mt-1 text-[11px] text-brand-secondary">每轮跨度按现存时间证据计算；历史缺失时不代表完整一轮耗时。</p>
        {timing.epochs.map(epoch => <details key={epoch.execution_epoch} className="mt-2 rounded border border-brand-ink/10 p-3">
          <summary className="cursor-pointer text-[12px]">第 {epoch.execution_epoch} 轮 · 记录跨度 {timingDuration(epoch.total_seconds)}{epoch.historical_incomplete ? ' · 历史不完整' : ''}</summary>
          <p className="mt-2 text-[11px] text-brand-secondary">{formatStageMoment(epoch.started_at)} → {epoch.ended_at ? formatStageMoment(epoch.ended_at) : '未记录结束'}</p><Totals value={epoch} round />
        </details>)}
        <div className="mt-4 overflow-x-auto"><table className="w-full min-w-[900px] text-left text-[12px] tabular-nums">
          <caption className="sr-only">每次执行、重试及人工等待时间台账</caption>
          <thead className="text-brand-secondary"><tr>{['类型 / 环节', '轮次 / 尝试 / 片段', '结果', '开始时间', '完成 / 结束时间', '耗时 / 证据'].map(label => <th key={label} className="px-2 py-2 font-medium">{label}</th>)}</tr></thead>
          <tbody>{timing.records.map(row => <tr key={timingRecordKey(row)} className="border-t border-brand-ink/6">
            <td className="px-2 py-2">{({system:'系统执行',human_wait:'人工门禁等待',automated_gate:'自动门禁',unclassified_gate:'未分类门禁'})[row.kind]}<div className="text-brand-secondary">{labelStage(row.stage_id)}</div></td>
            <td className="px-2 py-2">第 {row.execution_epoch ?? '未知'} 轮<div className="text-brand-secondary">{row.kind === 'system' ? `第 ${row.attempt_number ?? '未知'} 次 · 片段 ${row.segment_number ?? '未知'}` : '人工门禁'}</div></td>
            <td className="px-2 py-2">{statuses[row.status] || ({open:'等待中', resolved:'已处理', closed:'已结束', cancelled:'已取消', interrupted:'已中断', abandoned:'已终止'} as Record<string,string>)[row.status] || row.status}</td>
            <td className="whitespace-nowrap px-2 py-2">{formatStageMoment(row.started_at)}</td>
            <td className="whitespace-nowrap px-2 py-2">{row.ended_at ? formatStageMoment(row.ended_at) : row.ongoing ? '进行中（截至统计时点）' : '未记录结束'}</td>
            <td className="px-2 py-2">{timingDuration(row.duration_seconds)}{row.evidence_gap && <div className="text-brand-amber">证据不完整</div>}</td>
          </tr>)}</tbody>
        </table>{!timing.records.length && <p className="py-3 text-[12px]">暂无执行或等待片段。</p>}</div>
      </>}
      {!timing && (error || (data && !isLoading)) && <><p className="text-[12px] text-brand-secondary">无法取得与当前任务对应的完整台账。</p><LegacyStageTimingPanel taskView={taskView} /></>}
    </>}
  </details>;
}
