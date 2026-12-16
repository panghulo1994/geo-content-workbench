import type { TaskView } from '../../api/types';
import { appUrl } from '../../api/appUrl';
import { MIGRATION_READ_ONLY_MESSAGE } from '../../utils/migrationIsolation';
import ArtifactPanel from './ArtifactPanel';
import Button from '../ui/Button';

export default function MigrationReadOnlyContent({ taskView }: { taskView: TaskView }) {
  const task = taskView.task;
  if (!task) return null;
  const artifacts = taskView.active_artifacts || [];
  const media = artifacts.find(item => item.artifact_type === 'media_package')?.content as { assets?: unknown[] } | undefined;
  const assets = (Array.isArray(media?.assets) ? media.assets : []).filter(
    (item): item is { asset_id: string; kind?: string; platform?: string } => Boolean(item && typeof item === 'object' && typeof (item as { asset_id?: unknown }).asset_id === 'string'),
  );
  const downloadRecord = () => {
    const url = URL.createObjectURL(new Blob([JSON.stringify(taskView, null, 2)], { type: 'application/json;charset=utf-8' }));
    const anchor = document.createElement('a');
    anchor.href = url;
    anchor.download = `task-${task.task_id}.json`;
    anchor.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  };
  return (
    <section className="flex flex-col gap-4">
      <p role="note" className="rounded-xl border border-brand-amber/25 bg-brand-amberSubtle px-4 py-3 text-[13px] text-brand-secondary">
        {MIGRATION_READ_ONLY_MESSAGE}
      </p>
      <div className="flex flex-wrap items-center gap-3">
        <Button variant="secondary" size="sm" onClick={downloadRecord}>下载任务记录与产物 JSON</Button>
        {assets.map(asset => (
          <a key={asset.asset_id} href={appUrl(`/api/tasks/${encodeURIComponent(task.task_id)}/assets/${encodeURIComponent(asset.asset_id)}/preview`)} download className="text-[12px] text-brand-teal underline">
            下载媒体：{asset.platform || ''} {asset.kind || asset.asset_id}
          </a>
        ))}
      </div>
      <ArtifactPanel artifacts={artifacts} taskId={task.task_id} targetPlatforms={task.target_platforms || []} />
    </section>
  );
}
