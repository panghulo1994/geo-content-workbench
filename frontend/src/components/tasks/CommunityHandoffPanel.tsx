import { useMemo } from 'react';
import { Copy } from 'lucide-react';
import { toast } from 'sonner';
import { getPlatformMeta } from '../../utils/platforms';
import { Card } from '../ui/Card';
import type { TaskView } from '../../api/types';

type PlatformCopy = {
  title?: string;
  short_title?: string;
  body?: string;
  hook?: string;
  tags?: string[];
  hashtags?: string[];
  first_comment?: string;
};

export default function CommunityHandoffPanel({ taskView }: { taskView: TaskView }) {
  const artifact = taskView.active_artifacts?.find(
    (item) => item.artifact_type === 'manual_handoff_package',
  );
  const content = artifact?.content as
    | { target_platforms?: string[]; platform_versions?: Record<string, PlatformCopy> }
    | undefined;
  const platforms = Array.isArray(content?.target_platforms) ? content.target_platforms : [];

  const copyText = useMemo(() => (version?: PlatformCopy) => {
    if (!version) return '';
    return [
      version.title && `标题：${version.title}`,
      version.short_title && `短标题：${version.short_title}`,
      version.hook && `开头：${version.hook}`,
      version.body,
      (version.hashtags?.length || version.tags?.length)
        ? `标签：${(version.hashtags || version.tags || []).join(' ')}`
        : '',
      version.first_comment && `发布后自评：${version.first_comment}`,
    ].filter(Boolean).join('\n\n');
  }, []);

  if (!artifact || platforms.length === 0) return null;

  return (
    <Card className="overflow-hidden">
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-brand-ink/6 px-5 py-4">
        <div>
          <h2 className="text-[14px] font-semibold text-brand-primary">人工发布交付</h2>
          <p className="mt-1 text-[11px] text-brand-tertiary">内容已按平台整理。发布后登记公开链接，再记录自评状态。</p>
        </div>
        <span className="text-[11px] text-brand-secondary">批准版本 {artifact.artifact_id}</span>
      </div>
      <div className="divide-y divide-brand-ink/6">
        {platforms.map((platform) => {
          const version = content?.platform_versions?.[platform];
          const text = copyText(version);
          const meta = getPlatformMeta(platform);
          return (
            <article key={platform} className="grid gap-3 px-5 py-4">
              <div className="flex flex-wrap items-center justify-between gap-3">
                <h3 className="text-[13px] font-semibold text-brand-primary">{meta.label}</h3>
                <button
                  type="button"
                  title={`复制${meta.label}交付内容`}
                  aria-label={`复制${meta.label}交付内容`}
                  disabled={!text}
                  onClick={() => {
                    void navigator.clipboard.writeText(text).then(
                      () => toast.success(`已复制${meta.label}交付内容`),
                      () => toast.error('复制失败，请检查浏览器剪贴板权限'),
                    );
                  }}
                  className="inline-flex min-h-9 items-center gap-2 rounded-lg border border-brand-ink/10 px-3 text-[11px] font-medium text-brand-secondary hover:bg-brand-canvas disabled:cursor-not-allowed disabled:opacity-50"
                >
                  <Copy size={14} />复制
                </button>
              </div>
              {version?.title && <p className="text-[13px] font-medium text-brand-primary">{version.title}</p>}
              {version?.hook && <p className="text-[12px] font-medium text-brand-secondary">{version.hook}</p>}
              {version?.body && <p className="whitespace-pre-wrap text-[12px] leading-relaxed text-brand-secondary">{version.body}</p>}
              {version?.first_comment && (
                <div className="border-l-2 border-brand-teal/40 pl-3">
                  <p className="mb-1 text-[10px] font-semibold text-brand-tertiary">发布后自评</p>
                  <p className="whitespace-pre-wrap text-[12px] leading-relaxed text-brand-secondary">{version.first_comment}</p>
                </div>
              )}
            </article>
          );
        })}
      </div>
    </Card>
  );
}
