import { useCallback, useEffect, useMemo, useState } from 'react';
import { toast } from 'sonner';
import { useSWRConfig } from 'swr';
import { Trash2 } from 'lucide-react';
import { fetcher, useHistory, useTasks } from '../../api/fetcher';
import { labelTaskStatus, formatTimestamp } from '../../utils/formatters';
import { labelStage } from '../../utils/labels';
import Button from '../ui/Button';
import { useConfirm } from '../ui/ConfirmProvider';
import type { MigrationIsolation, TaskView } from '../../api/types';
import { isMigrationReadOnly, MIGRATION_READ_ONLY_MESSAGE } from '../../utils/migrationIsolation';
import MigrationReadOnlyContent from '../tasks/MigrationReadOnlyContent';
import StageTimingPanel from '../tasks/StageTimingPanel';

type HistoryTask = {
  task_id: string;
  title?: string;
  status?: string;
  current_stage?: string;
  execution_epoch?: number;
  updated_at?: string;
  migration_isolation?: MigrationIsolation;
};

export default function HistoryView({ setView }: { setView: (v: string) => void }) {
  const { data: historyData, isLoading, mutate: mutateHistory } = useHistory();
  const historyTasks = useMemo(() => (historyData?.items || []) as HistoryTask[], [historyData]);
  const [selectedTask, setSelectedTask] = useState<TaskView | null>(null);
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set());
  const [isDeleting, setIsDeleting] = useState(false);
  const { mutate: mutateCurrent } = useTasks();
  const { mutate: globalMutate } = useSWRConfig();
  const confirm = useConfirm();

  const reload = useCallback(async () => {
    await mutateHistory();
  }, [mutateHistory]);

  useEffect(() => {
    void reload();
  }, [reload]);

  const isReadOnlyId = (taskId: string) => isMigrationReadOnly(historyTasks.find(task => task.task_id === taskId))
    || (selectedTask?.task?.task_id === taskId && isMigrationReadOnly(selectedTask.task));
  const writableTasks = historyTasks.filter(task => !isReadOnlyId(task.task_id));
  const allSelected = writableTasks.length > 0 && writableTasks.every(task => selectedIds.has(task.task_id));
  const selectedCount = selectedIds.size;

  const selectedTitleHint = useMemo(() => {
    if (selectedCount === 0) return '';
    if (selectedCount === 1) {
      const only = historyTasks.find((t) => selectedIds.has(t.task_id));
      return only?.title || '未命名任务';
    }
    return `${selectedCount} 个任务`;
  }, [historyTasks, selectedCount, selectedIds]);

  const toggleOne = (taskId: string) => {
    if (isReadOnlyId(taskId)) return;
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (next.has(taskId)) next.delete(taskId);
      else next.add(taskId);
      return next;
    });
  };

  const toggleAll = () => {
    if (allSelected) {
      setSelectedIds(new Set());
      return;
    }
    setSelectedIds(new Set(writableTasks.map((t) => t.task_id)));
  };

  const loadTaskDetail = async (taskId: string) => {
    try {
      const detail = await fetcher(`/api/tasks/${encodeURIComponent(taskId)}`);
      setSelectedTask(detail);
    } catch (e) {
      console.error(e);
      toast.error('加载详情失败');
    }
  };

  const makeCurrent = async (taskId: string) => {
    if (isReadOnlyId(taskId)) return;
    try {
      await fetcher(`/api/tasks/${encodeURIComponent(taskId)}/make-current`, { method: 'POST' });
      await mutateCurrent();
      await globalMutate('/api/tasks/history');
      toast.success('已恢复该任务，可继续处理');
      setView('tasks');
    } catch (e: any) {
      toast.error(`切换失败：${e.message}`);
    }
  };

  const deleteTasks = async (taskIds: string[]) => {
    if (taskIds.length === 0 || isDeleting) return;
    if (taskIds.some(isReadOnlyId)) return;
    const label =
      taskIds.length === 1
        ? historyTasks.find((t) => t.task_id === taskIds[0])?.title || '该任务'
        : `${taskIds.length} 个任务`;
    if (!await confirm({
      title: '确认删除任务',
      message: `确定删除「${label}」？\n删除后不会再出现在历史列表（不可恢复）。`,
      tone: 'danger',
    })) {
      return;
    }
    setIsDeleting(true);
    try {
      if (taskIds.length === 1) {
        await fetcher(`/api/tasks/${encodeURIComponent(taskIds[0])}`, { method: 'DELETE' });
      } else {
        await fetcher('/api/tasks/delete-batch', {
          method: 'POST',
          body: JSON.stringify({ task_ids: taskIds }),
        });
      }
      if (selectedTask?.task && taskIds.includes(selectedTask.task.task_id)) {
        setSelectedTask(null);
      }
      toast.success(taskIds.length === 1 ? '已删除任务' : `已删除 ${taskIds.length} 个任务`);
      await reload();
      await globalMutate('/api/tasks/history');
    } catch (e: any) {
      toast.error(`删除失败：${e.message}`);
    } finally {
      setIsDeleting(false);
    }
  };

  if (isLoading) return <div className="py-20 text-center text-brand-tertiary">加载历史记录中...</div>;

  return (
    <div className="relative flex gap-8">
      <div className="w-full min-w-0 flex-1">
        <div className="mb-6 mt-2 flex flex-wrap items-center justify-between gap-3 border-b border-brand-ink/5 pb-3">
          <div className="flex items-center gap-3">
            <strong className="text-[14px]">历史任务</strong>
            <span className="text-[12px] font-bold text-brand-tertiary">{historyTasks.length} 项</span>
          </div>
          {historyTasks.length > 0 && (
            <div className="flex flex-wrap items-center gap-2">
              <label className="inline-flex cursor-pointer items-center gap-2 text-[12px] font-semibold text-brand-secondary">
                <input
                  type="checkbox"
                  checked={allSelected}
                  disabled={writableTasks.length === 0}
                  onChange={toggleAll}
                  className="h-3.5 w-3.5 accent-[var(--brand-teal,#0f766e)]"
                />
                全选可删除任务
              </label>
              <Button
                variant="danger"
                size="sm"
                loading={isDeleting}
                disabled={selectedCount === 0}
                onClick={() => void deleteTasks([...selectedIds])}
              >
                {!isDeleting && <Trash2 size={14} />}
                批量删除{selectedCount > 0 ? `（${selectedCount}）` : ''}
              </Button>
            </div>
          )}
        </div>

        {historyTasks.some(isMigrationReadOnly) && (
          <p role="note" className="mb-4 rounded-xl bg-brand-amberSubtle px-4 py-3 text-[12px] text-brand-secondary">{MIGRATION_READ_ONLY_MESSAGE}</p>
        )}
        {historyTasks.length === 0 ? (
          <div className="rounded-2xl border border-brand-ink/5 bg-brand-surface/50 py-16 text-center text-brand-secondary">
            <strong>暂无历史任务</strong>
            <span className="mt-2 block text-[12px]">创建新任务或「先放一边」后，任务会出现在这里。</span>
          </div>
        ) : (
          <div className="grid grid-cols-[repeat(auto-fill,minmax(280px,1fr))] gap-4">
            {historyTasks.map((task) => {
              const checked = selectedIds.has(task.task_id);
              const readOnly = isReadOnlyId(task.task_id);
              return (
                <article
                  key={task.task_id}
                  className={`flex flex-col rounded-[18px] border bg-brand-surface p-5 shadow-sm transition-shadow hover:shadow-md ${
                    checked ? 'border-brand-teal/40 ring-1 ring-brand-teal/20' : 'border-brand-ink/10'
                  }`}
                >
                  <div className="mb-3 flex items-center justify-between gap-2 text-[12px] font-bold">
                    <label className="inline-flex cursor-pointer items-center gap-2">
                      <input
                        type="checkbox"
                        checked={checked}
                        disabled={readOnly}
                        onChange={() => toggleOne(task.task_id)}
                        className="h-3.5 w-3.5 accent-[var(--brand-teal,#0f766e)]"
                        aria-label={`选择 ${task.title || '未命名任务'}`}
                      />
                      <span className="rounded bg-brand-canvas px-2 py-0.5 text-brand-secondary">
                        {labelTaskStatus(task.status || 'ready')}
                      </span>
                    </label>
                    <time className="font-mono text-brand-tertiary">
                      {formatTimestamp(task.updated_at, { includeYear: false })}
                    </time>
                  </div>
                  <h2
                    className="mb-2 truncate text-[15px] font-bold leading-tight text-brand-primary"
                    title={task.title}
                  >
                    {task.title || '未命名任务'}
                  </h2>
                  {readOnly && <p className="mb-2 text-[11px] font-semibold text-brand-amber">迁移历史 · 只读</p>}
                  <p className="mb-5 text-[12px] text-brand-secondary">
                    第 {task.execution_epoch || 1} 轮 · {labelStage(task.current_stage)}
                  </p>

                  <div className="mt-auto flex flex-wrap gap-2 border-t border-brand-ink/5 pt-4">
                    <button
                      type="button"
                      onClick={() => void loadTaskDetail(task.task_id)}
                      className="min-h-[32px] flex-1 rounded-lg border border-brand-ink/10 text-[12px] font-semibold text-brand-secondary transition-colors hover:bg-brand-elevated hover:text-brand-primary"
                    >
                      查看详情
                    </button>
                    <button
                      type="button"
                      onClick={() => void makeCurrent(task.task_id)}
                      disabled={readOnly}
                      className="min-h-[32px] flex-1 rounded-lg bg-brand-inverted text-[12px] font-semibold text-white transition-colors hover:bg-brand-inverted/85 disabled:opacity-40 disabled:cursor-not-allowed"
                    >
                      设为当前
                    </button>
                    <button
                      type="button"
                      disabled={isDeleting || readOnly}
                      onClick={() => void deleteTasks([task.task_id])}
                      className="min-h-[32px] rounded-lg border border-brand-red/25 px-2.5 text-[12px] font-semibold text-brand-red transition-colors hover:bg-brand-redSubtle disabled:opacity-50"
                      title="删除"
                    >
                      <Trash2 size={14} className="inline" />
                    </button>
                  </div>
                </article>
              );
            })}
          </div>
        )}

        {selectedCount > 0 && (
          <p className="mt-4 text-[12px] text-brand-tertiary">已选：{selectedTitleHint}</p>
        )}
      </div>

      {selectedTask?.task && (
        <aside className="sticky top-28 flex max-h-[calc(100vh-140px)] w-[340px] flex-col overflow-y-auto rounded-2xl border border-brand-ink/10 bg-brand-surface p-6 shadow-xl">
          <div className="mb-6 flex items-start justify-between">
            <div>
              <p className="eyebrow !m-0 !mb-1 text-[11px] font-bold uppercase tracking-widest text-brand-tertiary">
                历史任务详情
              </p>
              <h2 className="text-[16px] font-bold leading-snug text-brand-primary">
                {selectedTask.task.title}
              </h2>
            </div>
            <div className="flex flex-wrap justify-end gap-2">
              <button
                type="button"
                onClick={() => selectedTask.task && void makeCurrent(selectedTask.task.task_id)}
                disabled={isMigrationReadOnly(selectedTask.task)}
                className="rounded-md bg-brand-inverted px-3 py-1 text-xs font-bold text-white hover:bg-brand-ink/80 disabled:opacity-40 disabled:cursor-not-allowed"
              >
                恢复
              </button>
              <button
                type="button"
                disabled={isDeleting || isMigrationReadOnly(selectedTask.task)}
                onClick={() => selectedTask.task && void deleteTasks([selectedTask.task.task_id])}
                className="rounded-md border border-brand-red/25 px-3 py-1 text-xs font-bold text-brand-red hover:bg-brand-redSubtle disabled:opacity-50"
              >
                删除
              </button>
              <button
                type="button"
                onClick={() => setSelectedTask(null)}
                className="rounded-md bg-brand-canvas px-3 py-1 text-xs font-bold text-brand-secondary transition-colors hover:bg-brand-ink/10"
              >
                关闭
              </button>
            </div>
          </div>

          <dl className="grid gap-3 border-b border-brand-ink/5 pb-5 text-[13px]">
            <div className="flex justify-between">
              <dt className="text-brand-tertiary">状态</dt>
              <dd className="font-semibold">{labelTaskStatus(selectedTask.task.status)}</dd>
            </div>
            <div className="flex justify-between">
              <dt className="text-brand-tertiary">停留阶段</dt>
              <dd className="text-brand-secondary">
                {selectedTask.stage?.name || labelStage(selectedTask.task.current_stage)}
              </dd>
            </div>
            <div className="flex justify-between">
              <dt className="text-brand-tertiary">更新时间</dt>
              <dd className="font-mono text-brand-secondary">
                {formatTimestamp(selectedTask.task.updated_at)}
              </dd>
            </div>
          </dl>

          <div className="mt-5 rounded-xl border border-brand-ink/5 bg-brand-canvas/50 p-3.5 text-[13px] leading-relaxed text-brand-secondary">
            {selectedTask.task.user_request}
          </div>
          <StageTimingPanel taskView={selectedTask} />
          {isMigrationReadOnly(selectedTask.task) && <div className="mt-5"><MigrationReadOnlyContent taskView={selectedTask} /></div>}
        </aside>
      )}
    </div>
  );
}
