import { useEffect, useRef, useState } from 'react';
import { toast } from 'sonner';
import { fetcher, useTasks } from '../../api/fetcher';
import type { ReworkTaskResponse } from '../../api/types';
import Button from '../ui/Button';
import { useConfirm } from '../ui/ConfirmProvider';

const reworkEffect = '这会开启新一轮，将事实核查及后续产物标记为旧版。本次操作不会自动执行核查、填充或发布，也不会跳过人工确认。';

export default function FactEvidenceRework({ taskId, executionEpoch }: { taskId: string; executionEpoch: number }) {
  const confirm = useConfirm();
  const { mutate } = useTasks();
  const [instruction, setInstruction] = useState('');
  const [busy, setBusy] = useState(false);
  const [accepted, setAccepted] = useState(false);
  const locked = useRef(false);
  const present = useRef(false);
  useEffect(() => {
    present.current = true;
    return () => { present.current = false; };
  }, []);

  const submit = async () => {
    const reason = instruction.trim();
    if (locked.current || accepted || !reason || reason.length > 2000) return;
    locked.current = true;
    setBusy(true);
    try {
      const confirmed = await confirm({
        title: '确认退回事实核查？',
        message: reworkEffect,
        confirmLabel: '确认退回',
        cancelLabel: '取消',
      });
      if (!confirmed || !present.current) return;
      const result = await fetcher(`/api/tasks/${encodeURIComponent(taskId)}/rework`, {
        method: 'POST',
        body: JSON.stringify({ reason, target_stage: 'fact_check' }),
      }) as ReworkTaskResponse;
      setAccepted(true);
      toast.success('已退回事实核查；请在新一轮点击「继续推进」开始补证。');
      try {
        await mutate((current) => current?.task?.task_id === taskId && current.task.execution_epoch === executionEpoch
          ? result.view
          : current, { revalidate: true });
      } catch {
        toast.warning('返工已受理，但页面刷新失败；请刷新核对，不要重复提交。');
      }
    } catch (error: unknown) {
      toast.error(`未能确认返工已受理：${error instanceof Error ? error.message : '未知错误'}。请刷新任务后核对。`);
    } finally {
      locked.current = false;
      setBusy(false);
    }
  };

  return (
    <div className="mt-3 grid gap-2 rounded-xl border border-brand-line bg-brand-surface p-3 text-brand-secondary">
      <p className="leading-relaxed">初稿缺少已核实的证据，不能直接重试。请说明要核对的事实依据、数据来源或适用条件。{reworkEffect}</p>
      <label className="grid gap-1.5">
        <span className="font-semibold text-brand-primary">补证要求（必填）</span>
        <textarea
          className="min-h-[72px] w-full resize-y rounded-lg border border-brand-line bg-brand-surface p-2.5 text-brand-primary focus-visible:outline-2 focus-visible:outline-brand-teal"
          value={instruction}
          onChange={(event) => setInstruction(event.target.value)}
          maxLength={2000}
          required
          disabled={busy || accepted}
        />
      </label>
      <div>
        <Button type="button" size="sm" loading={busy} disabled={accepted || !instruction.trim()} onClick={submit}>
          退回事实核查补证
        </Button>
      </div>
    </div>
  );
}
