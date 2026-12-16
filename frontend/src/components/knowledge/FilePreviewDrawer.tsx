import { useState, useEffect } from 'react';
import { fetcher, type KbPreviewData } from '../../api/fetcher';
import Drawer from '../ui/Drawer';
import Button from '../ui/Button';
import Badge from '../ui/Badge';
import {
  Sparkles,
  Save,
  FileText,
  PenSquare,
} from 'lucide-react';
import { toast } from 'sonner';

interface FilePreviewDrawerProps {
  fileId: string | null;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onFileUpdated?: () => void;
}

export default function FilePreviewDrawer({
  fileId,
  open,
  onOpenChange,
  onFileUpdated,
}: FilePreviewDrawerProps) {
  const [loading, setLoading] = useState(false);
  const [data, setData] = useState<KbPreviewData | null>(null);
  const [viewMode, setViewMode] = useState<'preview' | 'edit'>('preview');
  const [editContent, setEditContent] = useState('');
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    let cancelled = false;
    setData(null);
    setEditContent('');
    if (!fileId || !open) {
      setData(null);
      return;
    }

    const loadPreview = async () => {
      setLoading(true);
      try {
        const res = (await fetcher(`/api/kb/preview/${fileId}`)) as KbPreviewData;
        if (cancelled) return;
        setData(res);
        setEditContent(res.processed_content || res.raw_content || '');
      } catch (err: unknown) {
        if (cancelled) return;
        toast.error(err instanceof Error ? err.message : '加载预览失败');
      } finally {
        if (!cancelled) setLoading(false);
      }
    };

    loadPreview();
    return () => { cancelled = true; };
  }, [fileId, open]);

  const handleSave = async () => {
    if (!fileId) return;
    setSaving(true);
    try {
      await fetcher(`/api/kb/update/${fileId}`, {
        method: 'POST',
        body: JSON.stringify({ content: editContent }),
      });
      toast.success('文件内容与元数据修改已保存！');
      setViewMode('preview');
      onFileUpdated?.();
    } catch (err: unknown) {
      toast.error(err instanceof Error ? err.message : '保存修改失败');
    } finally {
      setSaving(false);
    }
  };

  const metadata = data?.metadata;

  return (
    <Drawer
      open={open}
      onOpenChange={onOpenChange}
      title={data?.filename || '文件详情与预览'}
      width={720}
    >
      {loading ? (
        <div className="py-24 text-center text-xs text-brand-tertiary">
          正在加载文件内容与 AI 深度分析报告...
        </div>
      ) : !data ? (
        <div className="py-24 text-center text-xs text-brand-tertiary">未找到文件数据</div>
      ) : (
        <div className="space-y-6">
          {/* 状态与切换模式 */}
          <div className="flex items-center justify-between border-b border-brand-ink/6 pb-4">
            <div className="flex items-center gap-2">
              <Badge tone={data.status === 'ingested' ? 'success' : 'info'}>
                状态: {data.status}
              </Badge>
              {metadata?.quality_score !== undefined && (
                <Badge tone="neutral">质量分: {metadata.quality_score}分</Badge>
              )}
            </div>

            <div className="flex items-center gap-2">
              <div className="flex rounded-lg border border-brand-ink/6 bg-brand-canvas p-0.5 text-xs">
                <button
                  onClick={() => setViewMode('preview')}
                  className={`rounded-md px-2.5 py-1 font-semibold ${
                    viewMode === 'preview'
                      ? 'bg-brand-surface text-brand-primary shadow-xs'
                      : 'text-brand-tertiary hover:text-brand-primary'
                  }`}
                >
                  预览
                </button>
                <button
                  onClick={() => setViewMode('edit')}
                  className={`rounded-md px-2.5 py-1 font-semibold ${
                    viewMode === 'edit'
                      ? 'bg-brand-surface text-brand-primary shadow-xs'
                      : 'text-brand-tertiary hover:text-brand-primary'
                  }`}
                >
                  编辑 Markdown
                </button>
              </div>

              {viewMode === 'edit' && (
                <Button variant="primary" size="sm" loading={saving} onClick={handleSave}>
                  <Save size={13} className="mr-1" />
                  保存
                </Button>
              )}
            </div>
          </div>

          {/* AI 报告摘要卡 */}
          {metadata && (
            <div className="rounded-2xl border border-brand-ink/6 bg-brand-surface p-4 shadow-xs space-y-3">
              <div className="flex items-center gap-2 text-xs font-bold text-brand-teal">
                <Sparkles size={14} /> AI 识别与质检报告
              </div>

              <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 text-xs">
                <div>
                  <span className="text-brand-tertiary block text-[10px]">识别标题</span>
                  <span className="font-semibold text-brand-primary truncate block" title={metadata.title}>
                    {metadata.title || '-'}
                  </span>
                </div>
                <div>
                  <span className="text-brand-tertiary block text-[10px]">所属行业</span>
                  <span className="font-semibold text-brand-primary">{metadata.industry || '-'}</span>
                </div>
                <div>
                  <span className="text-brand-tertiary block text-[10px]">资料类型</span>
                  <span className="font-semibold text-brand-primary">{metadata.doc_type || '-'}</span>
                </div>
                <div>
                  <span className="text-brand-tertiary block text-[10px]">风险等级</span>
                  <span className="font-semibold text-brand-primary">{metadata.risk_level || '低'}</span>
                </div>
              </div>

              {metadata.summary && (
                <div className="border-t border-brand-ink/5 pt-2 text-xs text-brand-secondary">
                  <span className="font-semibold text-brand-primary">AI 摘要：</span>
                  {metadata.summary}
                </div>
              )}

              {metadata.keywords && metadata.keywords.length > 0 && (
                <div className="flex flex-wrap gap-1 pt-1">
                  {metadata.keywords.map((kw, i) => (
                    <span
                      key={i}
                      className="rounded bg-brand-tealSubtle px-1.5 py-0.5 text-[10px] text-brand-teal font-medium"
                    >
                      #{kw}
                    </span>
                  ))}
                </div>
              )}
            </div>
          )}

          {/* 内容预览 / 编辑区 */}
          <div className="rounded-2xl border border-brand-ink/6 bg-brand-surface p-5">
            {viewMode === 'preview' ? (
              <div className="space-y-4">
                <div className="flex items-center gap-1.5 text-xs font-bold text-brand-secondary">
                  <FileText size={14} aria-hidden="true" className="text-brand-teal" />
                  <span>{data.processed_content ? '处理后规范 Markdown 内容' : '原始文本内容'}</span>
                </div>
                <div className="whitespace-pre-wrap rounded-xl bg-brand-canvas/50 p-4 font-mono text-xs leading-relaxed text-brand-primary max-h-[480px] overflow-y-auto custom-scrollbar">
                  {data.processed_content || data.raw_content || '暂无内容'}
                </div>
              </div>
            ) : (
              <div className="space-y-3">
                <div className="flex items-center gap-1.5 text-xs font-bold text-brand-secondary">
                  <PenSquare size={14} aria-hidden="true" className="text-brand-teal" />
                  <span>在线直接修改 Markdown 原文与 Frontmatter：</span>
                </div>
                <textarea
                  value={editContent}
                  onChange={(e) => setEditContent(e.target.value)}
                  rows={20}
                  className="w-full rounded-xl border border-brand-ink/10 bg-brand-canvas p-3 font-mono text-xs leading-relaxed text-brand-primary focus:border-brand-teal focus:outline-none custom-scrollbar"
                />
              </div>
            )}
          </div>
        </div>
      )}
    </Drawer>
  );
}
